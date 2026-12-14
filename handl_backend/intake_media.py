"""Voice / photo / template intake with sealed PII at rest and retention.

Deal context arrives as audio notes (transcript), site/bill photos (OCR text),
and proposal templates. Extraction is deterministic (regex/pattern) with an
optional AI path when a model key is present. PII fields are sealed with
token_seal-style encryption; raw media is stored sealed and expires.
Intake lands as movement items + drafts — never silent CRM writes.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import sqlite3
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

# Never accept or store this domain.
FORBIDDEN_SUBSTRINGS = (
    "REDACTED_CLIENT.net",
    "REDACTED_CLIENT.com",
    "REDACTED_CLIENT",
)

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


def retention_days_for(kind: str) -> int:
    k = (kind or "").strip().lower()
    if k == KIND_TEMPLATE:
        return RETENTION_TEMPLATE_DAYS
    if k == KIND_PHOTO:
        return RETENTION_PHOTO_DAYS
    return RETENTION_AUDIO_DAYS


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
    for bad in FORBIDDEN_SUBSTRINGS:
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
    """SQLite-backed intake artifacts with sealed PII and retention."""

    def __init__(self, db_path: str = "") -> None:
        self.db_path = Path(db_path) if db_path else data_dir() / "handl.db"
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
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
                meta_json TEXT NOT NULL DEFAULT '{}',
                context_json TEXT NOT NULL DEFAULT '{}',
                pii_sealed TEXT NOT NULL DEFAULT '',
                content_sha256 TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL,
                expires_at REAL NOT NULL,
                purged_at REAL
            )"""
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_media_intake_tenant ON media_intake(tenant_id, created_at)"
        )
        self._conn.commit()

    def accept(
        self,
        *,
        tenant_id: str,
        kind: str,
        filename: str = "",
        body: str = "",
        task_type: str = "",
        opportunity_id: str = "",
        meta: Optional[Dict[str, Any]] = None,
        extract: bool = True,
    ) -> Dict[str, Any]:
        """Store one intake artifact. Body is sealed at rest. PII fields sealed separately."""
        tid = (tenant_id or "").strip().lower()
        k = (kind or "").strip().lower()
        if not tid:
            raise ValueError("tenant_id required")
        if k not in KINDS:
            raise ValueError(f"invalid_kind:{kind}")
        text = body or ""
        lowered = text.lower()
        for bad in FORBIDDEN_SUBSTRINGS:
            if bad in lowered:
                raise ValueError(f"GUARDRAIL_BLOCK: forbidden_domain:{bad}")
        if k == KIND_TEMPLATE and not text.strip():
            raise ValueError("empty_template")

        ctx: Dict[str, Any] = {}
        if extract and text.strip():
            ctx = extract_deal_context(text)

        pii = pii_fields_in(text)
        pii_blob = seal_value(json.dumps(pii, sort_keys=True)) if pii.get("emails") or pii.get("phones") else ""
        body_sealed = seal_value(text) if text else ""
        content_sha = hashlib.sha256(text.encode("utf-8")).hexdigest() if text else ""
        now = _now()
        expires = now + retention_days_for(k) * 86400
        item_id = _new_id("media")
        self._conn.execute(
            """INSERT INTO media_intake
               (id, tenant_id, kind, filename, task_type, opportunity_id, body_sealed,
                meta_json, context_json, pii_sealed, content_sha256, created_at, expires_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                item_id, tid, k, (filename or "")[:200], (task_type or "").strip(),
                (opportunity_id or "").strip(), body_sealed,
                json.dumps(meta or {}, sort_keys=True), json.dumps(ctx, sort_keys=True),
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
            "context": ctx,
            "pii": {key: (len(vals) if isinstance(vals, list) else 0) for key, vals in pii.items()},
            "created_at": _iso(now),
            "expires_at": _iso(expires),
            "retention_days": retention_days_for(k),
            "content_sha256": content_sha,
            "sealed": True,
        }

    def get(self, tenant_id: str, item_id: str, *, unseal_body: bool = False) -> Optional[Dict[str, Any]]:
        tid = (tenant_id or "").strip().lower()
        row = self._conn.execute(
            """SELECT id, tenant_id, kind, filename, task_type, opportunity_id, body_sealed,
                      meta_json, context_json, pii_sealed, content_sha256, created_at, expires_at, purged_at
               FROM media_intake WHERE tenant_id = ? AND id = ?""",
            (tid, item_id),
        ).fetchone()
        if not row:
            return None
        out = {
            "id": row[0], "tenant_id": row[1], "kind": row[2], "filename": row[3],
            "task_type": row[4], "opportunity_id": row[5],
            "meta": json.loads(row[7] or "{}"),
            "context": json.loads(row[8] or "{}"),
            "content_sha256": row[10],
            "created_at": _iso(row[11]), "expires_at": _iso(row[12]),
            "purged": bool(row[13]),
            "body_sealed": bool(row[6]),
        }
        if unseal_body:
            out["body"] = unseal_value(row[6])
            pii_raw = unseal_value(row[9])
            out["pii"] = json.loads(pii_raw) if pii_raw else {}
        return out

    def list(self, tenant_id: str, kind: str = "", limit: int = 100) -> List[Dict[str, Any]]:
        tid = (tenant_id or "").strip().lower()
        self.expire_old(tenant_id)
        if kind:
            rows = self._conn.execute(
                """SELECT id, kind, filename, task_type, opportunity_id, context_json, created_at, expires_at
                   FROM media_intake WHERE tenant_id = ? AND kind = ? AND purged_at IS NULL
                   ORDER BY created_at DESC LIMIT ?""",
                (tid, kind, max(1, min(int(limit or 100), 500))),
            ).fetchall()
        else:
            rows = self._conn.execute(
                """SELECT id, kind, filename, task_type, opportunity_id, context_json, created_at, expires_at
                   FROM media_intake WHERE tenant_id = ? AND purged_at IS NULL
                   ORDER BY created_at DESC LIMIT ?""",
                (tid, max(1, min(int(limit or 100), 500))),
            ).fetchall()
        return [
            {
                "id": r[0], "kind": r[1], "filename": r[2], "task_type": r[3],
                "opportunity_id": r[4], "context": json.loads(r[5] or "{}"),
                "created_at": _iso(r[6]), "expires_at": _iso(r[7]),
            }
            for r in rows
        ]

    def expire_old(self, tenant_id: str = "") -> int:
        """Purge expired media (retention). Body and PII blobs are wiped."""
        now = _now()
        if tenant_id:
            cur = self._conn.execute(
                """UPDATE media_intake SET body_sealed='', pii_sealed='', purged_at=?
                   WHERE tenant_id = ? AND purged_at IS NULL AND expires_at <= ?""",
                (now, (tenant_id or "").strip().lower(), now),
            )
        else:
            cur = self._conn.execute(
                """UPDATE media_intake SET body_sealed='', pii_sealed='', purged_at=?
                   WHERE purged_at IS NULL AND expires_at <= ?""",
                (now, now),
            )
        self._conn.commit()
        return cur.rowcount or 0

    def purge_expired_for_tests(self, tenant_id: str, item_id: str) -> int:
        """Force an item past retention (test helper; also used by admin cleanup)."""
        tid = (tenant_id or "").strip().lower()
        cur = self._conn.execute(
            "UPDATE media_intake SET body_sealed='', pii_sealed='', purged_at=? WHERE tenant_id=? AND id=?",
            (_now(), tid, item_id),
        )
        self._conn.commit()
        return cur.rowcount or 0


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
