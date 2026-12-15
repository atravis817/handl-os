"""CAN-SPAM footers and unsubscribe for commercial (sequence/nurture) email.

One-to-one proposal follow-ups and nudges answer a specific customer
interaction and are transactional — they do not carry the commercial footer.
Sequence / nurture / re-engagement outreach is commercial and must include
sender identity, a physical postal address field, and a working unsubscribe.

The unsubscribe path is real: a signed token links to GET/POST /unsubscribe,
which records an email opt-out. Commercial sends check that store and refuse.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import time
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import quote

import db as dbmod

# Kinds that never get the commercial footer (transactional / one-to-one).
TRANSACTIONAL_KINDS = frozenset(
    {
        "proposal_followup",
        "proposal_nudge",
        "digest",
        "verify_code",
        "transactional",
        "one_to_one",
        "admin",
        "system",
    }
)

FOOTER_MARKER = "—"
UNSUB_PATH = "/unsubscribe"


def _env(name: str) -> str:
    return (os.environ.get(name) or "").strip()


def is_commercial(kind: str) -> bool:
    """True for sequence/nurture outreach that needs the CAN-SPAM footer."""
    return (kind or "").strip().lower() not in TRANSACTIONAL_KINDS


def sender_identity(profile: Optional[Dict[str, Any]] = None) -> str:
    """Who the commercial email is from. Explicit env wins; never invented."""
    return (
        _env("HANDL_SENDER_IDENTITY")
        or (profile or {}).get("company_name")
        or (profile or {}).get("sender_identity")
        or "Handl OS"
    ).strip()


def physical_address(profile: Optional[Dict[str, Any]] = None) -> str:
    """Physical postal address field for the commercial footer.

    Empty string when unset — the footer still shows the labeled field so a
    missing address is visible in the draft rather than silently dropped.
    """
    return (
        _env("HANDL_COMPANY_POSTAL_ADDRESS")
        or (profile or {}).get("physical_address")
        or (profile or {}).get("postal_address")
        or ""
    ).strip()


def unsubscribe_base() -> str:
    return _env("HANDL_PUBLIC_BASE_URL").rstrip("/")


def unsubscribe_token(tenant_id: str, email: str, secret: str = "") -> str:
    """HMAC token binding tenant + email. Not a session; only unlocks opt-out."""
    key = (
        secret
        or _env("HANDL_UNSUBSCRIBE_SECRET")
        or _env("HANDL_SESSION_SECRET")
        or "handl-unsubscribe"
    )
    msg = f"{(tenant_id or '').strip().lower()}|{(email or '').strip().lower()}"
    return hmac.new(key.encode("utf-8"), msg.encode("utf-8"), hashlib.sha256).hexdigest()[:32]


def verify_unsubscribe_token(tenant_id: str, email: str, token: str, secret: str = "") -> bool:
    expected = unsubscribe_token(tenant_id, email, secret=secret)
    return bool(token) and hmac.compare_digest(expected, (token or "").strip())


def unsubscribe_url(tenant_id: str, email: str) -> str:
    """Working unsubscribe link (relative unless HANDL_PUBLIC_BASE_URL is set)."""
    tok = unsubscribe_token(tenant_id, email)
    q = f"e={quote(email or '')}&t={quote(tenant_id or '')}&s={tok}"
    base = unsubscribe_base()
    return f"{base}{UNSUB_PATH}?{q}" if base else f"{UNSUB_PATH}?{q}"


def commercial_footer(
    *,
    sender: str = "",
    address: str = "",
    unsubscribe: str = "",
) -> str:
    """Plain-text commercial footer: identity + physical address field + unsubscribe."""
    who = (sender or "").strip() or "Handl OS"
    addr = (address or "").strip() or "[Add your physical postal address]"
    unsub = (unsubscribe or "").strip()
    if unsub:
        unsub_line = f"Unsubscribe: {unsub}"
    else:
        unsub_line = "Unsubscribe: reply STOP to unsubscribe."
    return "\n".join([FOOTER_MARKER, who, addr, unsub_line])


def strip_commercial_footer(body: str) -> str:
    """Remove a trailing commercial footer so pin render checks see the body only."""
    text = (body or "")
    marker = text.rfind("\n" + FOOTER_MARKER)
    if marker < 0:
        return text
    tail = text[marker:]
    if "Unsubscribe" in tail or "Reply STOP" in tail:
        return text[:marker].rstrip() + ("\n" if text[:marker].endswith("\n") else "")
    return text


def apply_commercial_footer(
    body: str,
    *,
    kind: str = "outreach",
    tenant_id: str = "",
    email: str = "",
    profile: Optional[Dict[str, Any]] = None,
) -> str:
    """Append the commercial footer once. Transactional kinds are returned as-is."""
    text = (body or "").strip()
    if not is_commercial(kind):
        return body if body is not None else ""
    if FOOTER_MARKER in text and "Unsubscribe" in text:
        return body if body is not None else ""
    footer = commercial_footer(
        sender=sender_identity(profile),
        address=physical_address(profile),
        unsubscribe=unsubscribe_url(tenant_id, email) if (tenant_id or email) else "",
    )
    if not text:
        return footer
    return text + "\n\n" + footer + "\n"


def list_unsubscribe_header(tenant_id: str, email: str) -> str:
    """RFC 2369 List-Unsubscribe value for commercial sends."""
    url = unsubscribe_url(tenant_id, email)
    if url.startswith("http"):
        return f"<{url}>"
    base = unsubscribe_base()
    full = f"{base}{url}" if base else url
    return f"<{full}>"


class EmailOptoutStore:
    """Persisted email opt-outs. Commercial sends must check this first."""

    def __init__(self, db_path: str = "") -> None:
        self.db_path = Path(db_path) if db_path else dbmod.db_file("")
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._ensure()

    def _ensure(self) -> None:
        with dbmod.write(str(self.db_path)) as conn:
            conn.execute(
                """CREATE TABLE IF NOT EXISTS email_optouts (
                    tenant_id TEXT NOT NULL,
                    email TEXT NOT NULL,
                    opted_out INTEGER NOT NULL DEFAULT 1,
                    reason TEXT DEFAULT '',
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (tenant_id, email)
                )"""
            )

    def opt_out(self, tenant_id: str, email: str, reason: str = "unsubscribe") -> None:
        tid = (tenant_id or "").strip().lower()
        em = (email or "").strip().lower()
        if not tid or not em:
            return
        with dbmod.write(str(self.db_path)) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO email_optouts "
                "(tenant_id, email, opted_out, reason, updated_at) VALUES (?, ?, 1, ?, ?)",
                (tid, em, (reason or "unsubscribe")[:80], time.time()),
            )

    def opt_in(self, tenant_id: str, email: str) -> None:
        tid = (tenant_id or "").strip().lower()
        em = (email or "").strip().lower()
        if not tid or not em:
            return
        with dbmod.write(str(self.db_path)) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO email_optouts "
                "(tenant_id, email, opted_out, reason, updated_at) VALUES (?, ?, 0, 'resubscribe', ?)",
                (tid, em, time.time()),
            )

    def is_opted_out(self, tenant_id: str, email: str) -> bool:
        tid = (tenant_id or "").strip().lower()
        em = (email or "").strip().lower()
        if not tid or not em:
            return False
        with dbmod.read(str(self.db_path)) as conn:
            row = conn.execute(
                "SELECT opted_out FROM email_optouts WHERE tenant_id = ? AND email = ?",
                (tid, em),
            ).fetchone()
        return bool(row and int(row[0]) == 1)
