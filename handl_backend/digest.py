"""Exception-only daily digest for the needs-you lane.

Collapses every needs-you prompt into one digest so the user only answers what
policy cannot cover. Counts always match the real Movement needs-you queue (and
the vetoes applied on top of it) — no fake urgency, no invented items.

A veto (dismiss or snooze) is recorded and audited by the caller. A veto never
sends: it only moves the item out of the prompt lane. The underlying draft,
queue row, and streams stay put and remain reachable.
"""

from __future__ import annotations

import db as dbmod

import json
import sqlite3
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from auth_store import data_dir

# Honest digest types, mapped from real movement streams/stages.
TYPE_PENDING_DRAFTS = "pending_drafts"
TYPE_PROPOSAL_FOLLOWUPS = "proposal_followups"
TYPE_FLAGGED_DEALS = "flagged_deals"
TYPE_GAPS = "gaps"
TYPE_STALE = "stale_chase"
TYPE_SEQUENCES = "sequences"
TYPE_INTAKE = "intake"
TYPE_OTHER = "other"

DIGEST_TYPE_ORDER = (
    TYPE_PENDING_DRAFTS,
    TYPE_PROPOSAL_FOLLOWUPS,
    TYPE_FLAGGED_DEALS,
    TYPE_GAPS,
    TYPE_STALE,
    TYPE_SEQUENCES,
    TYPE_INTAKE,
    TYPE_OTHER,
)

DIGEST_TYPE_LABELS = {
    TYPE_PENDING_DRAFTS: "Pending drafts",
    TYPE_PROPOSAL_FOLLOWUPS: "Proposal follow-ups",
    TYPE_FLAGGED_DEALS: "Flagged deals",
    TYPE_GAPS: "Gaps",
    TYPE_STALE: "Stale chase",
    TYPE_SEQUENCES: "Sequences",
    TYPE_INTAKE: "Intake",
    TYPE_OTHER: "Other",
}

VETO_DISMISS = "dismiss"
VETO_SNOOZE = "snooze"
VALID_VETO_ACTIONS = (VETO_DISMISS, VETO_SNOOZE)
DEFAULT_SNOOZE_HOURS = 24


def _now() -> float:
    return time.time()


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def classify_needs_item(item: Dict[str, Any]) -> str:
    """Map one Movement needs-you item to its honest digest type."""
    stream = (item.get("stream") or "").lower()
    stage = (item.get("stage") or "").lower()
    # Gaps win over their parent stream: a missing-facts proposal is a gap.
    if stage == "needs_you_gap" or stage.endswith("_gap") or "gap" == stage:
        return TYPE_GAPS
    if stream == "proposal_followup":
        return TYPE_PROPOSAL_FOLLOWUPS
    if stream in ("approval_queue", "drafts"):
        return TYPE_PENDING_DRAFTS
    if stream == "triage":
        return TYPE_FLAGGED_DEALS
    if stream == "stale_chase":
        return TYPE_STALE
    if stream == "sequences":
        return TYPE_SEQUENCES
    if stream == "intake":
        return TYPE_INTAKE
    return TYPE_OTHER


def deep_link_for(item: Dict[str, Any]) -> Dict[str, str]:
    """One-push deep link: which screen opens this item, and its ref id.

    Links never claim a send. They open the existing review/one-push surface.
    """
    rec_id = (item.get("recommended_action_id") or "").strip()
    item_id = (item.get("id") or "").strip()
    ref = item_id
    tab = "movement"
    if rec_id.startswith("approve:") or rec_id.startswith("send:") or rec_id.startswith("queue:"):
        tab = "queue"
        ref = rec_id.split(":", 1)[1] if ":" in rec_id else item_id
    elif rec_id.startswith("pf_review:") or rec_id.startswith("pf_gap:"):
        tab = "movement"
        ref = rec_id.split(":", 1)[1] if ":" in rec_id else item_id
    elif rec_id.startswith("triage:"):
        tab = "mission"
        ref = rec_id.split(":", 1)[1] if ":" in rec_id else item_id
    elif rec_id.startswith("intake_touch:"):
        tab = "intake"
        ref = rec_id.split(":", 1)[1] if ":" in rec_id else item_id
    elif rec_id.startswith("stale_draft:") or rec_id.startswith("seq_advance:") or rec_id.startswith("step_draft:"):
        tab = "movement"
        ref = rec_id.split(":", 1)[1] if ":" in rec_id else item_id
    elif rec_id.startswith("pf:"):
        tab = "movement"
        ref = rec_id.split(":", 1)[1] if ":" in rec_id else item_id
    return {
        "tab": tab,
        "ref": ref or item_id,
        "action_id": rec_id,
        "item_id": item_id,
    }


def _digest_row(item: Dict[str, Any], type_key: str) -> Dict[str, Any]:
    return {
        "id": item.get("id") or "",
        "type": type_key,
        "type_label": DIGEST_TYPE_LABELS.get(type_key, type_key),
        "title": item.get("title") or "",
        "subtitle": item.get("subtitle") or "",
        "recommended_action": item.get("recommended_action") or "",
        "recommended_action_id": item.get("recommended_action_id") or "",
        "deep_link": deep_link_for(item),
        "opportunity_id": item.get("opportunity_id") or "",
        "authority_state": item.get("authority_state") or "needs-you",
        "reversible": bool(item.get("reversible", True)),
        "reversibility": item.get("reversibility") or "before_provider_handoff",
        "stream": item.get("stream") or "",
        "stage": item.get("stage") or "",
    }


def build_digest(
    movement: Dict[str, Any],
    *,
    vetoes: Optional[Dict[str, Dict[str, Any]]] = None,
    exception_only: bool = False,
    top_n: int = 12,
    per_type_top: int = 5,
    now: Optional[float] = None,
) -> Dict[str, Any]:
    """Assemble the daily digest from a live Movement payload.

    Counts are derived only from movement.needs_you (the real prompt queue) and
    the active vetoes applied on top. Nothing is invented; nothing is marked
    urgent that the queue does not already say needs you.
    """
    ts = float(now if now is not None else _now())
    needs = list((movement or {}).get("needs_you") or [])
    veto_map = dict(vetoes or {})

    active: List[Dict[str, Any]] = []
    suppressed: List[Dict[str, Any]] = []
    for item in needs:
        iid = str(item.get("id") or "")
        v = veto_map.get(iid)
        if v and _veto_active(v, ts):
            suppressed.append(_digest_row(item, classify_needs_item(item)))
        else:
            active.append(item)

    by_type: Dict[str, List[Dict[str, Any]]] = {k: [] for k in DIGEST_TYPE_ORDER}
    for item in active:
        by_type[classify_needs_item(item)].append(_digest_row(item, classify_needs_item(item)))

    counts: Dict[str, int] = {}
    by_type_out: Dict[str, Dict[str, Any]] = {}
    for key in DIGEST_TYPE_ORDER:
        rows = by_type.get(key) or []
        if not rows and key == TYPE_OTHER:
            continue
        counts[key] = len(rows)
        by_type_out[key] = {
            "label": DIGEST_TYPE_LABELS.get(key, key),
            "count": len(rows),
            "items": rows[:per_type_top],
        }

    counts["total"] = len(active)

    top_items = sorted(
        (_digest_row(i, classify_needs_item(i)) for i in active),
        key=lambda r: (
            DIGEST_TYPE_ORDER.index(r["type"]) if r["type"] in DIGEST_TYPE_ORDER else 99,
            r.get("id") or "",
        ),
    )[: max(1, int(top_n))]

    generated_day = datetime.fromtimestamp(ts, tz=timezone.utc).date().isoformat()
    return {
        "generated_at": _iso(ts),
        "generated_day": generated_day,
        "cadence": "on_demand",
        "exception_only": bool(exception_only),
        "surface": "digest" if exception_only else "items",
        "counts": counts,
        "by_type": by_type_out,
        "items": top_items,
        "suppressed": suppressed,
        "totals": {
            "needs_you_queue": len(needs),
            "prompt_lane": len(active),
            "vetoed": len(suppressed),
        },
        "counts_note": (
            "Counts match the live needs-you queue after active vetoes. "
            "Vetoed items stay in their streams and are never sent."
        ),
        "type_order": list(DIGEST_TYPE_ORDER),
        "type_labels": dict(DIGEST_TYPE_LABELS),
    }


def digest_email_subject(digest: Dict[str, Any], *, now: Optional[float] = None) -> str:
    """Subject line for the daily exception digest email."""
    counts = (digest or {}).get("counts") or {}
    total = int(counts.get("total") or 0)
    day = (digest or {}).get("generated_day") or ""
    if not day:
        ts = float(now if now is not None else _now())
        day = datetime.fromtimestamp(ts, tz=timezone.utc).date().isoformat()
    if total <= 0:
        return f"Handl daily digest {day} — nothing needs you"
    return f"Handl daily exception digest {day} — {total} need you"


def digest_email_text(digest: Dict[str, Any]) -> str:
    """Plain-text body for the daily exception digest email. No new send paths."""
    d = digest or {}
    counts = d.get("counts") or {}
    totals = d.get("totals") or {}
    lines: List[str] = []
    lines.append("Handl daily exception digest")
    lines.append(f"Generated: {d.get('generated_day') or (d.get('generated_at') or '')[:10]}")
    lines.append("")
    total = int(counts.get("total") or 0)
    if total <= 0:
        lines.append("Nothing needs you today. Streams stay clean.")
    else:
        lines.append(f"{total} item(s) need you.")
        lines.append("")
        by_type = d.get("by_type") or {}
        for key in d.get("type_order") or DIGEST_TYPE_ORDER:
            bucket = by_type.get(key) or {}
            label = bucket.get("label") or DIGEST_TYPE_LABELS.get(key, key)
            rows = bucket.get("items") or []
            count = int(bucket.get("count") or 0)
            if count <= 0:
                continue
            lines.append(f"{label}: {count}")
            for row in rows:
                title = (row.get("title") or row.get("id") or "").strip()
                action = (row.get("recommended_action") or row.get("action") or "").strip()
                suffix = f" — {action}" if action else ""
                lines.append(f"  - {title}{suffix}")
            if count > len(rows):
                lines.append(f"  … and {count - len(rows)} more")
            lines.append("")
    lines.append(
        f"Prompt lane: {totals.get('prompt_lane', total)} · "
        f"vetoed: {totals.get('vetoed', 0)} · "
        f"queue: {totals.get('needs_you_queue', total)}"
    )
    lines.append("Counts match the live needs-you queue after active vetoes. A veto never sends.")
    lines.append("Open Handl for the one-push screens.")
    return "\n".join(lines)


def _veto_active(veto: Dict[str, Any], now: float) -> bool:
    if not veto:
        return False
    action = (veto.get("action") or "").lower()
    if action == VETO_DISMISS:
        return True
    until = veto.get("until_epoch")
    try:
        until_f = float(until) if until is not None else 0.0
    except (TypeError, ValueError):
        until_f = 0.0
    return until_f > float(now)


class DigestVetoStore:
    """Persisted dismiss/snooze decisions for digest prompt-lane items.

    Storage only. Never sends. The caller appends the authority audit row.
    """

    def __init__(self, db_path: str = "") -> None:
        self.db_path = Path(db_path) if db_path else data_dir() / "handl.db"
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = dbmod.connection(self.db_path)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        self._conn.execute(
            """CREATE TABLE IF NOT EXISTS digest_vetoes (
                   id TEXT PRIMARY KEY,
                   tenant_id TEXT NOT NULL,
                   item_id TEXT NOT NULL,
                   action TEXT NOT NULL,
                   until_epoch REAL,
                   reason TEXT,
                   actor TEXT,
                   created_at REAL NOT NULL,
                   cleared_at REAL
               )"""
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_digest_vetoes_tenant ON digest_vetoes(tenant_id, item_id)"
        )
        self._conn.commit()
        dbmod.ensure_schema(str(self.db_path))

    def veto(
        self,
        tenant_id: str,
        item_id: str,
        action: str,
        *,
        actor: str = "",
        hours: Optional[float] = None,
        reason: str = "",
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Record a dismiss or snooze. Does not send. Clears any prior veto on the item."""
        tid = (tenant_id or "").strip().lower()
        iid = (item_id or "").strip()
        act = (action or "").strip().lower()
        if not tid:
            raise ValueError("tenant_id required")
        if not iid:
            raise ValueError("item_id required")
        if act not in VALID_VETO_ACTIONS:
            raise ValueError(f"invalid_veto_action: {action}")
        ts = float(now if now is not None else _now())
        until: Optional[float] = None
        if act == VETO_SNOOZE:
            try:
                h = float(hours) if hours is not None else float(DEFAULT_SNOOZE_HOURS)
            except (TypeError, ValueError):
                raise ValueError("invalid_snooze_hours")
            if h <= 0:
                raise ValueError("invalid_snooze_hours")
            until = ts + h * 3600.0
        # One live veto per item: replace the previous row.
        self._conn.execute(
            "UPDATE digest_vetoes SET cleared_at = ? WHERE tenant_id = ? AND item_id = ? AND cleared_at IS NULL",
            (ts, tid, iid),
        )
        rec_id = _new_id("dveto")
        self._conn.execute(
            """INSERT INTO digest_vetoes
               (id, tenant_id, item_id, action, until_epoch, reason, actor, created_at, cleared_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL)""",
            (rec_id, tid, iid, act, until, (reason or "").strip(), (actor or "").strip().lower(), ts),
        )
        self._conn.commit()
        return {
            "id": rec_id,
            "tenant_id": tid,
            "item_id": iid,
            "action": act,
            "until_epoch": until,
            "until": _iso(until) if until else "",
            "reason": (reason or "").strip(),
            "actor": (actor or "").strip().lower(),
            "created_at": _iso(ts),
            "created_epoch": ts,
        }

    def clear(self, tenant_id: str, item_id: str, *, actor: str = "", now: Optional[float] = None) -> int:
        """Clear active vetoes on an item so it returns to the prompt lane."""
        tid = (tenant_id or "").strip().lower()
        iid = (item_id or "").strip()
        ts = float(now if now is not None else _now())
        cur = self._conn.execute(
            "UPDATE digest_vetoes SET cleared_at = ? WHERE tenant_id = ? AND item_id = ? AND cleared_at IS NULL",
            (ts, tid, iid),
        )
        self._conn.commit()
        return int(cur.rowcount or 0)

    def active_vetoes(self, tenant_id: str, *, now: Optional[float] = None) -> Dict[str, Dict[str, Any]]:
        """item_id -> live veto (dismiss always; snooze only while until_epoch is in the future)."""
        ts = float(now if now is not None else _now())
        tid = (tenant_id or "").strip().lower()
        rows = self._conn.execute(
            """SELECT id, tenant_id, item_id, action, until_epoch, reason, actor, created_at
               FROM digest_vetoes
               WHERE tenant_id = ? AND cleared_at IS NULL
               ORDER BY created_at DESC""",
            (tid,),
        ).fetchall()
        out: Dict[str, Dict[str, Any]] = {}
        for r in rows:
            rec = {
                "id": r[0],
                "tenant_id": r[1],
                "item_id": r[2],
                "action": r[3],
                "until_epoch": r[4],
                "until": _iso(r[4]) if r[4] else "",
                "reason": r[5] or "",
                "actor": r[6] or "",
                "created_at": _iso(r[7]) if r[7] else "",
            }
            if _veto_active(rec, ts) and rec["item_id"] not in out:
                out[rec["item_id"]] = rec
        return out

    def list_vetoes(self, tenant_id: str, limit: int = 100) -> List[Dict[str, Any]]:
        tid = (tenant_id or "").strip().lower()
        rows = self._conn.execute(
            """SELECT id, tenant_id, item_id, action, until_epoch, reason, actor, created_at, cleared_at
               FROM digest_vetoes WHERE tenant_id = ? ORDER BY created_at DESC LIMIT ?""",
            (tid, max(1, min(int(limit or 100), 500))),
        ).fetchall()
        out = []
        for r in rows:
            out.append({
                "id": r[0],
                "tenant_id": r[1],
                "item_id": r[2],
                "action": r[3],
                "until_epoch": r[4],
                "until": _iso(r[4]) if r[4] else "",
                "reason": r[5] or "",
                "actor": r[6] or "",
                "created_at": _iso(r[7]) if r[7] else "",
                "cleared_at": _iso(r[8]) if r[8] else "",
                "active": r[8] is None,
            })
        return out
