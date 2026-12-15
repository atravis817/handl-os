"""Authority layer: per-agent capabilities, policy engine, caps, and immutable audit.

This module is the ONLY write path for the authority audit log (server-core only).
No agent/runtime component outside this module writes audit rows directly.

Design (Step 1, send authority OFF):
- Capabilities: draft, send_policy, send_exception, crm_write, spend, enroll_sequence, read_pii.
- Explicit allow-set per named agent; default draft only.
- send_policy and send_exception are distinct; no dual send grants.
- Policy engine (templates-only first rung): allow only if ALL match at send time:
  approved template_id pinned to template hash/version, recipient is a known CRM contact
  on that opportunity, channel allowed, caps not exceeded. Re-evaluate at send time.
- Template edit invalidates pin until re-approved.
- Any failed clause => exception/needs-you. No silent fallback to send.
- Caps persist in SQLite (survive restart). Unknown state = fail closed.
- Kill switch: global (existing) + per-agent freeze to draft-only (instant, audited).
- Immutable append-only hash-chained audit. Reversibility honest (before provider handoff
  reversible; after handoff not). Retention defined.
- Reliability gates: auto-demote on off-policy send attempt, cap breach, or concrete
  complaint signal (hard bounce/spam complaint/user marks bad send). Re-raise human only.
"""

from __future__ import annotations

import db as dbmod

import hashlib
import json
import re
import sqlite3
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from auth_store import data_dir

# ---- capabilities ----
CAP_DRAFT = "draft"
CAP_SEND_POLICY = "send_policy"
CAP_SEND_EXCEPTION = "send_exception"
CAP_CRM_WRITE = "crm_write"
CAP_SPEND = "spend"
CAP_ENROLL_SEQUENCE = "enroll_sequence"
CAP_READ_PII = "read_pii"

VALID_CAPABILITIES = (
    CAP_DRAFT,
    CAP_SEND_POLICY,
    CAP_SEND_EXCEPTION,
    CAP_CRM_WRITE,
    CAP_SPEND,
    CAP_ENROLL_SEQUENCE,
    CAP_READ_PII,
)
# send_policy/send_exception are mutually exclusive.
SEND_CAPS = {CAP_SEND_POLICY, CAP_SEND_EXCEPTION}
# Capabilities grantable via owner UI/API. Send caps only while SEND_AUTHORITY_ENABLED.
BASE_GRANTABLE_CAPABILITIES = (
    CAP_DRAFT,
    CAP_CRM_WRITE,
    CAP_SPEND,
    CAP_ENROLL_SEQUENCE,
    CAP_READ_PII,
)
# Global gate: policy-send authority (templates-only). Owner + HSEC approved flip.
SEND_AUTHORITY_ENABLED = True

GRANTABLE_CAPABILITIES = BASE_GRANTABLE_CAPABILITIES + (
    (CAP_SEND_POLICY, CAP_SEND_EXCEPTION) if SEND_AUTHORITY_ENABLED else ()
)

DEFAULT_CAPS = (CAP_DRAFT,)

AUTH_AUTO = "auto"
AUTH_NEEDS_YOU = "needs-you"
AUTH_GATED = "gated"
# Explicit human approve+send (one-push). Not policy auto-send.
AUTH_HUMAN_APPROVED = "human_approved"
VALID_AUTHORITY_STATES = (AUTH_AUTO, AUTH_NEEDS_YOU, AUTH_GATED, AUTH_HUMAN_APPROVED)

CHANNEL_EMAIL = "email"
ALLOWED_CHANNELS = {CHANNEL_EMAIL}

# ---- caps (configurable, owner-gated, audited) ----
DEFAULT_POLICY = {
    "tenant_send_per_hour": 20,
    "tenant_send_per_day": 100,
    "agent_send_per_hour": 5,
    "agent_send_per_day": 25,
    "agent_spend_per_day_credits": 100,
    "tenant_spend_per_day_credits": 1000,
    "sequence_enroll_per_day": 50,
    "cap_window_hour_sec": 3600,
    "cap_window_day_sec": 86400,
    "audit_retention_days": 365,
    # Exception-only Movement surface: digest replaces the needs-you prompt wall.
    # 0 = itemized needs-you cards, 1 = digest primary. Never affects send authority.
    "exception_only_mode": 0,
}
# Complaint/demotion signals (concrete). "bad_send_marked" is the user mark input.
COMPLAINT_SIGNALS = {"hard_bounce", "spam_complaint", "bad_send_marked"}
DEMOTION_REASONS = {"off_policy_send_attempt", "cap_breach"} | COMPLAINT_SIGNALS


def _now() -> float:
    return time.time()


def _iso(ts: Optional[float] = None) -> str:
    return datetime.fromtimestamp(_now() if ts is None else ts, tz=timezone.utc).isoformat()


def _canon(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def template_hash(task_type: str, draft_text: str) -> str:
    """Pin identity for a templates-only draft. Any edit changes the hash.

    Phase 5: hashes the TEMPLATE SKELETON (text with {{placeholders}}) + task type.
    A rendered draft is NOT hashed here — the pin is on the skeleton shape.
    """
    return _sha256(_canon({"task_type": (task_type or "").strip(), "skeleton": (draft_text or "")}))


# ---- template skeleton pinning (Phase 5) ----
# Skeletons use {{placeholder}} tokens. At send time the draft must equal
# render(skeleton, facts) exactly — any extra sentence is blocked. Fact values
# come from a typed allowlist with per-field validation (length, charset, numeric).
# Malicious fact values (URL/HTML) are blocked. Free-form AI text is needs-you.

_PLACEHOLDER_RE = re.compile(r"\{\{\s*([a-z_][a-z0-9_]*)\s*\}\}")

# Typed fact allowlist: name -> validation spec.
FACT_SCHEMAS: Dict[str, Dict[str, Any]] = {
    "customer_name": {"kind": "text", "max_len": 80},
    "first_name": {"kind": "text", "max_len": 40},
    "monthly_payment": {"kind": "money", "max_len": 20},
    "system_size": {"kind": "text", "max_len": 30},
    "annual_kwh": {"kind": "number", "max_len": 20},
    "rep_name": {"kind": "text", "max_len": 80},
    "company_name": {"kind": "text", "max_len": 120},
    "survey_date": {"kind": "text", "max_len": 40},
    "survey_time": {"kind": "text", "max_len": 20},
    "service_type": {"kind": "text", "max_len": 60},
    "opportunity_id": {"kind": "text", "max_len": 60},
    "quote_number": {"kind": "text", "max_len": 40},
    "financing_product": {"kind": "text", "max_len": 80},
    "next_step": {"kind": "text", "max_len": 200},
}

# Characters never allowed in any fact value (markup / injection surface).
_FORBIDDEN_FACT_CHARS = set("<>\"'`\\{}|^\x00")
_URL_RE = re.compile(r"(https?://|www\.|javascript:|data:|<\s*script)", re.IGNORECASE)


def extract_placeholders(skeleton: str) -> List[str]:
    """Return the unique placeholder names in a skeleton, in order of first appearance."""
    seen: List[str] = []
    for m in _PLACEHOLDER_RE.finditer(skeleton or ""):
        name = m.group(1)
        if name not in seen:
            seen.append(name)
    return seen


def validate_fact_value(name: str, value: Any) -> Tuple[bool, str]:
    """Validate one fact value against its schema. Returns (ok, reason)."""
    key = (name or "").strip()
    text = "" if value is None else str(value)
    if key not in FACT_SCHEMAS:
        return False, f"unknown_fact:{key}"
    spec = FACT_SCHEMAS[key]
    max_len = int(spec.get("max_len") or 80)
    if len(text) > max_len:
        return False, f"fact_too_long:{key}"
    if _URL_RE.search(text):
        return False, f"fact_contains_url:{key}"
    if any(ch in _FORBIDDEN_FACT_CHARS for ch in text):
        return False, f"fact_forbidden_chars:{key}"
    kind = spec.get("kind") or "text"
    if kind == "money":
        cleaned = text.replace("$", "").replace(",", "").strip()
        if not re.match(r"^\d+(\.\d{1,2})?$", cleaned):
            return False, f"fact_not_money:{key}"
    elif kind == "number":
        cleaned = text.replace(",", "").strip()
        if not re.match(r"^\d+(\.\d+)?$", cleaned):
            return False, f"fact_not_number:{key}"
    else:
        # text: letters, digits, spaces, and common punctuation only.
        if not re.match(r"^[A-Za-z0-9 .,'’\-:/()+%°]*$", text):
            return False, f"fact_bad_charset:{key}"
    return True, ""


def validate_facts(facts: Optional[Dict[str, Any]]) -> Tuple[bool, List[str]]:
    """Validate every fact against the typed allowlist. Unknown keys are errors."""
    problems: List[str] = []
    for key, val in (facts or {}).items():
        ok, reason = validate_fact_value(key, val)
        if not ok:
            problems.append(reason)
    return (not problems), problems


def render_skeleton(skeleton: str, facts: Optional[Dict[str, Any]]) -> str:
    """Substitute {{placeholders}} from facts. Unknown placeholders stay as-is."""
    def _sub(m: "re.Match[str]") -> str:
        name = m.group(1)
        val = (facts or {}).get(name)
        return "" if val is None else str(val)
    return _PLACEHOLDER_RE.sub(_sub, skeleton or "")


def verify_template_render(
    skeleton: str, task_type: str, draft_text: str, facts: Optional[Dict[str, Any]]
) -> Tuple[bool, str]:
    """Verify draft == render(skeleton, facts) exactly. Extra sentences are blocked.

    Every substituted value must come from the typed fact allowlist and pass
    per-field validation. Free-form AI text that does not match is rejected
    (caller treats it as needs-you).
    """
    ok_facts, problems = validate_facts(facts)
    if not ok_facts:
        return False, ";".join(problems)
    expected = render_skeleton(skeleton, facts)
    draft = (draft_text or "").strip()
    if draft != expected.strip():
        # Distinguish an extra/edited sentence from a pure fact mismatch.
        if expected.strip() and expected.strip() in draft:
            return False, "extra_content_blocked"
        return False, "draft_does_not_match_skeleton_render"
    return True, ""


# ---- template registry (approved, versioned by hash) ----
# Step 1 uses deterministic templates from model_adapter; approval pins a hash.
# This registry records which (tenant, task_type, template_hash) pins are approved.


@dataclass
class PolicyDecision:
    allowed: bool
    authority_state: str  # auto|needs-you|gated
    reason: str
    failed_clauses: List[str]
    matched_clauses: List[str]
    policy_snapshot: Dict[str, Any]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "allowed": self.allowed,
            "authority_state": self.authority_state,
            "reason": self.reason,
            "failed_clauses": list(self.failed_clauses),
            "matched_clauses": list(self.matched_clauses),
            "policy_snapshot": dict(self.policy_snapshot),
        }


class AuthorityStore:
    """SQLite-backed authority scopes, caps, template pins, and immutable audit.

    Audit writes go ONLY through append_audit() in this class (server-core).
    """

    def __init__(self, db_path: str = "") -> None:
        self.db_path = Path(db_path) if db_path else data_dir() / "handl.db"
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = dbmod.connection(self.db_path)
        self._init_schema()
        dbmod.ensure_schema(str(self.db_path))
        # Boot-time hygiene: reconcile any 'handoff' rows left by a crash after provider
        # success but before the audit flip. Conservative: only mark handed_off when a
        # matching SENT queue row exists for the same item.
        self._reconcile_handoff_rows()
        # Flag-cycle footgun (HSEC): if send authority is ever turned off, sweep live
        # send_policy/send_exception grants so re-enable requires an owner re-grant.
        self._sweep_send_scopes_if_disabled()

    def _sweep_send_scopes_if_disabled(self) -> None:
        """Remove send capability grants while SEND_AUTHORITY_ENABLED is False.

        agent_scopes rows survive a flag flip. Without this sweep, disabling send
        authority for an incident and later re-enabling it would silently re-arm
        previously granted send_policy scopes. Sweep makes re-enable deliberate.
        """
        if SEND_AUTHORITY_ENABLED:
            return
        rows = self._conn.execute(
            "SELECT tenant_id, agent_id, capability FROM agent_scopes WHERE capability IN (?, ?)",
            (CAP_SEND_POLICY, CAP_SEND_EXCEPTION),
        ).fetchall()
        if not rows:
            return
        for tenant_id, agent_id, capability in rows:
            before = {"agent_id": agent_id, "scopes": sorted(set(self.get_scopes(tenant_id, agent_id)))}
            self._conn.execute(
                "DELETE FROM agent_scopes WHERE tenant_id = ? AND agent_id = ? AND capability = ?",
                (tenant_id, agent_id, capability),
            )
            self._conn.commit()
            self.append_audit(
                tenant_id=tenant_id, agent_id=agent_id, action="scope_revoke", authority_state=AUTH_GATED,
                policy_clause="flag_off_send_scope_sweep",
                before=before, after={"agent_id": agent_id, "revoked": capability, "reason": "send_authority_disabled"},
                reversibility="reversible", reversible=True, actor="system",
                detail=f"Swept {capability} on boot because SEND_AUTHORITY_ENABLED is False",
            )

    def _init_schema(self) -> None:
        c = self._conn
        # Per-agent capability grants (explicit allow-set). default draft only.
        c.execute(
            """CREATE TABLE IF NOT EXISTS agent_scopes (
                tenant_id TEXT NOT NULL,
                agent_id TEXT NOT NULL,
                capability TEXT NOT NULL,
                granted_by TEXT NOT NULL DEFAULT '',
                granted_at REAL NOT NULL,
                PRIMARY KEY (tenant_id, agent_id, capability)
            )"""
        )
        # Per-agent freeze (kill switch to draft-only). Independent of global kill.
        c.execute(
            """CREATE TABLE IF NOT EXISTS agent_freeze (
                tenant_id TEXT NOT NULL,
                agent_id TEXT NOT NULL,
                frozen INTEGER NOT NULL DEFAULT 0,
                reason TEXT NOT NULL DEFAULT '',
                updated_by TEXT NOT NULL DEFAULT '',
                updated_at REAL NOT NULL,
                PRIMARY KEY (tenant_id, agent_id)
            )"""
        )
        # Per-tenant/agent autonomy rung. 'draft_only' or 'policy_send' (send OFF in Step 1).
        c.execute(
            """CREATE TABLE IF NOT EXISTS agent_rung (
                tenant_id TEXT NOT NULL,
                agent_id TEXT NOT NULL,
                rung TEXT NOT NULL DEFAULT 'draft_only',
                reason TEXT NOT NULL DEFAULT '',
                updated_by TEXT NOT NULL DEFAULT '',
                updated_at REAL NOT NULL,
                PRIMARY KEY (tenant_id, agent_id)
            )"""
        )
        # Approved template pins (hash-versioned). Edit invalidates pin.
        # Phase 5: skeleton text is stored so send-time render can be verified.
        c.execute(
            """CREATE TABLE IF NOT EXISTS template_pins (
                tenant_id TEXT NOT NULL,
                template_id TEXT NOT NULL,
                task_type TEXT NOT NULL DEFAULT '',
                template_hash TEXT NOT NULL,
                skeleton TEXT NOT NULL DEFAULT '',
                approved_by TEXT NOT NULL DEFAULT '',
                approved_at REAL NOT NULL,
                revoked_at REAL,
                revoke_reason TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (tenant_id, template_id, template_hash)
            )"""
        )
        dbmod.ensure_column(c, "template_pins", "skeleton", "TEXT NOT NULL DEFAULT ''")
        # Persisted cap counters (survive restart). key = counter bucket.
        c.execute(
            """CREATE TABLE IF NOT EXISTS cap_counters (
                tenant_id TEXT NOT NULL,
                agent_id TEXT NOT NULL DEFAULT '',
                counter_key TEXT NOT NULL,
                window_start REAL NOT NULL,
                window_sec INTEGER NOT NULL,
                count_value INTEGER NOT NULL DEFAULT 0,
                updated_at REAL NOT NULL,
                PRIMARY KEY (tenant_id, agent_id, counter_key, window_start)
            )"""
        )
        # Owner-gated policy config (per-tenant). Audited on write.
        c.execute(
            """CREATE TABLE IF NOT EXISTS policy_config (
                tenant_id TEXT NOT NULL,
                config_json TEXT NOT NULL,
                updated_by TEXT NOT NULL DEFAULT '',
                updated_at REAL NOT NULL,
                PRIMARY KEY (tenant_id)
            )"""
        )
        # Immutable append-only hash-chained audit. NO UPDATE/DELETE paths exposed.
        c.execute(
            """CREATE TABLE IF NOT EXISTS authority_audit (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                audit_id TEXT NOT NULL UNIQUE,
                tenant_id TEXT NOT NULL,
                agent_id TEXT NOT NULL DEFAULT '',
                action TEXT NOT NULL,
                authority_state TEXT NOT NULL,
                policy_clause TEXT NOT NULL DEFAULT '',
                before_json TEXT NOT NULL DEFAULT '{}',
                after_json TEXT NOT NULL DEFAULT '{}',
                reversibility TEXT NOT NULL DEFAULT 'reversible',
                reversible INTEGER NOT NULL DEFAULT 1,
                actor TEXT NOT NULL DEFAULT '',
                detail TEXT NOT NULL DEFAULT '',
                ts TEXT NOT NULL,
                ts_epoch REAL NOT NULL,
                prev_hash TEXT NOT NULL DEFAULT '',
                row_hash TEXT NOT NULL DEFAULT ''
            )"""
        )
        c.execute("CREATE INDEX IF NOT EXISTS idx_auth_audit_tenant_seq ON authority_audit(tenant_id, seq)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_cap_counters_lookup ON cap_counters(tenant_id, agent_id, counter_key)")
        c.commit()

    # ---- audit (append-only, hash-chained, server-core only) ----

    def _last_hash(self, tenant_id: str) -> str:
        row = self._conn.execute(
            "SELECT row_hash FROM authority_audit WHERE tenant_id = ? ORDER BY seq DESC LIMIT 1",
            (tenant_id,),
        ).fetchone()
        return row[0] if row and row[0] else ("0" * 64)

    def append_audit(
        self,
        *,
        tenant_id: str,
        agent_id: str,
        action: str,
        authority_state: str,
        policy_clause: str = "",
        before: Optional[Dict[str, Any]] = None,
        after: Optional[Dict[str, Any]] = None,
        reversibility: str = "reversible",
        reversible: bool = True,
        actor: str = "",
        detail: str = "",
        ts_epoch: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Append-only, hash-chained audit row. This is the ONLY audit write path."""
        if authority_state not in VALID_AUTHORITY_STATES:
            raise ValueError(f"invalid authority_state: {authority_state}")
        tid = (tenant_id or "").strip().lower()
        if not tid:
            raise ValueError("tenant_id required")
        now = _now() if ts_epoch is None else float(ts_epoch)
        prev = self._last_hash(tid)
        payload = {
            "audit_id": _new_id("aud"),
            "tenant_id": tid,
            "agent_id": (agent_id or "").strip(),
            "action": (action or "").strip(),
            "authority_state": authority_state,
            "policy_clause": policy_clause or "",
            "before": before or {},
            "after": after or {},
            "reversibility": reversibility,
            "reversible": bool(reversible),
            "actor": (actor or "").strip(),
            "detail": detail or "",
            "ts": _iso(now),
            "ts_epoch": now,
            "prev_hash": prev,
        }
        # Hash covers the full payload including prev_hash (chain).
        row_hash = _sha256(_canon(payload))
        payload["row_hash"] = row_hash
        self._conn.execute(
            """INSERT INTO authority_audit
               (audit_id, tenant_id, agent_id, action, authority_state, policy_clause,
                before_json, after_json, reversibility, reversible, actor, detail,
                ts, ts_epoch, prev_hash, row_hash)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                payload["audit_id"], tid, payload["agent_id"], payload["action"],
                payload["authority_state"], payload["policy_clause"],
                _canon(payload["before"]), _canon(payload["after"]),
                payload["reversibility"], 1 if payload["reversible"] else 0,
                payload["actor"], payload["detail"], payload["ts"], payload["ts_epoch"],
                prev, row_hash,
            ),
        )
        self._conn.commit()
        return payload

    def list_audit(self, tenant_id: str, limit: int = 200) -> List[Dict[str, Any]]:
        tid = (tenant_id or "").strip().lower()
        rows = self._conn.execute(
            """SELECT audit_id, tenant_id, agent_id, action, authority_state, policy_clause,
                      before_json, after_json, reversibility, reversible, actor, detail, ts, ts_epoch, prev_hash, row_hash
               FROM authority_audit WHERE tenant_id = ? ORDER BY seq DESC LIMIT ?""",
            (tid, max(1, min(int(limit or 200), 1000))),
        ).fetchall()
        out = []
        for r in rows:
            out.append({
                "audit_id": r[0], "tenant_id": r[1], "agent_id": r[2], "action": r[3],
                "authority_state": r[4], "policy_clause": r[5],
                "before": json.loads(r[6] or "{}"), "after": json.loads(r[7] or "{}"),
                "reversibility": r[8], "reversible": bool(r[9]), "actor": r[10], "detail": r[11],
                "ts": r[12], "ts_epoch": r[13], "prev_hash": r[14], "row_hash": r[15],
            })
        return out

    def find_send_by_provider_id(self, provider_id: str) -> Optional[Dict[str, Any]]:
        """Look up a send_handed_off row by provider_id (webhook tenant attribution).

        HSEC binding: webhook tenant attribution comes ONLY from our own
        send_handed_off rows via provider_id lookup — never from the webhook body.
        """
        pid = (provider_id or "").strip()
        if not pid:
            return None
        rows = self._conn.execute(
            """SELECT audit_id, tenant_id, agent_id, action, authority_state, policy_clause,
                      before_json, after_json, reversibility, reversible, actor, detail, ts, ts_epoch
               FROM authority_audit
               WHERE action = 'send_handed_off' AND after_json LIKE ?
               ORDER BY seq DESC LIMIT 5""",
            (f'%"{pid}"%',),
        ).fetchall()
        for r in rows:
            after = json.loads(r[7] or "{}")
            if (after.get("provider_id") or "").strip() == pid:
                return {
                    "audit_id": r[0], "tenant_id": r[1], "agent_id": r[2], "action": r[3],
                    "authority_state": r[4], "policy_clause": r[5],
                    "before": json.loads(r[6] or "{}"), "after": after,
                    "reversibility": r[8], "reversible": bool(r[9]), "actor": r[10], "detail": r[11],
                    "ts": r[12], "ts_epoch": r[13],
                }
        return None

    def find_send_by_phone(self, phone: str) -> Optional[Dict[str, Any]]:
        """Most recent send_handed_off to this phone (inbound STOP/START attribution).

        Inbound Twilio MessageSid is not our outbound provider_id, so opt-out
        webhooks resolve the tenant from the phone we last messaged.
        """
        num = (phone or "").strip()
        digits = "".join(c for c in num if c.isdigit())
        if len(digits) < 10:
            return None
        rows = self._conn.execute(
            """SELECT audit_id, tenant_id, agent_id, action, authority_state, policy_clause,
                      before_json, after_json, reversibility, reversible, actor, detail, ts, ts_epoch
               FROM authority_audit
               WHERE action = 'send_handed_off'
               ORDER BY seq DESC LIMIT 200"""
        ).fetchall()
        for r in rows:
            after = json.loads(r[7] or "{}")
            before = json.loads(r[6] or "{}")
            for field in (after, before):
                for key in ("to_email", "to_phone", "phone"):
                    val = str(field.get(key) or "")
                    vd = "".join(c for c in val if c.isdigit())
                    if vd and vd[-10:] == digits[-10:]:
                        return {
                            "audit_id": r[0], "tenant_id": r[1], "agent_id": r[2], "action": r[3],
                            "authority_state": r[4], "policy_clause": r[5],
                            "before": before, "after": after,
                            "reversibility": r[8], "reversible": bool(r[9]), "actor": r[10], "detail": r[11],
                            "ts": r[12], "ts_epoch": r[13],
                        }
        return None

    def verify_audit_chain(self, tenant_id: str) -> Dict[str, Any]:
        """Verify hash chain integrity for a tenant. Returns {ok, count, broken_at}."""
        tid = (tenant_id or "").strip().lower()
        rows = self._conn.execute(
            """SELECT seq, audit_id, tenant_id, agent_id, action, authority_state, policy_clause,
                      before_json, after_json, reversibility, reversible, actor, detail, ts, ts_epoch, prev_hash, row_hash
               FROM authority_audit WHERE tenant_id = ? ORDER BY seq ASC""",
            (tid,),
        ).fetchall()
        prev = "0" * 64
        for r in rows:
            payload = {
                "audit_id": r[1], "tenant_id": r[2], "agent_id": r[3], "action": r[4],
                "authority_state": r[5], "policy_clause": r[6],
                "before": json.loads(r[7] or "{}"), "after": json.loads(r[8] or "{}"),
                "reversibility": r[9], "reversible": bool(r[10]), "actor": r[11], "detail": r[12],
                "ts": r[13], "ts_epoch": r[14], "prev_hash": r[15],
            }
            expect = _sha256(_canon(payload))
            if r[15] != prev or r[16] != expect:
                return {"ok": False, "count": len(rows), "broken_at_seq": r[0]}
            prev = r[16]
        return {"ok": True, "count": len(rows), "broken_at_seq": None}

    def _reconcile_handoff_rows(self) -> None:
        """Crash-recovery: rows stuck at reversibility='handoff' mean the process died between
        provider success and the audit flip. If the queue item is SENT, mark handed_off (not
        reversible). Conservative: never mark handed_off without SENT evidence."""
        try:
            rows = self._conn.execute(
                "SELECT audit_id, tenant_id, before_json, after_json FROM authority_audit WHERE reversibility = 'handoff'"
            ).fetchall()
        except Exception:
            return
        for audit_id, tid, before_json, after_json in rows:
            before = json.loads(before_json or "{}")
            after = json.loads(after_json or "{}")
            item_id = (before.get("item_id") or after.get("item_id") or "")
            if not item_id:
                continue
            q = self._conn.execute("SELECT status FROM queue WHERE tenant_id = ? AND id = ?", (tid, item_id)).fetchone()
            if q and (q[0] or "").upper() == "SENT":
                # Flip the specific row in place by appending a corrective audit (append-only).
                # The original row remains as evidence of the handoff window.
                self.append_audit(
                    tenant_id=tid,
                    agent_id=after.get("agent_id") or before.get("agent_id") or "",
                    action="send_handoff_reconciled",
                    authority_state=AUTH_GATED,
                    policy_clause="reversibility_reconcile",
                    before={"audit_id": audit_id, "reversibility": "handoff", "item_id": item_id},
                    after={"reversibility": "handed_off", "reversible": False, "item_id": item_id, "evidence": "queue_status=SENT"},
                    reversibility="handed_off",
                    reversible=False,
                    actor="system:reconcile",
                    detail="Crash-recovery: provider handoff completed (queue SENT) but audit flip was missing.",
                )

    # ---- scopes (explicit allow-set, default draft only) ----

    def get_scopes(self, tenant_id: str, agent_id: str) -> List[str]:
        tid = (tenant_id or "").strip().lower()
        aid = (agent_id or "").strip()
        rows = self._conn.execute(
            "SELECT capability FROM agent_scopes WHERE tenant_id = ? AND agent_id = ? ORDER BY capability",
            (tid, aid),
        ).fetchall()
        caps = [r[0] for r in rows if r[0] in VALID_CAPABILITIES]
        return caps if caps else list(DEFAULT_CAPS)

    def grant_scope(self, tenant_id: str, agent_id: str, capability: str, actor: str) -> Dict[str, Any]:
        """Owner-gated. Audited. Send caps grantable only while SEND_AUTHORITY_ENABLED."""
        tid = (tenant_id or "").strip().lower()
        aid = (agent_id or "").strip()
        cap = (capability or "").strip()
        if not tid or not aid:
            raise ValueError("tenant_id and agent_id required")
        if cap not in VALID_CAPABILITIES:
            raise ValueError(f"invalid capability: {cap}")
        if cap not in GRANTABLE_CAPABILITIES:
            raise ValueError(f"capability_not_grantable: {cap} (send authority disabled)")
        # No dual send grants.
        existing = set(self.get_scopes(tid, aid))
        if cap in SEND_CAPS and (existing & SEND_CAPS):
            raise ValueError("dual_send_grant_forbidden")
        if cap == CAP_SEND_EXCEPTION and CAP_SEND_POLICY in existing:
            raise ValueError("dual_send_grant_forbidden")
        if cap == CAP_SEND_POLICY and CAP_SEND_EXCEPTION in existing:
            raise ValueError("dual_send_grant_forbidden")
        before = {"agent_id": aid, "scopes": sorted(existing)}
        self._conn.execute(
            "INSERT OR REPLACE INTO agent_scopes (tenant_id, agent_id, capability, granted_by, granted_at) VALUES (?, ?, ?, ?, ?)",
            (tid, aid, cap, (actor or "").strip().lower(), _now()),
        )
        self._conn.commit()
        after_caps = self.get_scopes(tid, aid)
        self.append_audit(
            tenant_id=tid, agent_id=aid, action="scope_grant", authority_state=AUTH_GATED,
            policy_clause="owner_gated_scope_grant",
            before=before, after={"agent_id": aid, "scopes": sorted(after_caps), "granted": cap},
            reversibility="reversible", reversible=True, actor=actor,
            detail=f"Granted {cap} to {aid}",
        )
        return {"agent_id": aid, "scopes": after_caps}

    def revoke_scope(self, tenant_id: str, agent_id: str, capability: str, actor: str) -> Dict[str, Any]:
        """Owner-gated. Audited."""
        tid = (tenant_id or "").strip().lower()
        aid = (agent_id or "").strip()
        cap = (capability or "").strip()
        if cap not in VALID_CAPABILITIES:
            raise ValueError(f"invalid capability: {cap}")
        before = {"agent_id": aid, "scopes": sorted(set(self.get_scopes(tid, aid)))}
        self._conn.execute(
            "DELETE FROM agent_scopes WHERE tenant_id = ? AND agent_id = ? AND capability = ?",
            (tid, aid, cap),
        )
        self._conn.commit()
        after_caps = self.get_scopes(tid, aid)
        self.append_audit(
            tenant_id=tid, agent_id=aid, action="scope_revoke", authority_state=AUTH_GATED,
            policy_clause="owner_gated_scope_revoke",
            before=before, after={"agent_id": aid, "scopes": sorted(after_caps), "revoked": cap},
            reversibility="reversible", reversible=True, actor=actor,
            detail=f"Revoked {cap} from {aid}",
        )
        return {"agent_id": aid, "scopes": after_caps}

    def has_scope(self, tenant_id: str, agent_id: str, capability: str) -> bool:
        return capability in set(self.get_scopes(tenant_id, agent_id))

    # ---- per-agent freeze (kill switch to draft-only, instant, audited) ----

    def is_frozen(self, tenant_id: str, agent_id: str) -> bool:
        tid = (tenant_id or "").strip().lower()
        aid = (agent_id or "").strip()
        row = self._conn.execute(
            "SELECT frozen FROM agent_freeze WHERE tenant_id = ? AND agent_id = ?", (tid, aid)
        ).fetchone()
        return bool(row[0]) if row else False

    def set_freeze(self, tenant_id: str, agent_id: str, frozen: bool, actor: str, reason: str = "") -> Dict[str, Any]:
        tid = (tenant_id or "").strip().lower()
        aid = (agent_id or "").strip()
        before = {"agent_id": aid, "frozen": self.is_frozen(tid, aid)}
        now = _now()
        self._conn.execute(
            """INSERT INTO agent_freeze (tenant_id, agent_id, frozen, reason, updated_by, updated_at)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(tenant_id, agent_id) DO UPDATE SET
                 frozen=excluded.frozen, reason=excluded.reason, updated_by=excluded.updated_by, updated_at=excluded.updated_at""",
            (tid, aid, 1 if frozen else 0, reason or "", (actor or "").strip().lower(), now),
        )
        self._conn.commit()
        after = {"agent_id": aid, "frozen": bool(frozen), "reason": reason or ""}
        self.append_audit(
            tenant_id=tid, agent_id=aid, action=("agent_frozen" if frozen else "agent_unfrozen"),
            authority_state=AUTH_GATED, policy_clause="owner_gated_freeze",
            before=before, after=after, reversibility="reversible", reversible=True,
            actor=actor, detail=reason or ("Frozen to draft-only" if frozen else "Unfrozen"),
        )
        return after

    # ---- rung (auto-demote on bad signal; re-raise human only) ----

    def get_rung(self, tenant_id: str, agent_id: str) -> str:
        tid = (tenant_id or "").strip().lower()
        aid = (agent_id or "").strip()
        row = self._conn.execute(
            "SELECT rung FROM agent_rung WHERE tenant_id = ? AND agent_id = ?", (tid, aid)
        ).fetchone()
        return (row[0] if row and row[0] else "draft_only")

    def demote_rung(self, tenant_id: str, agent_id: str, reason: str, actor: str, signal: str = "") -> Dict[str, Any]:
        """Auto-demote to draft_only. Allowed reasons are bounded."""
        if reason not in DEMOTION_REASONS:
            raise ValueError(f"invalid_demotion_reason: {reason}")
        tid = (tenant_id or "").strip().lower()
        aid = (agent_id or "").strip()
        before = {"agent_id": aid, "rung": self.get_rung(tid, aid)}
        now = _now()
        self._conn.execute(
            """INSERT INTO agent_rung (tenant_id, agent_id, rung, reason, updated_by, updated_at)
               VALUES (?, ?, 'draft_only', ?, ?, ?)
               ON CONFLICT(tenant_id, agent_id) DO UPDATE SET
                 rung='draft_only', reason=excluded.reason, updated_by=excluded.updated_by, updated_at=excluded.updated_at""",
            (tid, aid, reason, (actor or "system").strip().lower(), now),
        )
        self._conn.commit()
        after = {"agent_id": aid, "rung": "draft_only", "reason": reason, "signal": signal or ""}
        self.append_audit(
            tenant_id=tid, agent_id=aid, action="rung_demoted", authority_state=AUTH_GATED,
            policy_clause=f"demotion:{reason}",
            before=before, after=after, reversibility="reversible", reversible=True,
            actor=actor, detail=f"Demoted to draft_only: {reason} {signal}".strip(),
        )
        return after

    def raise_rung(self, tenant_id: str, agent_id: str, rung: str, actor: str, reason: str = "") -> Dict[str, Any]:
        """Human-only re-raise. Step 1: policy_send cannot be raised while SEND_AUTHORITY_ENABLED is False."""
        tid = (tenant_id or "").strip().lower()
        aid = (agent_id or "").strip()
        if rung not in ("draft_only", "policy_send"):
            raise ValueError("invalid_rung")
        if rung == "policy_send" and not SEND_AUTHORITY_ENABLED:
            raise ValueError("send_authority_disabled: policy_send cannot be enabled in Step 1")
        before = {"agent_id": aid, "rung": self.get_rung(tid, aid)}
        now = _now()
        self._conn.execute(
            """INSERT INTO agent_rung (tenant_id, agent_id, rung, reason, updated_by, updated_at)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(tenant_id, agent_id) DO UPDATE SET
                 rung=excluded.rung, reason=excluded.reason, updated_by=excluded.updated_by, updated_at=excluded.updated_at""",
            (tid, aid, rung, reason or "human_raise", (actor or "").strip().lower(), now),
        )
        self._conn.commit()
        after = {"agent_id": aid, "rung": rung, "reason": reason or "human_raise"}
        self.append_audit(
            tenant_id=tid, agent_id=aid, action="rung_raised", authority_state=AUTH_GATED,
            policy_clause="owner_gated_rung_raise",
            before=before, after=after, reversibility="reversible", reversible=True,
            actor=actor, detail=f"Raised rung to {rung}",
        )
        return after

    # ---- policy config (owner-gated, audited) ----

    def get_policy_config(self, tenant_id: str) -> Dict[str, Any]:
        tid = (tenant_id or "").strip().lower()
        row = self._conn.execute(
            "SELECT config_json FROM policy_config WHERE tenant_id = ?", (tid,)
        ).fetchone()
        cfg = dict(DEFAULT_POLICY)
        if row and row[0]:
            try:
                stored = json.loads(row[0])
                if isinstance(stored, dict):
                    for k in DEFAULT_POLICY:
                        if k in stored:
                            cfg[k] = stored[k]
            except Exception:
                # unknown/bad config state => fail closed by using defaults (conservative)
                pass
        return cfg

    def set_policy_config(self, tenant_id: str, patch: Dict[str, Any], actor: str) -> Dict[str, Any]:
        """Owner-gated. Audited. Only known numeric keys accepted."""
        tid = (tenant_id or "").strip().lower()
        if not tid:
            raise ValueError("tenant_id required")
        before = self.get_policy_config(tid)
        cfg = dict(before)
        for k, v in (patch or {}).items():
            if k not in DEFAULT_POLICY:
                raise ValueError(f"unknown_policy_key: {k}")
            if isinstance(DEFAULT_POLICY[k], int):
                iv = int(v)
                if iv < 0:
                    raise ValueError(f"invalid_policy_value: {k}")
                cfg[k] = iv
            else:
                cfg[k] = v
        now = _now()
        self._conn.execute(
            """INSERT INTO policy_config (tenant_id, config_json, updated_by, updated_at)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(tenant_id) DO UPDATE SET config_json=excluded.config_json, updated_by=excluded.updated_by, updated_at=excluded.updated_at""",
            (tid, _canon(cfg), (actor or "").strip().lower(), now),
        )
        self._conn.commit()
        self.append_audit(
            tenant_id=tid, agent_id="", action="policy_config_set", authority_state=AUTH_GATED,
            policy_clause="owner_gated_policy_config",
            before={"config": before}, after={"config": cfg, "patch": patch or {}},
            reversibility="reversible", reversible=True, actor=actor,
            detail="Policy/cap config updated",
        )
        return cfg

    # ---- template pins (approved hash/version) ----

    def approve_template_pin(
        self, tenant_id: str, template_id: str, task_type: str, draft_text: str, actor: str
    ) -> Dict[str, Any]:
        """Pin an approved template skeleton. Owner-gated action in API layer; audited here.

        Phase 5: `draft_text` is the TEMPLATE SKELETON (may contain {{placeholders}}).
        The hash covers the skeleton + task type. Send-time verification renders
        the skeleton with typed facts and requires an exact match.
        """
        tid = (tenant_id or "").strip().lower()
        tid_tpl = (template_id or "").strip()
        ttype = (task_type or "").strip()
        if not tid or not tid_tpl:
            raise ValueError("tenant_id and template_id required")
        skeleton = draft_text or ""
        th = template_hash(ttype, skeleton)
        now = _now()
        self._conn.execute(
            """INSERT OR REPLACE INTO template_pins
               (tenant_id, template_id, task_type, template_hash, skeleton, approved_by, approved_at, revoked_at, revoke_reason)
               VALUES (?, ?, ?, ?, ?, ?, ?, NULL, '')""",
            (tid, tid_tpl, ttype, th, skeleton, (actor or "").strip().lower(), now),
        )
        self._conn.commit()
        rec = {
            "template_id": tid_tpl,
            "task_type": ttype,
            "template_hash": th,
            "placeholders": extract_placeholders(skeleton),
        }
        self.append_audit(
            tenant_id=tid, agent_id="", action="template_pin_approved", authority_state=AUTH_GATED,
            policy_clause="owner_gated_template_approve",
            before={}, after=rec, reversibility="reversible", reversible=True,
            actor=actor, detail=f"Approved template pin {tid_tpl}",
        )
        return rec

    def revoke_template_pins(self, tenant_id: str, template_id: str, actor: str, reason: str = "revoked") -> int:
        tid = (tenant_id or "").strip().lower()
        tid_tpl = (template_id or "").strip()
        now = _now()
        cur = self._conn.execute(
            """UPDATE template_pins SET revoked_at = ?, revoke_reason = ?
               WHERE tenant_id = ? AND template_id = ? AND revoked_at IS NULL""",
            (now, reason, tid, tid_tpl),
        )
        self._conn.commit()
        count = cur.rowcount or 0
        if count:
            self.append_audit(
                tenant_id=tid, agent_id="", action="template_pin_revoked", authority_state=AUTH_GATED,
                policy_clause="owner_gated_template_revoke",
                before={"template_id": tid_tpl}, after={"template_id": tid_tpl, "revoked": count, "reason": reason},
                reversibility="reversible", reversible=True, actor=actor,
                detail=f"Revoked {count} template pin(s) for {tid_tpl}",
            )
        return count

    def is_template_pin_valid(
        self,
        tenant_id: str,
        template_id: str,
        task_type: str,
        draft_text: str,
        facts: Optional[Dict[str, Any]] = None,
    ) -> Tuple[bool, str]:
        """Valid only when an unrevoked pin exists AND the draft matches the
        skeleton render exactly.

        Phase 5 skeleton pinning:
        - Look up the stored skeleton for (tenant, template_id, task_type).
        - Verify draft == render(skeleton, facts) where every substituted value
          comes from the typed fact allowlist (per-field validated).
        - Extra sentences / malicious fact values are rejected (caller: needs-you).
        - Free-form AI text that does not match any pinned render is invalid.
        """
        tid = (tenant_id or "").strip().lower()
        tid_tpl = (template_id or "").strip()
        ttype = (task_type or "").strip()
        # Find the active pin skeleton for this template/task.
        row = self._conn.execute(
            """SELECT template_hash, skeleton FROM template_pins
               WHERE tenant_id = ? AND template_id = ? AND (task_type = ? OR task_type = '')
                 AND revoked_at IS NULL
               ORDER BY approved_at DESC LIMIT 1""",
            (tid, tid_tpl, ttype),
        ).fetchone()
        if not row:
            # Fall back: hash-match a pin that stored the draft as its own skeleton
            # (no-placeholder templates where draft == skeleton).
            th = template_hash(ttype, draft_text or "")
            row2 = self._conn.execute(
                """SELECT template_hash, skeleton FROM template_pins
                   WHERE tenant_id = ? AND template_id = ? AND template_hash = ? AND revoked_at IS NULL""",
                (tid, tid_tpl, th),
            ).fetchone()
            if row2:
                return True, th
            return False, th

        skeleton = row[1] or ""
        th = row[0] or template_hash(ttype, skeleton)
        # CAN-SPAM commercial footers are appended at draft/send time and are not
        # part of the pinned skeleton. Strip a recognized footer before comparing.
        try:
            from can_spam import strip_commercial_footer
            body_for_pin = strip_commercial_footer(draft_text or "")
        except Exception:
            body_for_pin = draft_text or ""
        # No placeholders: draft must be the skeleton itself (exact match).
        if not extract_placeholders(skeleton):
            if body_for_pin.strip() == skeleton.strip():
                return True, th
            return False, template_hash(ttype, draft_text or "")
        # Skeleton has placeholders: verify render(skeleton, facts) == draft.
        ok, reason = verify_template_render(skeleton, ttype, body_for_pin, facts or {})
        if ok:
            return True, th
        return False, template_hash(ttype, draft_text or "")

    # ---- persisted cap counters (survive restart; unknown state => fail closed) ----

    def _counter_window_start(self, now: float, window_sec: int) -> float:
        # Fixed windows; simple and restart-safe.
        return float(int(now // window_sec) * window_sec)

    def _counter_state(self, tenant_id: str, agent_id: str, counter_key: str, window_sec: int, now: float) -> Dict[str, Any]:
        """Read counter. Unknown/read error => fail closed signal."""
        tid = (tenant_id or "").strip().lower()
        aid = (agent_id or "").strip()
        ws = self._counter_window_start(now, window_sec)
        try:
            row = self._conn.execute(
                """SELECT count_value FROM cap_counters
                   WHERE tenant_id = ? AND agent_id = ? AND counter_key = ? AND window_start = ?""",
                (tid, aid, counter_key, ws),
            ).fetchone()
            return {"ok": True, "count": int(row[0]) if row else 0, "window_start": ws, "window_sec": window_sec}
        except Exception as e:
            return {"ok": False, "count": None, "window_start": ws, "window_sec": window_sec, "error": str(e)}

    def _counter_increment(self, tenant_id: str, agent_id: str, counter_key: str, window_sec: int, now: float, amount: int = 1) -> Dict[str, Any]:
        tid = (tenant_id or "").strip().lower()
        aid = (agent_id or "").strip()
        ws = self._counter_window_start(now, window_sec)
        row = self._conn.execute(
            """SELECT count_value FROM cap_counters
               WHERE tenant_id = ? AND agent_id = ? AND counter_key = ? AND window_start = ?""",
            (tid, aid, counter_key, ws),
        ).fetchone()
        if row:
            newv = int(row[0]) + int(amount)
            self._conn.execute(
                """UPDATE cap_counters SET count_value = ?, updated_at = ?
                   WHERE tenant_id = ? AND agent_id = ? AND counter_key = ? AND window_start = ?""",
                (newv, now, tid, aid, counter_key, ws),
            )
        else:
            newv = int(amount)
            self._conn.execute(
                """INSERT INTO cap_counters (tenant_id, agent_id, counter_key, window_start, window_sec, count_value, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (tid, aid, counter_key, ws, int(window_sec), newv, now),
            )
        self._conn.commit()
        return {"ok": True, "count": newv, "window_start": ws, "window_sec": window_sec}

    def peek_caps(self, tenant_id: str, agent_id: str, now: Optional[float] = None) -> Dict[str, Any]:
        """Read current cap counters (persisted). Unknown => fail closed flags."""
        t = _now() if now is None else float(now)
        cfg = self.get_policy_config(tenant_id)
        counters = {}
        def read(name, aid, key, window_sec):
            counters[name] = self._counter_state(tenant_id, aid, key, int(window_sec), t)
        read("tenant_send_hour", "", "send", cfg["cap_window_hour_sec"])
        read("tenant_send_day", "", "send", cfg["cap_window_day_sec"])
        read("agent_send_hour", agent_id, "send", cfg["cap_window_hour_sec"])
        read("agent_send_day", agent_id, "send", cfg["cap_window_day_sec"])
        read("tenant_spend_day", "", "spend_credits", cfg["cap_window_day_sec"])
        read("agent_spend_day", agent_id, "spend_credits", cfg["cap_window_day_sec"])
        read("agent_enroll_day", agent_id, "enroll_sequence", cfg["cap_window_day_sec"])
        read("tenant_enroll_day", "", "enroll_sequence", cfg["cap_window_day_sec"])
        return {"config": cfg, "counters": counters, "now": t}

    def check_and_reserve_send_caps(self, tenant_id: str, agent_id: str, now: Optional[float] = None) -> Tuple[bool, List[str], Dict[str, Any]]:
        """Check caps; if all pass, reserve (increment) atomically-ish for this decision.

        Persisted counters survive restart. Unknown state => fail closed.
        Reservation happens here so a passed check consumes capacity.
        """
        t = _now() if now is None else float(now)
        cfg = self.get_policy_config(tenant_id)
        failures: List[str] = []
        snapshot = self.peek_caps(tenant_id, agent_id, now=t)
        counters = snapshot["counters"]
        # Fail closed on unknown counter state.
        for name, st in counters.items():
            if not st.get("ok"):
                failures.append(f"cap_unknown_state:{name}")
        if failures:
            return False, failures, snapshot

        checks = [
            ("tenant_send_per_hour", counters["tenant_send_hour"]["count"], cfg["tenant_send_per_hour"]),
            ("tenant_send_per_day", counters["tenant_send_day"]["count"], cfg["tenant_send_per_day"]),
            ("agent_send_per_hour", counters["agent_send_hour"]["count"], cfg["agent_send_per_hour"]),
            ("agent_send_per_day", counters["agent_send_day"]["count"], cfg["agent_send_per_day"]),
        ]
        for name, count, limit in checks:
            if int(count) >= int(limit):
                failures.append(f"cap_exceeded:{name}")
        if failures:
            return False, failures, snapshot

        # Reserve: increment send counters (tenant + agent, hour + day).
        for aid, key, window_sec in [
            ("", "send", cfg["cap_window_hour_sec"]),
            ("", "send", cfg["cap_window_day_sec"]),
            (agent_id, "send", cfg["cap_window_hour_sec"]),
            (agent_id, "send", cfg["cap_window_day_sec"]),
        ]:
            self._counter_increment(tenant_id, aid, key, int(window_sec), t, 1)
        snapshot_after = self.peek_caps(tenant_id, agent_id, now=t)
        return True, [], snapshot_after

    def check_and_reserve_enroll_cap(self, tenant_id: str, agent_id: str, count: int = 1, now: Optional[float] = None) -> Tuple[bool, List[str], Dict[str, Any]]:
        t = _now() if now is None else float(now)
        cfg = self.get_policy_config(tenant_id)
        snap = self.peek_caps(tenant_id, agent_id, now=t)
        failures = []
        for name in ("agent_enroll_day", "tenant_enroll_day"):
            st = snap["counters"][name]
            if not st.get("ok"):
                failures.append(f"cap_unknown_state:{name}")
        if failures:
            return False, failures, snap
        if int(snap["counters"]["agent_enroll_day"]["count"]) + count > int(cfg["sequence_enroll_per_day"]):
            failures.append("cap_exceeded:agent_enroll_per_day")
        if int(snap["counters"]["tenant_enroll_day"]["count"]) + count > int(cfg["sequence_enroll_per_day"]):
            failures.append("cap_exceeded:tenant_enroll_per_day")
        if failures:
            return False, failures, snap
        self._counter_increment(tenant_id, agent_id, "enroll_sequence", int(cfg["cap_window_day_sec"]), t, count)
        self._counter_increment(tenant_id, "", "enroll_sequence", int(cfg["cap_window_day_sec"]), t, count)
        return True, [], self.peek_caps(tenant_id, agent_id, now=t)

    # ---- policy evaluation (send-time, templates-only, fail closed) ----

    def evaluate_send_policy(
        self,
        *,
        tenant_id: str,
        agent_id: str,
        item: Dict[str, Any],
        opportunity: Optional[Dict[str, Any]],
        now: Optional[float] = None,
    ) -> PolicyDecision:
        """Evaluate ALL send clauses at send time. No silent fallback to send.

        item must contain: id, task_type, draft_text, to_email, opportunity_id, template_id (optional),
        channel (optional, default email), status.
        """
        t = _now() if now is None else float(now)
        cfg = self.get_policy_config(tenant_id)
        matched: List[str] = []
        failed: List[str] = []
        snap: Dict[str, Any] = {"config": cfg, "send_authority_enabled": SEND_AUTHORITY_ENABLED}

        # Clause 0: global/agent mode gates.
        if not SEND_AUTHORITY_ENABLED:
            failed.append("send_authority_disabled")
        else:
            matched.append("send_authority_enabled")

        if self.is_frozen(tenant_id, agent_id):
            failed.append("agent_frozen_draft_only")
        else:
            matched.append("agent_not_frozen")

        rung = self.get_rung(tenant_id, agent_id)
        snap["rung"] = rung
        if rung != "policy_send":
            failed.append("agent_rung_not_policy_send")
        else:
            matched.append("agent_rung_policy_send")

        scopes = set(self.get_scopes(tenant_id, agent_id))
        snap["scopes"] = sorted(scopes)
        if CAP_SEND_POLICY in scopes and CAP_SEND_EXCEPTION in scopes:
            failed.append("dual_send_scope_forbidden")
        elif CAP_SEND_POLICY not in scopes:
            failed.append("missing_scope:send_policy")
        else:
            matched.append("scope_send_policy_present")
            if CAP_SEND_EXCEPTION in scopes:
                failed.append("dual_send_scope_forbidden")
            else:
                matched.append("no_dual_send_scope")

        # Clause: channel allowed.
        channel = (item.get("channel") or CHANNEL_EMAIL).strip().lower()
        snap["channel"] = channel
        if channel not in ALLOWED_CHANNELS:
            failed.append("channel_not_allowed")
        else:
            matched.append("channel_allowed")

        # Clause: approved template_id pinned to template hash/version.
        template_id = (item.get("template_id") or item.get("task_type") or "").strip()
        task_type = (item.get("task_type") or "").strip()
        draft_text = item.get("draft_text") or ""
        facts = item.get("facts") if isinstance(item.get("facts"), dict) else {}
        snap["template_id"] = template_id
        valid_pin, th = self.is_template_pin_valid(tenant_id, template_id, task_type, draft_text, facts=facts)
        snap["template_hash"] = th
        if not template_id:
            failed.append("missing_template_id")
        elif valid_pin:
            matched.append("template_pin_valid")
        else:
            failed.append("template_pin_invalid_or_unapproved")

        # Clause: recipient is known CRM contact on that opportunity (send-time re-eval).
        to_email = (item.get("to_email") or "").strip().lower()
        opp_id = (item.get("opportunity_id") or "").strip()
        snap["to_email"] = to_email
        snap["opportunity_id"] = opp_id
        if not to_email or "@" not in to_email:
            failed.append("recipient_missing")
        else:
            matched.append("recipient_present")

        if not opportunity:
            failed.append("opportunity_not_found")
        else:
            opp_match = (opportunity.get("opportunity_id") or "").strip() == opp_id
            if not opp_match:
                failed.append("opportunity_mismatch")
            else:
                matched.append("opportunity_match")
            contact_email = (opportunity.get("email") or opportunity.get("contact_email") or "").strip().lower()
            snap["contact_email"] = contact_email
            if contact_email and to_email and contact_email == to_email:
                matched.append("recipient_is_known_contact_on_opportunity")
            else:
                failed.append("recipient_not_known_contact_on_opportunity")

        # Clause: caps not exceeded (persisted counters). Unknown => fail closed.
        cap_snapshot = self.peek_caps(tenant_id, agent_id, now=t)
        snap["caps"] = cap_snapshot
        # Evaluate cap limits without reserving (reservation happens only on actual allowed send path).
        cfg2 = cap_snapshot["config"]
        counters = cap_snapshot["counters"]
        cap_unknown = [name for name, st in counters.items() if not st.get("ok")]
        if cap_unknown:
            failed.extend([f"cap_unknown_state:{n}" for n in sorted(cap_unknown)])
        else:
            cap_checks = [
                ("tenant_send_per_hour", counters["tenant_send_hour"]["count"], cfg2["tenant_send_per_hour"]),
                ("tenant_send_per_day", counters["tenant_send_day"]["count"], cfg2["tenant_send_per_day"]),
                ("agent_send_per_hour", counters["agent_send_hour"]["count"], cfg2["agent_send_per_hour"]),
                ("agent_send_per_day", counters["agent_send_day"]["count"], cfg2["agent_send_per_day"]),
            ]
            cap_failed = False
            for name, count, limit in cap_checks:
                if int(count) >= int(limit):
                    failed.append(f"cap_exceeded:{name}")
                    cap_failed = True
            if not cap_failed:
                matched.append("caps_within_limits")

        allowed = len(failed) == 0
        # Step 1: even if somehow allowed would be true, send authority is disabled so fail.
        if SEND_AUTHORITY_ENABLED is False:
            allowed = False
            if "send_authority_disabled" not in failed:
                failed.append("send_authority_disabled")

        if allowed:
            return PolicyDecision(True, AUTH_AUTO, "all_policy_clauses_passed", [], matched, snap)
        # Any failed clause => needs-you / gated (no silent fallback to send).
        state = AUTH_GATED if ("send_authority_disabled" in failed or "agent_frozen_draft_only" in failed) else AUTH_NEEDS_YOU
        reason = failed[0] if failed else "policy_denied"
        return PolicyDecision(False, state, reason, failed, matched, snap)

    # ---- high-level audited actions ----

    def record_complaint_signal(
        self, *, tenant_id: str, agent_id: str, signal: str, actor: str, item_id: str = "", detail: str = ""
    ) -> Dict[str, Any]:
        if signal not in COMPLAINT_SIGNALS:
            raise ValueError(f"invalid_complaint_signal: {signal}")
        demotion = self.demote_rung(tenant_id, agent_id, signal, actor=actor, signal=signal)
        self.append_audit(
            tenant_id=tenant_id, agent_id=agent_id, action="complaint_signal",
            authority_state=AUTH_GATED, policy_clause=f"complaint:{signal}",
            before={"item_id": item_id}, after={"signal": signal, "demoted_to": "draft_only"},
            reversibility="reversible", reversible=True, actor=actor,
            detail=detail or f"Complaint signal {signal} for item {item_id}",
        )
        return demotion

    def note_send_blocked(
        self, *, tenant_id: str, agent_id: str, item: Dict[str, Any], decision: PolicyDecision, actor: str
    ) -> Dict[str, Any]:
        """Record a blocked send attempt. Auto-demotes on off-policy attempt / cap breach."""
        reason = "off_policy_send_attempt"
        if any(f.startswith("cap_exceeded:") or f.startswith("cap_unknown_state:") for f in decision.failed_clauses):
            reason = "cap_breach"
        # Demotion on concrete signals only (off-policy attempt / cap breach).
        self.demote_rung(tenant_id, agent_id, reason, actor=actor, signal=reason)
        return self.append_audit(
            tenant_id=tenant_id, agent_id=agent_id, action="send_blocked",
            authority_state=decision.authority_state,
            policy_clause=";".join(decision.failed_clauses) or decision.reason,
            before={"item_id": item.get("id"), "opportunity_id": item.get("opportunity_id"), "to_email": item.get("to_email")},
            after={"decision": decision.to_dict(), "demoted_to": "draft_only", "demotion_reason": reason},
            reversibility="reversible", reversible=True, actor=actor,
            detail=f"Send blocked: {decision.reason}",
        )

    def record_send_handoff_started(
        self, *, tenant_id: str, agent_id: str, item: Dict[str, Any], decision: PolicyDecision, actor: str,
        authority_state: str,
    ) -> Dict[str, Any]:
        """Record that send passed policy and is about to be handed to provider.

        Reversibility is 'handoff_pending' / reversible=True UNTIL provider confirms.
        authority_state is required (no default): 'human_approved' for one-push,
        'auto' for policy auto-send. Forgetting to declare it fails loudly
        instead of silently claiming auto (HSEC hardening after 82b063c0).
        """
        if authority_state not in VALID_AUTHORITY_STATES:
            raise ValueError(f"authority_state required and must be one of {VALID_AUTHORITY_STATES}: {authority_state!r}")
        return self.append_audit(
            tenant_id=tenant_id, agent_id=agent_id, action="send_handoff_started",
            authority_state=authority_state, policy_clause=";".join(decision.matched_clauses),
            before={"item_id": item.get("id"), "status": item.get("status"), "to_email": item.get("to_email")},
            after={"item_id": item.get("id"), "handoff": "started"},
            reversibility="before_provider_handoff", reversible=True, actor=actor,
            detail="Policy passed; handing off to provider (reversible until handoff confirms)",
        )

    def record_send_handed_off(
        self, *, tenant_id: str, agent_id: str, item_id: str, to_email: str, provider: str, provider_id: str, actor: str,
        authority_state: str,
    ) -> Dict[str, Any]:
        """Provider accepted the message. NOT reversible after handoff.

        authority_state is required (no default): 'human_approved' for one-push,
        'auto' for policy auto-send. Invalid or missing state fails loudly.
        """
        if authority_state not in VALID_AUTHORITY_STATES:
            raise ValueError(f"authority_state required and must be one of {VALID_AUTHORITY_STATES}: {authority_state!r}")
        state = authority_state
        return self.append_audit(
            tenant_id=tenant_id, agent_id=agent_id, action="send_handed_off",
            authority_state=state, policy_clause="provider_accepted",
            before={"item_id": item_id, "to_email": to_email, "reversible": True},
            after={"item_id": item_id, "to_email": to_email, "provider": provider, "provider_id": provider_id, "reversible": False},
            reversibility="handed_off", reversible=False, actor=actor,
            detail=f"Provider accepted send; not reversible after handoff (provider_id={provider_id})",
        )

    def record_send_provider_failure(
        self, *, tenant_id: str, agent_id: str, item_id: str, to_email: str, error: str, actor: str
    ) -> Dict[str, Any]:
        """Provider did not accept; still reversible (nothing handed off)."""
        return self.append_audit(
            tenant_id=tenant_id, agent_id=agent_id, action="send_provider_failed",
            authority_state=AUTH_NEEDS_YOU, policy_clause="provider_not_accepted",
            before={"item_id": item_id, "to_email": to_email},
            after={"item_id": item_id, "to_email": to_email, "error": error, "reversible": True},
            reversibility="before_provider_handoff", reversible=True, actor=actor,
            detail=f"Provider did not accept send: {error}",
        )
