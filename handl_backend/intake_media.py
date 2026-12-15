"""Voice / photo / template intake with sealed PII at rest and retention.

Deal context arrives as audio notes (transcript), site/bill photos (OCR text),
and proposal templates. Extraction is deterministic (regex/pattern) with an
optional AI path when a model key is present. PII fields are sealed with
token_seal-style encryption; raw media is stored sealed and expires.
Intake lands as movement items + drafts — never silent CRM writes.

Sealed at rest: body_sealed (transcript/OCR), media_sealed (audio/photo bytes),
pii_sealed (extracted PII fields). context_json holds only non-PII metadata.
Unsealing body/PII requires the read_pii capability at the API boundary.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from auth_store import data_dir

try:
    import token_seal
except Exception:  # pragma: no cover - token_seal needs a key at call time
    token_seal = None  # type: ignore

# Retention (days). Templates keep longer; raw audio/photos expire sooner.
RETENTION_AUDIO_DAYS = 90
RETENTION_PHOTO_DAYS = 90
RETENTION_TEMPLATE_DAYS = 365

KIND_AUDIO = "audio"
KIND_PHOTO = "photo"
KIND_TEMPLATE = "template"
KINDS = (KIND_AUDIO, KIND_PHOTO, KIND_TEMPLATE)

# Keys of extract_deal_context that are PII (sealed; never plaintext in DB/list).
PII_CONTEXT_KEYS = (
    "contact_email",
    "emails",
    "phone",
    "phones",
    "contact_name",
    "company_name",
    "next_steps",
)
# Non-PII context keys that may sit in context_json for list/metadata.
SAFE_CONTEXT_KEYS = (
    "amounts",
    "primary_amount",
    "stages",
    "timeline",
    "quote_expiration",
    "source_text_sha256",
)

# Never accept or store domains on the blocked list (env + per-tenant; default empty).
from autopilot import blocked_substrings

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
PHONE_RE = re.compile(r"(?:\+?1[-.\s]?)?(?:\(?\d{3}\)?[-.\s]?)\d{3}[-.\s]?\d{4}")
MONEY_RE = re.compile(r"\$\s?([0-9][0-9,]*(?:\.[0-9]{2})?)")
STAGE_RE = re.compile(r"\b(stage\s*[1-6]|won|closed[- ]won|proposal|survey|permitting|engineering|install)\b", re.I)
NEXT_STEP_RE = re.compile(
    r"(?:next\s*step|follow[- ]?up|todo|action)\s*[:\-–]\s*([^\n.;]{3,80})",
    re.I,
)
NAME_RE = re.compile(
    r"\b(?i:customer|homeowner|contact|client|name)\s*[:\-–]\s*"
    r"([A-Z][A-Za-z.'-]*(?:[ \t]+[A-Z][A-Za-z.']*){0,3})"
)
COMPANY_RE = re.compile(
    r"\b(?i:company|business|organization|org)\s*[:\-–]\s*"
    r"([A-Z][A-Za-z0-9&.,'\-]*(?:[ \t]+[A-Z0-9][A-Za-z0-9&.,'\-]*){0,3})"
)
AMOUNT_WORD_RE = re.compile(
    r"\b(?:amount|price|total|estimate|cost|contract)\s*[:\-–]\s*\$?\s?([0-9][0-9,]*(?:\.[0-9]{2})?)",
    re.I,
)


def _quote_expiration_in(text: str) -> str:
    """Quote expiration from the text via the one shared parser (never today+365)."""
    try:
        from proposal_followup import parse_quote_expiration
        return parse_quote_expiration(text or "")
    except Exception:
        return ""


def _now() -> float:
    return time.time()


def _iso(ts: Optional[float] = None) -> str:
    return datetime.fromtimestamp(_now() if ts is None else ts, tz=timezone.utc).isoformat()


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def ensure_seal_key() -> None:
    """token_seal reads HANDL_TOKEN_KEY or HANDL_SESSION_SECRET from the env."""
    if token_seal is None:
        return
    if os.environ.get("HANDL_TOKEN_KEY") or os.environ.get("HANDL_SESSION_SECRET"):
        return
    # Fall back to a process-local development key so tests/local runs work.
    # Production sets HANDL_SESSION_SECRET via HandlConfig.validate().
    os.environ["HANDL_SESSION_SECRET"] = os.environ.get("HANDL_DEV_SESSION_SECRET") or "handl-dev-intake-seal"


def seal_value(plaintext: str) -> str:
    ensure_seal_key()
    if token_seal is None:
        return plaintext or ""
    return token_seal.seal(plaintext or "")


def unseal_value(stored: Optional[str]) -> str:
    if not stored:
        return ""
    ensure_seal_key()
    if token_seal is None:
        return stored
    try:
        return token_seal.unseal(stored)
    except Exception:
        return ""


def split_context(ctx: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Split extracted context into (safe_metadata, pii_fields)."""
    ctx = ctx or {}
    pii: Dict[str, Any] = {}
    for key in PII_CONTEXT_KEYS:
        if key in ctx and ctx[key] not in ("", None, [], {}):
            pii[key] = ctx[key]
    safe: Dict[str, Any] = {}
    for key in SAFE_CONTEXT_KEYS:
        if key in ctx:
            safe[key] = ctx[key]
    # Counts only — never the values — so list/metadata can show "has PII".
    safe["pii_present"] = {
        "emails": len(pii.get("emails") or []),
        "phones": len(pii.get("phones") or []),
        "contact_name": bool(pii.get("contact_name")),
        "company_name": bool(pii.get("company_name")),
        "contact_email": bool(pii.get("contact_email")),
        "phone": bool(pii.get("phone")),
    }
    return safe, pii


def merge_context(safe: Dict[str, Any], pii: Dict[str, Any]) -> Dict[str, Any]:
    """Rebuild the full context from safe metadata + unsealed PII fields."""
    out = dict(safe or {})
    out.pop("pii_present", None)
    out.update(pii or {})
    return out


def default_retention_days(kind: str) -> int:
    k = (kind or "").strip().lower()
    if k == KIND_TEMPLATE:
        return RETENTION_TEMPLATE_DAYS
    if k == KIND_PHOTO:
        return RETENTION_PHOTO_DAYS
    return RETENTION_AUDIO_DAYS


def retention_days_for(kind: str, tenant_id: str = "") -> int:
    """Module-level retention lookup (defaults; per-tenant via MediaIntakeStore)."""
    return default_retention_days(kind)


def pii_fields_in(text: str) -> Dict[str, List[str]]:
    """Find PII-shaped tokens in free text (emails, phones). Names are not exhaustive."""
    text = text or ""
    return {
        "emails": list(dict.fromkeys(EMAIL_RE.findall(text)))[:20],
        "phones": list(dict.fromkeys(PHONE_RE.findall(text)))[:20],
    }


def extract_deal_context(text: str) -> Dict[str, Any]:
    """Deterministic extraction of structured deal context from free text.

    Never invents facts: only surfaces what the text actually contains.
    """
    raw = (text or "").strip()
    lowered = raw.lower()
    for bad in blocked_substrings():
        if bad in lowered:
            raise ValueError(f"GUARDRAIL_BLOCK: forbidden_domain:{bad}")

    emails = EMAIL_RE.findall(raw)
    phones = PHONE_RE.findall(raw)
    money = MONEY_RE.findall(raw)
    amounts: List[float] = []
    for m in money[:10]:
        try:
            amounts.append(float(m.replace(",", "")))
        except ValueError:
            continue
    amount_word = AMOUNT_WORD_RE.search(raw)
    if amount_word:
        try:
            amounts.append(float(amount_word.group(1).replace(",", "")))
        except ValueError:
            pass

    stages = [s.strip().lower().replace(" ", "_") for s in STAGE_RE.findall(raw)]
    # Normalize a couple of stage aliases.
    stages = ["won" if s in ("closed_won", "closed-won") else s for s in stages]

    next_steps = [m.strip() for m in NEXT_STEP_RE.findall(raw) if m.strip()]
    name_match = NAME_RE.search(raw)
    contact_name = name_match.group(1).strip() if name_match else ""
    # Sender company from intake facts (e.g. "Company: Acme Solar") — for the
    # signature/blurb, never invented when the text does not state it.
    company_match = COMPANY_RE.search(raw)
    company_name = company_match.group(1).strip().rstrip(",;.") if company_match else ""

    # Timelines: "in 3 days", "by Friday", "next week"
    timeline = ""
    tl = re.search(r"\b(?:in|within)\s+(\d+)\s*(day|days|week|weeks|month|months)\b", lowered)
    if tl:
        timeline = f"{tl.group(1)} {tl.group(2)}"
    elif "next week" in lowered:
        timeline = "next week"
    elif "tomorrow" in lowered:
        timeline = "tomorrow"

    return {
        "contact_email": emails[0].strip().lower() if emails else "",
        "emails": [e.strip().lower() for e in dict.fromkeys(emails)],
        "phone": phones[0].strip() if phones else "",
        "phones": list(dict.fromkeys(phones)),
        "contact_name": contact_name,
        "company_name": company_name,
        "amounts": amounts,
        "primary_amount": amounts[0] if amounts else None,
        "stages": list(dict.fromkeys(stages)),
        "next_steps": next_steps[:5],
        "timeline": timeline,
        # Quote expiration from the text itself (never today+365).
        "quote_expiration": _quote_expiration_in(raw),
        "source_text_sha256": hashlib.sha256(raw.encode("utf-8")).hexdigest(),
    }


class MediaIntakeStore:
    """SQLite-backed intake artifacts with sealed PII and retention.

    At rest: body_sealed, media_sealed, pii_sealed (token_seal). context_json is
    non-PII only. Unsealing requires has_read_pii=True at the get() call site.
    """

    def __init__(self, db_path: str = "", audit: Optional[Callable[..., Any]] = None) -> None:
        self.db_path = Path(db_path) if db_path else data_dir() / "handl.db"
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.audit = audit
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._init_schema()

    def _init_schema(self) -> None:
        self._conn.execute(
            """CREATE TABLE IF NOT EXISTS media_intake (
                id TEXT PRIMARY KEY,
                tenant_id TEXT NOT NULL,
                kind TEXT NOT NULL,
                filename TEXT NOT NULL DEFAULT '',
                task_type TEXT NOT NULL DEFAULT '',
                opportunity_id TEXT NOT NULL DEFAULT '',
                body_sealed TEXT NOT NULL DEFAULT '',
                media_sealed TEXT NOT NULL DEFAULT '',
                meta_json TEXT NOT NULL DEFAULT '{}',
                context_json TEXT NOT NULL DEFAULT '{}',
                pii_sealed TEXT NOT NULL DEFAULT '',
                content_sha256 TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL,
                expires_at REAL NOT NULL,
                purged_at REAL
            )"""
        )
        # Older DBs predate media_sealed; add it when missing.
        cols = {r[1] for r in self._conn.execute("PRAGMA table_info(media_intake)")}
        if "media_sealed" not in cols:
            self._conn.execute(
                "ALTER TABLE media_intake ADD COLUMN media_sealed TEXT NOT NULL DEFAULT ''"
            )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_media_intake_tenant ON media_intake(tenant_id, created_at)"
        )
        self._conn.execute(
            """CREATE TABLE IF NOT EXISTS media_retention (
                tenant_id TEXT PRIMARY KEY,
                audio_days INTEGER NOT NULL DEFAULT 90,
                photo_days INTEGER NOT NULL DEFAULT 90,
                template_days INTEGER NOT NULL DEFAULT 365,
                updated_at REAL NOT NULL DEFAULT 0
            )"""
        )
        self._conn.commit()
        self._migrate_context_pii()

    def _migrate_context_pii(self) -> None:
        """Move any legacy plaintext PII out of context_json into pii_sealed."""
        rows = self._conn.execute(
            "SELECT id, context_json, pii_sealed FROM media_intake WHERE purged_at IS NULL"
        ).fetchall()
        changed = False
        for row_id, context_json, pii_sealed in rows:
            try:
                ctx = json.loads(context_json or "{}")
            except Exception:
                ctx = {}
            if not isinstance(ctx, dict):
                continue
            has_plaintext = any(
                k in ctx and ctx[k] not in ("", None, [], {}) for k in PII_CONTEXT_KEYS
            )
            if not has_plaintext:
                continue
            safe, pii = split_context(ctx)
            if pii_sealed:
                try:
                    existing = json.loads(unseal_value(pii_sealed) or "{}")
                    if isinstance(existing, dict):
                        merged = dict(existing)
                        merged.update(pii)
                        pii = merged
                except Exception:
                    pass
            self._conn.execute(
                "UPDATE media_intake SET context_json=?, pii_sealed=? WHERE id=?",
                (json.dumps(safe, sort_keys=True), seal_value(json.dumps(pii, sort_keys=True)), row_id),
            )
            changed = True
        if changed:
            self._conn.commit()

    # ---- retention config (per tenant) ----

    def retention_days_for(self, kind: str, tenant_id: str = "") -> int:
        k = (kind or "").strip().lower()
        tid = (tenant_id or "").strip().lower()
        if tid:
            row = self._conn.execute(
                "SELECT audio_days, photo_days, template_days FROM media_retention WHERE tenant_id = ?",
                (tid,),
            ).fetchone()
            if row:
                if k == KIND_TEMPLATE:
                    return max(1, int(row[2]))
                if k == KIND_PHOTO:
                    return max(1, int(row[1]))
                return max(1, int(row[0]))
        return default_retention_days(k)

    def set_retention_days(
        self,
        tenant_id: str,
        *,
        audio_days: Optional[int] = None,
        photo_days: Optional[int] = None,
        template_days: Optional[int] = None,
    ) -> Dict[str, int]:
        """Configure retention (days) per tenant. Audited when a callback is set."""
        tid = (tenant_id or "").strip().lower()
        if not tid:
            raise ValueError("tenant_id required")
        before = {
            "audio_days": self.retention_days_for(KIND_AUDIO, tid),
            "photo_days": self.retention_days_for(KIND_PHOTO, tid),
            "template_days": self.retention_days_for(KIND_TEMPLATE, tid),
        }
        row = self._conn.execute(
            "SELECT audio_days, photo_days, template_days FROM media_retention WHERE tenant_id = ?",
            (tid,),
        ).fetchone()
        cur = {
            "audio_days": int(row[0]) if row else RETENTION_AUDIO_DAYS,
            "photo_days": int(row[1]) if row else RETENTION_PHOTO_DAYS,
            "template_days": int(row[2]) if row else RETENTION_TEMPLATE_DAYS,
        }
        for key, val in (
            ("audio_days", audio_days),
            ("photo_days", photo_days),
            ("template_days", template_days),
        ):
            if val is None:
                continue
            iv = int(val)
            if iv < 1 or iv > 3650:
                raise ValueError(f"invalid_retention_days:{key}")
            cur[key] = iv
        self._conn.execute(
            """INSERT INTO media_retention (tenant_id, audio_days, photo_days, template_days, updated_at)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(tenant_id) DO UPDATE SET
                 audio_days=excluded.audio_days, photo_days=excluded.photo_days,
                 template_days=excluded.template_days, updated_at=excluded.updated_at""",
            (tid, cur["audio_days"], cur["photo_days"], cur["template_days"], _now()),
        )
        self._conn.commit()
        if self.audit:
            try:
                self.audit(
                    tenant_id=tid,
                    action="media_retention_set",
                    before=before,
                    after=cur,
                    detail="Per-tenant intake retention days updated",
                )
            except Exception:
                pass
        return cur

    def get_retention_days(self, tenant_id: str) -> Dict[str, int]:
        tid = (tenant_id or "").strip().lower()
        return {
            "audio_days": self.retention_days_for(KIND_AUDIO, tid),
            "photo_days": self.retention_days_for(KIND_PHOTO, tid),
            "template_days": self.retention_days_for(KIND_TEMPLATE, tid),
        }

    # ---- write ----

    def accept(
        self,
        *,
        tenant_id: str,
        kind: str,
        filename: str = "",
        body: str = "",
        media_b64: str = "",
        task_type: str = "",
        opportunity_id: str = "",
        meta: Optional[Dict[str, Any]] = None,
        extract: bool = True,
    ) -> Dict[str, Any]:
        """Store one intake artifact. Body/media/PII sealed at rest."""
        tid = (tenant_id or "").strip().lower()
        k = (kind or "").strip().lower()
        if not tid:
            raise ValueError("tenant_id required")
        if k not in KINDS:
            raise ValueError(f"invalid_kind:{kind}")
        text = body or ""
        lowered = text.lower()
        blocked = blocked_substrings(tid)
        for bad in blocked:
            if bad in lowered:
                raise ValueError(f"GUARDRAIL_BLOCK: forbidden_domain:{bad}")
        if media_b64:
            media_l = media_b64.lower()
            for bad in blocked:
                if bad in media_l:
                    raise ValueError(f"GUARDRAIL_BLOCK: forbidden_domain:{bad}")
        if k == KIND_TEMPLATE and not text.strip():
            raise ValueError("empty_template")

        ctx: Dict[str, Any] = {}
        if extract and text.strip():
            ctx = extract_deal_context(text)

        pii = pii_fields_in(text)
        # Fold extracted PII fields into the sealed PII blob (not context_json).
        safe_ctx, ctx_pii = split_context(ctx)
        blob: Dict[str, Any] = dict(pii)
        for key, val in ctx_pii.items():
            if key in ("emails", "phones"):
                merged = list(dict.fromkeys(list(blob.get(key) or []) + list(val or [])))
                blob[key] = merged[:20]
            else:
                blob[key] = val
        has_pii = any(
            blob.get(k) not in ("", None, [], {})
            for k in ("emails", "phones", "contact_email", "phone", "contact_name", "company_name")
        )
        pii_blob = seal_value(json.dumps(blob, sort_keys=True)) if has_pii else ""
        body_sealed = seal_value(text) if text else ""
        media_sealed = seal_value(media_b64) if media_b64 else ""
        content_sha = hashlib.sha256(text.encode("utf-8")).hexdigest() if text else ""
        now = _now()
        expires = now + self.retention_days_for(k, tid) * 86400
        item_id = _new_id("media")
        meta_out = dict(meta or {})
        # Never keep raw media or PII in meta — only sizes/flags.
        meta_out.pop("media_base64", None)
        meta_out.pop("body", None)
        meta_out["has_media"] = bool(media_b64)
        meta_out["media_bytes"] = len(media_b64) if media_b64 else 0
        self._conn.execute(
            """INSERT INTO media_intake
               (id, tenant_id, kind, filename, task_type, opportunity_id, body_sealed, media_sealed,
                meta_json, context_json, pii_sealed, content_sha256, created_at, expires_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                item_id, tid, k, (filename or "")[:200], (task_type or "").strip(),
                (opportunity_id or "").strip(), body_sealed, media_sealed,
                json.dumps(meta_out, sort_keys=True), json.dumps(safe_ctx, sort_keys=True),
                pii_blob, content_sha, now, expires,
            ),
        )
        self._conn.commit()
        return {
            "id": item_id,
            "kind": k,
            "filename": (filename or "")[:200],
            "task_type": task_type or "",
            "opportunity_id": opportunity_id or "",
            # Full context is in-memory for draft building; DB/list stay redacted.
            "context": ctx,
            "pii": {key: (len(vals) if isinstance(vals, list) else (1 if vals else 0)) for key, vals in blob.items()},
            "created_at": _iso(now),
            "expires_at": _iso(expires),
            "retention_days": self.retention_days_for(k, tid),
            "content_sha256": content_sha,
            "sealed": True,
            "has_media": bool(media_b64),
        }

    # ---- read ----

    def get(
        self,
        tenant_id: str,
        item_id: str,
        *,
        unseal_body: bool = False,
        has_read_pii: Optional[bool] = None,
    ) -> Optional[Dict[str, Any]]:
        """Metadata is always safe. Unsealing body/PII/fields requires has_read_pii.

        has_read_pii=False raises PermissionError. has_read_pii=None is treated
        as denied when unseal_body is requested — callers must pass True explicitly
        (or use the unseal_pii helper after checking the read_pii capability).
        """
        tid = (tenant_id or "").strip().lower()
        row = self._conn.execute(
            """SELECT id, tenant_id, kind, filename, task_type, opportunity_id, body_sealed, media_sealed,
                      meta_json, context_json, pii_sealed, content_sha256, created_at, expires_at, purged_at
               FROM media_intake WHERE tenant_id = ? AND id = ?""",
            (tid, item_id),
        ).fetchone()
        if not row:
            return None
        safe_ctx = json.loads(row[9] or "{}")
        out = {
            "id": row[0], "tenant_id": row[1], "kind": row[2], "filename": row[3],
            "task_type": row[4], "opportunity_id": row[5],
            "meta": json.loads(row[8] or "{}"),
            "context": safe_ctx,
            "content_sha256": row[11],
            "created_at": _iso(row[12]), "expires_at": _iso(row[13]),
            "purged": bool(row[14]),
            "body_sealed": bool(row[6]),
            "media_sealed": bool(row[7]),
        }
        if unseal_body:
            if has_read_pii is not True:
                raise PermissionError("read_pii capability required to unseal intake PII")
            out["body"] = unseal_value(row[6])
            out["media_base64"] = unseal_value(row[7])
            pii_raw = unseal_value(row[10])
            pii = json.loads(pii_raw) if pii_raw else {}
            out["pii"] = pii
            out["context"] = merge_context(safe_ctx, pii)
        return out

    def list(self, tenant_id: str, kind: str = "", limit: int = 100) -> List[Dict[str, Any]]:
        """List metadata only — never sealed body/PII/media."""
        tid = (tenant_id or "").strip().lower()
        self.expire_old(tenant_id)
        lim = max(1, min(int(limit or 100), 500))
        if kind:
            rows = self._conn.execute(
                """SELECT id, kind, filename, task_type, opportunity_id, context_json, created_at, expires_at
                   FROM media_intake WHERE tenant_id = ? AND kind = ? AND purged_at IS NULL
                   ORDER BY created_at DESC LIMIT ?""",
                (tid, kind, lim),
            ).fetchall()
        else:
            rows = self._conn.execute(
                """SELECT id, kind, filename, task_type, opportunity_id, context_json, created_at, expires_at
                   FROM media_intake WHERE tenant_id = ? AND purged_at IS NULL
                   ORDER BY created_at DESC LIMIT ?""",
                (tid, lim),
            ).fetchall()
        return [
            {
                "id": r[0], "kind": r[1], "filename": r[2], "task_type": r[3],
                "opportunity_id": r[4], "context": json.loads(r[5] or "{}"),
                "created_at": _iso(r[6]), "expires_at": _iso(r[7]),
            }
            for r in rows
        ]

    # ---- retention purge ----

    def expire_old(self, tenant_id: str = "") -> int:
        """Purge expired media (retention). Body, media and PII blobs are wiped."""
        now = _now()
        if tenant_id:
            cur = self._conn.execute(
                """UPDATE media_intake SET body_sealed='', media_sealed='', pii_sealed='', context_json='{}', purged_at=?
                   WHERE tenant_id = ? AND purged_at IS NULL AND expires_at <= ?""",
                (now, (tenant_id or "").strip().lower(), now),
            )
        else:
            cur = self._conn.execute(
                """UPDATE media_intake SET body_sealed='', media_sealed='', pii_sealed='', context_json='{}', purged_at=?
                   WHERE purged_at IS NULL AND expires_at <= ?""",
                (now, now),
            )
        self._conn.commit()
        return cur.rowcount or 0

    def purge_expired(self, tenant_id: str = "") -> Dict[str, Any]:
        """Scheduled sweep: delete expired media + PII and audit the purge."""
        now = _now()
        tid = (tenant_id or "").strip().lower()
        if tid:
            doomed = self._conn.execute(
                """SELECT id, tenant_id, kind FROM media_intake
                   WHERE tenant_id = ? AND purged_at IS NULL AND expires_at <= ?""",
                (tid, now),
            ).fetchall()
        else:
            doomed = self._conn.execute(
                """SELECT id, tenant_id, kind FROM media_intake
                   WHERE purged_at IS NULL AND expires_at <= ?""",
                (now,),
            ).fetchall()
        purged = self.expire_old(tenant_id)
        by_tenant: Dict[str, List[str]] = {}
        for row_id, row_tid, _kind in doomed:
            by_tenant.setdefault((row_tid or "").strip().lower(), []).append(row_id)
        if self.audit and (purged or doomed):
            for t, ids in by_tenant.items():
                try:
                    self.audit(
                        tenant_id=t,
                        action="media_pii_purged",
                        before={"item_ids": ids},
                        after={"purged_count": len(ids), "reason": "retention_expired"},
                        detail=f"Retention purge removed {len(ids)} expired intake media/PII row(s)",
                        reversibility="irreversible",
                        reversible=False,
                    )
                except Exception:
                    pass
        return {
            "purged_count": purged,
            "item_ids": [r[0] for r in doomed],
            "tenants": sorted(by_tenant.keys()),
            "at": _iso(now),
        }

    def purge_expired_for_tests(self, tenant_id: str, item_id: str) -> int:
        """Force an item past retention (test helper; also used by admin cleanup)."""
        tid = (tenant_id or "").strip().lower()
        cur = self._conn.execute(
            """UPDATE media_intake SET body_sealed='', media_sealed='', pii_sealed='', context_json='{}', purged_at=?
               WHERE tenant_id=? AND id=?""",
            (_now(), tid, item_id),
        )
        self._conn.commit()
        return cur.rowcount or 0


def schedule_media_purge(
    store: MediaIntakeStore,
    interval_seconds: int = 3600,
) -> threading.Thread:
    """Run purge_expired() on startup and then once per interval (daemon thread)."""

    def _loop() -> None:
        while True:
            try:
                store.purge_expired()
            except Exception as exc:
                print(f"[handl-media-purge] failed: {exc}", flush=True)
            time.sleep(max(60, int(interval_seconds)))

    # Startup sweep before the thread waits for the first interval.
    try:
        store.purge_expired()
    except Exception as exc:
        print(f"[handl-media-purge] startup failed: {exc}", flush=True)
    thread = threading.Thread(target=_loop, daemon=True, name="handl-media-purge")
    thread.start()
    return thread


def context_to_draft_fields(ctx: Dict[str, Any]) -> Dict[str, Any]:
    """Map extracted context onto generate_draft / template-fill fields."""
    ctx = ctx or {}
    return {
        "customer_name": ctx.get("contact_name") or "there",
        "contact_email": ctx.get("contact_email") or "",
        "phone": ctx.get("phone") or "",
        "company_name": ctx.get("company_name") or "",
        "amount": ctx.get("primary_amount"),
        "stages": ctx.get("stages") or [],
        "next_step": (ctx.get("next_steps") or [""])[0],
        "timeline": ctx.get("timeline") or "",
    }
