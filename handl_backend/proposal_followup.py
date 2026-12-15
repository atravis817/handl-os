"""Proposal follow-up out-of-box flow for service-industry sales.

Draft-only by default. The email quotes only facts from the quote/deal record —
never invented prices, system sizes, savings, or incentives. A missing core fact
is a needs-you gap, not a guess. The proposal PDF rides along as a file
attachment (never a share link). Explicit approval covers that specific email
(recipients + body + attachment); any edit invalidates the approval and requires
re-approval. After send (or a manual send), the next recommended draft (a 3-day
nudge) is chained as a draft — never auto-sent.

CRM stays read-only: this module writes only its own drafts and the audit trail.
Company blurb + warranties are configurable per tenant (never hardcoded to any
one installer). SEND_AUTHORITY_ENABLED stays False; the only send here is the
explicit human one-push of one approved email.
"""

from __future__ import annotations

import db as dbmod

import base64
import hashlib
import json
import re
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from delivery_providers import (
    MOCK_EMAIL,
    PROVIDER_NOT_CONFIGURED,
    EmailProvider,
    MockEmailProvider,
    attachment_bytes,
    attachment_is_real,
    resolve_email_provider,
    test_mode_fields,
)

from autopilot import assert_guardrails, guardrail_violations
from auth_store import data_dir

# Core quote facts: when any is missing the draft is a needs-you gap.
CORE_FACTS = ("monthly_payment", "system_size")

QUOTE_FACT_KEYS = (
    "monthly_payment",
    "system_size",
    "annual_kwh",
    "financing_product",
    "rate",
    "escalator",
    "expiration",
    "quote_number",
    "panels",
    "inverter",
    "batteries",
    "incentives",
    "savings",
)

# Configurable per tenant. Nothing here names a specific installer.
DEFAULT_COMPANY_PROFILE: Dict[str, Any] = {
    "company_name": "",
    "years_in_business": "",
    "installs": "",
    "services_handled": "design, permits, utility paperwork, and permission to operate",
    "warranties": [
        "workmanship warranty",
        "equipment warranty",
        "roof penetration warranty",
        "production guarantee",
    ],
    "blurb_extra": "",
    # Physical postal address for commercial (sequence/nurture) footers.
    "physical_address": "",
    # User signature block (playbook: name / company / phone).
    "signature_name": "",
    "signature_phone": "",
}

DEFAULT_NEXT_STEP = (
    "Do you have 10 minutes this week for a quick call to go over it together? "
    "Let me know if you have any questions."
)

DISCLAIMER_EN = " Estimates are preliminary and subject to site survey, utility, and AHJ approval."
SPANISH_CLOSE = "Avíseme si tiene alguna pregunta."

STATUS_GAP = "NEEDS_YOU"
STATUS_PENDING = "PENDING_APPROVAL"
STATUS_APPROVED = "APPROVED"
STATUS_SENT = "SENT"
STATUS_DRAFT = "DRAFT"

TASK_FOLLOWUP = "proposal_followup"
TASK_NUDGE = "proposal_nudge"

MONEY_RE = re.compile(r"\$\s?(\d[\d,]*\.?\d*)")
URL_RE = re.compile(r"^https?://", re.I)


class ProposalFollowupError(ValueError):
    """Flow-level refusal with a stable code (gap, guardrail, reapproval…)."""

    def __init__(self, code: str, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.extra = extra

    def to_dict(self) -> Dict[str, Any]:
        out = {"error": self.code, "message": self.message}
        out.update(self.extra)
        return out


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


# Date shapes accepted in template/deal text: 2026-12-31, 12/31/2026, Dec 31 2026.
_ISO_DATE_RE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
_US_DATE_RE = re.compile(r"\b(\d{1,2})/(\d{1,2})/(\d{4})\b")
_MONTH_NAME_RE = re.compile(
    r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+(\d{1,2}),?\s+(\d{4})\b",
    re.I,
)
_MONTH_NUMS = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
               "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12}
_EXPIRATION_KEY_RE = re.compile(
    r"(?:quote\s+)?(?:expir\w*|expires?\s+on|valid\s+(?:until|thru|through)|good\s+through|expiration\s+date)\s*[:\-–]?\s*",
    re.I,
)


def _fmt_iso_date(year: int, month: int, day: int) -> str:
    try:
        return f"{year:04d}-{month:02d}-{day:02d}"
    except Exception:
        return ""


def parse_quote_expiration(text: str) -> str:
    """Pull the quote expiration date out of free text.

    Uses the date that appears in the text. Never invents a default like
    today+365 — when no date is found the result is empty (a needs-you gap).
    """
    raw = (text or "")
    # Prefer a date sitting next to an expiration keyword.
    for match in _EXPIRATION_KEY_RE.finditer(raw):
        tail = raw[match.end():match.end() + 40]
        for date_re, conv in (
            (_ISO_DATE_RE, lambda m: _fmt_iso_date(int(m.group(1)), int(m.group(2)), int(m.group(3)))),
            (_US_DATE_RE, lambda m: _fmt_iso_date(int(m.group(3)), int(m.group(1)), int(m.group(2)))),
            (_MONTH_NAME_RE, lambda m: _fmt_iso_date(
                int(m.group(3)), _MONTH_NUMS.get(m.group(1).lower()[:3], 0), int(m.group(2)))),
        ):
            dm = date_re.search(tail)
            if dm:
                return conv(dm)
    return ""


def extract_quote_facts(text: str) -> Dict[str, str]:
    """Deterministic quote-fact extraction from template/deal free text.

    Only surfaces what the text actually contains — never invents figures and
    never defaults the expiration to today+365.
    """
    raw = (text or "").strip()
    if not raw:
        return {}
    facts: Dict[str, str] = {}

    m = re.search(
        r"monthly\s+payment\s*[:\-–]?\s*\$?\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)",
        raw, re.I,
    )
    if m:
        facts["monthly_payment"] = m.group(1).replace(",", "")
    else:
        m = re.search(r"\$\s?([0-9][0-9,]*(?:\.[0-9]{2})?)\s*(?:/|per\s*)?mo", raw, re.I)
        if m:
            facts["monthly_payment"] = m.group(1).replace(",", "")

    m = re.search(r"([0-9]+(?:\.[0-9]+)?)\s*kW\b", raw, re.I)
    if m:
        facts["system_size"] = f"{m.group(1)} kW"

    m = re.search(r"([0-9][0-9,]*)\s*(?:kWh|kwh|annual)", raw)
    if m:
        facts["annual_kwh"] = m.group(1).replace(",", "")

    m = re.search(
        r"(?:financing|financing\s+product|product)\s*[:\-–]\s*([^\n.;]{2,60})",
        raw, re.I,
    )
    if m:
        facts["financing_product"] = m.group(1).strip()

    m = re.search(r"escalator\s*[:\-–]?\s*([0-9]+(?:\.[0-9]+)?)\s*%?", raw, re.I)
    if m:
        facts["escalator"] = m.group(1)

    m = re.search(r"rate\s*[:\-–]?\s*([0-9]+(?:\.[0-9]+)?)\s*%?", raw, re.I)
    if m:
        facts["rate"] = m.group(1)

    m = re.search(r"quote\s*(?:number|#|no\.?)\s*[:\-–]?\s*([A-Za-z0-9-]{2,20})", raw, re.I)
    if m:
        facts["quote_number"] = m.group(1).strip()

    exp = parse_quote_expiration(raw)
    if exp:
        facts["expiration"] = exp

    return facts


# Proposal PDF filename in free text: "Proposal: X.pdf", "Attachment: X.pdf",
# "File: X.pdf" / "Filename: X.pdf", or a bare X.pdf token.
_PDF_LABELED_RE = re.compile(
    r"(?:proposal|attachment|file|filename|pdf|document)\s*[:\-–]\s*([^\s;,]+\.(?:pdf))",
    re.I,
)
_PDF_BARE_RE = re.compile(r"([A-Za-z0-9][A-Za-z0-9_\-]*\.(?:pdf))", re.I)


def parse_proposal_filename(text: str) -> str:
    """Pull a proposal PDF filename out of free text. Empty when none is present.

    Never invents a filename and never treats a share URL as a file.
    """
    raw = (text or "")
    m = _PDF_LABELED_RE.search(raw)
    if m:
        name = (m.group(1) or "").strip().strip(",;")
        if name and not URL_RE.match(name):
            return name
    m = _PDF_BARE_RE.search(raw)
    if m:
        name = (m.group(1) or "").strip().strip(",;")
        if name and not URL_RE.match(name):
            return name
    return ""


def normalize_quote(raw: Optional[Dict[str, Any]]) -> Dict[str, str]:
    """Keep only known quote/deal fact keys, as trimmed strings. No invention."""
    out: Dict[str, str] = {}
    for key in QUOTE_FACT_KEYS:
        val = (raw or {}).get(key)
        if val is None:
            continue
        text = str(val).strip()
        if text:
            out[key] = text
    return out


def missing_core_facts(quote: Dict[str, str]) -> List[str]:
    return [k for k in CORE_FACTS if not (quote.get(k) or "").strip()]


def merge_company_profile(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Tenant/company config over the defaults. Unknown keys ignored."""
    prof = dict(DEFAULT_COMPANY_PROFILE)
    for key, val in (raw or {}).items():
        if key not in prof:
            continue
        if key == "warranties":
            items = [str(w).strip() for w in (val or []) if str(w).strip()]
            prof[key] = items
        else:
            prof[key] = "" if val is None else str(val).strip()
    return prof


def normalize_recipients(raw: Optional[List[Any]]) -> List[Dict[str, str]]:
    """[{name, email, relation}] — every recipient needs a plausible email."""
    out: List[Dict[str, str]] = []
    for entry in raw or []:
        if isinstance(entry, str):
            entry = {"email": entry}
        if not isinstance(entry, dict):
            continue
        email = (entry.get("email") or "").strip()
        if not email or "@" not in email:
            raise ProposalFollowupError("invalid_recipient", "Every recipient needs an email address.")
        out.append({
            "name": (entry.get("name") or "").strip(),
            "email": email,
            "relation": (entry.get("relation") or "").strip(),
        })
    if not out:
        raise ProposalFollowupError("invalid_recipient", "At least one recipient email is required.")
    return out


def normalize_attachment(raw: Any) -> Optional[Dict[str, Any]]:
    """The proposal rides as a FILE. Share links are refused.

    A filename without bytes is kept as a filename-only record (content pending)
    so the attachment is present on the draft — never silently dropped. A bare
    filename string is such a record; only URL-shaped strings are refused.
    """
    if not raw:
        return None
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        if URL_RE.match(text) or "/" in text or "\\" in text:
            raise ProposalFollowupError(
                "share_link_not_allowed",
                "Attach the proposal PDF as a file, not a share link.",
            )
        raw = {"filename": text}
    url = (raw.get("url") or raw.get("link") or raw.get("share_link") or "").strip()
    filename = (raw.get("filename") or raw.get("name") or "").strip()
    if url or URL_RE.match(filename):
        raise ProposalFollowupError(
            "share_link_not_allowed",
            "Attach the proposal PDF as a file, not a share link.",
        )
    data_b64 = (raw.get("content_base64") or raw.get("data_b64") or "").strip()
    size = raw.get("size")
    content: bytes = b""
    has_bytes = bool(data_b64) or (raw.get("content") is not None)
    if data_b64:
        try:
            content = base64.b64decode(data_b64)
        except Exception:
            raise ProposalFollowupError("invalid_attachment", "Attachment content is not valid base64.")
        size = len(content)
    elif raw.get("content") is not None:
        content = bytes(raw.get("content") or b"")
        size = len(content)
    if not filename:
        raise ProposalFollowupError("invalid_attachment", "Attachment filename is required.")
    try:
        size = int(size or 0)
    except (TypeError, ValueError):
        size = 0
    if has_bytes and size <= 0:
        raise ProposalFollowupError("invalid_attachment", "Attachment file is empty.")
    att: Dict[str, Any] = {
        "filename": filename,
        "content_type": (raw.get("content_type") or "").strip() or (
            "application/pdf" if filename.lower().endswith(".pdf") else "application/octet-stream"
        ),
        "size": size,
        "sha256": hashlib.sha256(content).hexdigest() if content else (raw.get("sha256") or ""),
    }
    if content:
        att["data_b64"] = base64.b64encode(content).decode("ascii")
    else:
        # Filename-only: the proposal file is named in the input but its bytes
        # were not uploaded here. Keep the record so the modal sees the file.
        att["content_pending"] = True
    return att


def attachment_meta(att: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Attachment without bytes — for screens and provider receipts."""
    if not att:
        return None
    return {k: v for k, v in att.items() if k != "data_b64"}


def approval_fingerprint(
    recipients: List[Dict[str, str]],
    subject: str,
    body: str,
    attachment: Optional[Dict[str, Any]],
) -> str:
    """Approval covers exactly this email: recipients + body + attachment."""
    canon = json.dumps({
        "to": sorted((r.get("email") or "").strip().lower() for r in recipients or []),
        "subject": (subject or "").strip(),
        "body": body or "",
        "attachment": {
            "filename": (attachment or {}).get("filename") or "",
            "size": int((attachment or {}).get("size") or 0),
            "sha256": (attachment or {}).get("sha256") or "",
        },
    }, sort_keys=True)
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()


def _money(value: str) -> str:
    """Normalize a money fact for '$X' rendering. Passes text through untouched."""
    text = (value or "").strip()
    return text[1:].strip() if text.startswith("$") else text


def _warranty_sentence(warranties: List[str]) -> str:
    items = [w for w in (warranties or []) if w]
    if not items:
        return ""
    if len(items) == 1:
        return f"Your project is covered by our {items[0]}."
    joined = ", ".join(items[:-1]) + f", and {items[-1]}"
    return f"Your project is covered by our {joined}."


def _company_sentence(profile: Dict[str, Any]) -> str:
    """Blurb from real company facts only. Missing facts are never invented.

    Leads with the company name when known (from the profile or intake facts);
    without one, the sentence stays a clear generic that claims no unstated facts.
    """
    name = (profile.get("company_name") or "").strip()
    years = (profile.get("years_in_business") or "").strip()
    installs = (profile.get("installs") or "").strip()
    bits: List[str] = []
    if name and years and installs:
        bits.append(f"{name} has been in business for {years} years and has completed {installs} installations.")
    elif name and years:
        bits.append(f"{name} has been in business for {years} years.")
    elif name and installs:
        bits.append(f"{name} has completed {installs} installations.")
    elif years and installs:
        bits.append(f"We bring {years} years in business and {installs} installations to every project.")
    elif years:
        bits.append(f"We bring {years} years in business to every project.")
    elif installs:
        bits.append(f"We have completed {installs} installations.")
    services = (profile.get("services_handled") or "").strip()
    if services:
        if name:
            bits.append(f"{name} handles {services} from start to finish.")
        else:
            bits.append(f"We handle {services} from start to finish.")
    extra = (profile.get("blurb_extra") or "").strip()
    if extra:
        bits.append(extra)
    return " ".join(bits)


def _signature_block(sig: Optional[Dict[str, str]], style_sign_off: str = "") -> str:
    """Playbook signature shape: sign-off / Name / Company / Phone.

    Missing facts get honest bracketed placeholders — the block is never bare
    and never carries an invented real-looking name, company, or phone.
    """
    sign_off = (style_sign_off or "").strip() or "Best regards"
    name = (sig.get("name") or "").strip() or "[Your name]"
    company = (sig.get("company") or "").strip() or "[Your company]"
    phone = (sig.get("phone") or "").strip() or "[Your phone]"
    return "\n".join([sign_off, name, company, phone])


def build_body(
    *,
    customer_name: str,
    quote: Dict[str, str],
    company_profile: Dict[str, Any],
    signature: Optional[Dict[str, str]] = None,
    attachment: Optional[Dict[str, Any]] = None,
    highlights: str = "",
    next_step: str = "",
    spanish_close: bool = False,
    style_sign_off: str = "",
    language: str = "en",
) -> str:
    """Warm, short, facts-only body. Leads with monthly payment; one next step.

    Every figure here comes from `quote` or `company_profile` — missing facts are
    omitted, never invented. (Callers must gap-check CORE_FACTS first.)

    Honesty guard: the body only claims the proposal is attached when an
    attachment record actually exists — otherwise the wording says so.
    """
    name = (customer_name or "there").strip() or "there"
    quote = quote or {}
    profile = company_profile or DEFAULT_COMPANY_PROFILE
    sig = signature or {}

    # Attachment honesty: claim "attached" only when real PDF bytes exist.
    has_attachment = attachment_is_real(attachment) if attachment else False
    if has_attachment and quote.get("system_size"):
        system_clause = f"Your proposal is attached for your {quote['system_size']} system"
    elif has_attachment:
        system_clause = "Your proposal is attached"
    elif quote.get("system_size"):
        system_clause = f"Here are your proposal details for your {quote['system_size']} system"
    else:
        system_clause = "Here are your proposal details"
    payment_clause = ""
    if quote.get("monthly_payment"):
        payment_clause = f"Your monthly payment is ${_money(quote['monthly_payment'])}"
        esc = (quote.get("escalator") or "").strip().lower()
        if esc in ("0", "0%", "0.0", "none", "no", "no escalator", "none.", "0 percent"):
            payment_clause += ", and it does not go up"
        payment_clause += "."
    details: List[str] = []
    if quote.get("financing_product"):
        details.append(f"This is on a {quote['financing_product']}.")
    if quote.get("annual_kwh"):
        details.append(f"Estimated annual production is {quote['annual_kwh']} kWh.")
    line2 = system_clause + "." + (" " + payment_clause if payment_clause else "")
    if details:
        line2 += " " + " ".join(details)
    extra = (highlights or "").strip()
    if extra:
        line2 += " " + extra

    paragraphs = [
        f"Hi {name},",
        "Thank you for taking the time to meet with us — it was great to walk through everything with you.",
        line2.strip(),
    ]
    company_line = _company_sentence(profile)
    if company_line:
        paragraphs.append(company_line)
    warranty_line = _warranty_sentence(list(profile.get("warranties") or []))
    if warranty_line:
        paragraphs.append(warranty_line)
    paragraphs.append((next_step or "").strip() or DEFAULT_NEXT_STEP)
    if spanish_close:
        paragraphs.append(SPANISH_CLOSE)

    paragraphs.append(_signature_block(sig, style_sign_off))

    body = "\n\n".join(paragraphs).strip() + "\n" + DISCLAIMER_EN.strip()
    assert_guardrails(body, TASK_FOLLOWUP)
    return body


def build_nudge_body(
    *,
    customer_name: str,
    signature: Optional[Dict[str, str]] = None,
    style_sign_off: str = "",
) -> str:
    """Short 3-day nudge. Facts-light on purpose — nothing to invent."""
    name = (customer_name or "there").strip() or "there"
    sig = signature or {}
    body = (
        f"Hi {name},\n\n"
        "Just wanted to make sure you saw the proposal — happy to answer any questions "
        "or find a time to go over it together.\n\n"
        + _signature_block(sig, style_sign_off)
        + "\n"
        + DISCLAIMER_EN.strip()
    )
    assert_guardrails(body, TASK_NUDGE)
    return body


def proposal_screen(record: Dict[str, Any]) -> Dict[str, Any]:
    """The one Movement screen: recipients, subject, body, attachment, flags."""
    return {
        "id": record.get("id") or "",
        "customer_name": record.get("customer_name") or "",
        "opportunity_id": record.get("opportunity_id") or "",
        "task_type": record.get("task_type") or TASK_FOLLOWUP,
        "status": record.get("status") or "",
        "recipients": list(record.get("recipients") or []),
        "to": list(record.get("to") or []),
        "send_mode": record.get("send_mode") or "one",
        "subject": record.get("subject") or "",
        "body": record.get("body") or "",
        "attachment": attachment_meta(record.get("attachment")),
        "flags": dict(record.get("flags") or {}),
        "approved": bool(record.get("approved_fingerprint")),
        "missing_facts": list(record.get("missing_facts") or []),
        "gap": bool(record.get("gap")),
    }


class ProposalFollowupStore:
    """Durable proposal-follow-up drafts with per-email approval semantics."""

    def __init__(self, db_path: str = "", audit: Optional[Callable[..., None]] = None) -> None:
        self.db_path = Path(db_path) if db_path else data_dir() / "handl.db"
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._audit = audit
        self._conn = dbmod.connection(self.db_path)
        self._conn.execute(
            """CREATE TABLE IF NOT EXISTS proposal_followups (
                id TEXT PRIMARY KEY,
                tenant_id TEXT,
                opportunity_id TEXT,
                customer_name TEXT,
                task_type TEXT,
                recipients_json TEXT,
                send_mode TEXT,
                subject TEXT,
                body TEXT,
                attachment_json TEXT,
                flags_json TEXT,
                facts_json TEXT,
                missing_json TEXT,
                status TEXT,
                approved_fingerprint TEXT,
                approved_at TEXT,
                approved_by TEXT,
                sent_at TEXT,
                sent_by TEXT,
                provider TEXT,
                provider_id TEXT,
                chained_from TEXT,
                sandbox INTEGER DEFAULT 0,
                created_at TEXT,
                updated_at TEXT
            )"""
        )
        self._conn.execute(
            """CREATE TABLE IF NOT EXISTS proposal_company_profiles (
                tenant_id TEXT PRIMARY KEY,
                profile_json TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )"""
        )
        self._conn.commit()
        dbmod.ensure_schema(str(self.db_path))

    # ---- audit ----
    def _log(self, tenant_id: str, item_id: str, action: str) -> None:
        if self._audit is None:
            return
        try:
            self._audit(tenant_id, item_id, action)
        except Exception:
            pass

    # ---- company profile ----
    def company_profile(self, tenant_id: str) -> Dict[str, Any]:
        tid = (tenant_id or "").strip().lower()
        row = self._conn.execute(
            "SELECT profile_json FROM proposal_company_profiles WHERE tenant_id = ?", (tid,)
        ).fetchone()
        if not row:
            return dict(DEFAULT_COMPANY_PROFILE)
        try:
            return merge_company_profile(json.loads(row[0] or "{}"))
        except Exception:
            return dict(DEFAULT_COMPANY_PROFILE)

    def save_company_profile(self, tenant_id: str, profile: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        tid = (tenant_id or "").strip().lower()
        if not tid:
            raise ProposalFollowupError("invalid_request", "tenant_id required")
        merged = merge_company_profile(profile)
        self._conn.execute(
            """INSERT INTO proposal_company_profiles (tenant_id, profile_json, updated_at)
               VALUES (?, ?, ?)
               ON CONFLICT(tenant_id) DO UPDATE SET
                 profile_json=excluded.profile_json, updated_at=excluded.updated_at""",
            (tid, json.dumps(merged, sort_keys=True), _now_iso()),
        )
        self._conn.commit()
        self._log(tid, "company_profile", "PF_COMPANY_PROFILE_SAVED")
        return merged

    # ---- rows ----
    def _row_to_record(self, row: sqlite3.Row, include_attachment_data: bool = False) -> Dict[str, Any]:
        rec: Dict[str, Any] = {
            "id": row[0],
            "tenant_id": row[1],
            "opportunity_id": row[2] or "",
            "customer_name": row[3] or "",
            "task_type": row[4] or TASK_FOLLOWUP,
            "recipients": json.loads(row[5] or "[]"),
            "send_mode": row[6] or "one",
            "subject": row[7] or "",
            "body": row[8] or "",
            "attachment": json.loads(row[9] or "null"),
            "flags": json.loads(row[10] or "{}"),
            "facts": json.loads(row[11] or "{}"),
            "missing_facts": json.loads(row[12] or "[]"),
            "status": row[13] or STATUS_PENDING,
            "approved_fingerprint": row[14] or "",
            "approved_at": row[15] or "",
            "approved_by": row[16] or "",
            "sent_at": row[17] or "",
            "sent_by": row[18] or "",
            "provider": row[19] or "",
            "provider_id": row[20] or "",
            "chained_from": row[21] or "",
            "sandbox": bool(row[22]) if row[22] is not None else False,
            "created_at": row[23] or "",
            "updated_at": row[24] or "",
        }
        rec["gap"] = rec["status"] == STATUS_GAP or bool(rec["missing_facts"])
        rec["to"] = [r.get("email") or "" for r in rec["recipients"]]
        if not include_attachment_data and rec.get("attachment"):
            rec["attachment"] = attachment_meta(rec["attachment"])
        return rec

    _COLS = (
        "id, tenant_id, opportunity_id, customer_name, task_type, recipients_json, send_mode, "
        "subject, body, attachment_json, flags_json, facts_json, missing_json, status, "
        "approved_fingerprint, approved_at, approved_by, sent_at, sent_by, provider, provider_id, "
        "chained_from, sandbox, created_at, updated_at"
    )

    def get(self, tenant_id: str, item_id: str, include_attachment_data: bool = True) -> Dict[str, Any]:
        row = self._conn.execute(
            f"SELECT {self._COLS} FROM proposal_followups WHERE id = ? AND tenant_id = ?",
            (item_id, tenant_id),
        ).fetchone()
        if not row:
            raise KeyError(f"Proposal follow-up '{item_id}' not found.")
        return self._row_to_record(row, include_attachment_data=include_attachment_data)

    def list(self, tenant_id: str, mode: str = "live") -> List[Dict[str, Any]]:
        rows = self._conn.execute(
            f"SELECT {self._COLS} FROM proposal_followups WHERE tenant_id = ? ORDER BY created_at DESC, id DESC",
            (tenant_id,),
        ).fetchall()
        out: List[Dict[str, Any]] = []
        for row in rows:
            rec = self._row_to_record(row, include_attachment_data=False)
            if mode == "sandbox" and not rec.get("sandbox"):
                continue
            if mode == "live" and rec.get("sandbox"):
                continue
            out.append(rec)
        return out

    # ---- create ----
    def create(
        self,
        tenant_id: str,
        payload: Optional[Dict[str, Any]] = None,
        *,
        style_sign_off: str = "",
        sandbox: bool = False,
    ) -> Dict[str, Any]:
        """Draft the proposal follow-up email(s) from quote/deal facts only.

        Returns {"drafts": [record…], "missing_facts": […]} — when core facts are
        missing the record is a needs-you gap with an empty body (never a guess).
        """
        data = dict(payload or {})
        tid = (tenant_id or "").strip().lower()
        if not tid:
            raise ProposalFollowupError("invalid_request", "tenant_id required")

        quote = normalize_quote(data.get("quote") or data.get("facts"))
        task_type = (data.get("task_type") or TASK_FOLLOWUP).strip() or TASK_FOLLOWUP
        # Nudges are facts-light drafts: no quote gap, nothing to invent.
        is_nudge = task_type == TASK_NUDGE
        missing = [] if is_nudge else missing_core_facts(quote)
        recipients = normalize_recipients(data.get("recipients"))
        send_mode = (data.get("send_mode") or "one").strip().lower() or "one"
        if send_mode not in ("one", "separate"):
            raise ProposalFollowupError("invalid_request", "send_mode must be 'one' or 'separate'.")
        # Tenant company profile (saved config) is the base; any keys the caller
        # supplies win. Partial overrides never wipe the saved blurb/warranties.
        raw_profile = dict(self.company_profile(tid))
        for key, val in (data.get("company_profile") or {}).items():
            if key in DEFAULT_COMPANY_PROFILE:
                raw_profile[key] = val
        profile = merge_company_profile(raw_profile)
        # Intake facts fill what the profile does not know (e.g. "Company: Acme
        # Solar" in the intake text) — never the other way around.
        intake_company = (data.get("company_name") or "").strip()
        if intake_company and not (profile.get("company_name") or "").strip():
            profile["company_name"] = intake_company
        # Signature: explicit values win, then the company profile, then honest
        # placeholders in the body. Nothing here invents a name or phone.
        raw_sig = data.get("signature") if isinstance(data.get("signature"), dict) else {}
        signature = {
            "name": (raw_sig.get("name") or profile.get("signature_name") or "").strip(),
            "company": (raw_sig.get("company") or profile.get("company_name") or "").strip(),
            "phone": (raw_sig.get("phone") or profile.get("signature_phone") or "").strip(),
        }
        language = ((data.get("language") or data.get("language_preference") or "en") or "en").strip().lower()
        spanish_pref = language.startswith("es") or bool(data.get("spanish_preference"))
        spanish_close = bool(data.get("spanish_close")) and spanish_pref
        attachment = normalize_attachment(data.get("attachment"))
        highlights = (data.get("highlights") or "").strip()
        next_step = (data.get("next_step") or "").strip()
        customer_name = (data.get("customer_name") or data.get("name") or "").strip()
        if customer_name.lower() == "there":
            customer_name = ""
        if not customer_name:
            first = recipients[0] if recipients else {}
            customer_name = (first.get("name") or "").strip() or (first.get("email") or "").split("@")[0]
        opportunity_id = (data.get("opportunity_id") or "").strip()
        chained_from = (data.get("chained_from") or "").strip()

        flags: Dict[str, Any] = {
            "spanish_preference": bool(spanish_pref),
            "language": "es" if spanish_pref else "en",
            "quote_expiration": quote.get("expiration") or "",
            "attachment_file": bool(attachment),
            "send_mode": send_mode,
            "disclaimer_locked": True,
        }

        recipient_groups: List[List[Dict[str, str]]]
        if send_mode == "separate":
            recipient_groups = [[r] for r in recipients]
        else:
            recipient_groups = [recipients]

        default_subject = (
            f"Your {profile['company_name']} proposal" if profile.get("company_name") else "Your solar proposal"
        )

        drafts: List[Dict[str, Any]] = []
        for group in recipient_groups:
            record_id = "pf-" + uuid.uuid4().hex[:8]
            ts = _now_iso()
            subject = ""
            body = ""
            status = STATUS_DRAFT if is_nudge else (STATUS_GAP if missing else STATUS_PENDING)
            if is_nudge:
                subject = (data.get("subject") or "").strip() or "Quick follow-up on your proposal"
                body = (data.get("body") or "").strip() or build_nudge_body(
                    customer_name=customer_name,
                    signature=signature,
                    style_sign_off=style_sign_off,
                )
            elif not missing:
                subject = (data.get("subject") or "").strip() or default_subject
                body = (data.get("body") or "").strip() or build_body(
                    customer_name=customer_name,
                    quote=quote,
                    company_profile=profile,
                    signature=signature,
                    attachment=attachment,
                    highlights=highlights,
                    next_step=next_step,
                    spanish_close=spanish_close,
                    style_sign_off=style_sign_off,
                    language=flags["language"],
                )
            fingerprint = approval_fingerprint(group, subject, body, attachment) if body else ""
            self._conn.execute(
                f"INSERT INTO proposal_followups ({self._COLS}) VALUES ({','.join(['?'] * 25)})",
                (
                    record_id, tid, opportunity_id, customer_name, task_type,
                    json.dumps(group), send_mode, subject, body,
                    json.dumps(attachment) if attachment else "null",
                    json.dumps(flags, sort_keys=True), json.dumps(quote, sort_keys=True),
                    json.dumps(missing), status, "", "", "", "", "", "", "",
                    chained_from, 1 if sandbox else 0, ts, ts,
                ),
            )
            drafts.append({
                "id": record_id,
                "tenant_id": tid,
                "opportunity_id": opportunity_id,
                "customer_name": customer_name,
                "task_type": task_type,
                "recipients": group,
                "to": [r.get("email") or "" for r in group],
                "send_mode": send_mode,
                "subject": subject,
                "body": body,
                "attachment": attachment_meta(attachment),
                "flags": flags,
                "facts": quote,
                "missing_facts": list(missing),
                "gap": bool(missing),
                "status": status,
                "approved_fingerprint": "",
                "approved_at": "",
                "approved_by": "",
                "sent_at": "",
                "sent_by": "",
                "provider": "",
                "provider_id": "",
                "chained_from": chained_from,
                "sandbox": bool(sandbox),
                "created_at": ts,
                "updated_at": ts,
                "fingerprint": fingerprint,
            })
        self._conn.commit()
        for d in drafts:
            self._log(tid, d["id"], "PF_DRAFTED_GAP" if missing else "PF_DRAFTED")
        return {"drafts": drafts, "missing_facts": list(missing)}

    # ---- edit (invalidates approval) ----
    def update(self, tenant_id: str, item_id: str, changes: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        """Edit recipients/subject/body/attachment. Re-edit requires re-approve."""
        rec = self.get(tenant_id, item_id, include_attachment_data=True)
        if rec.get("status") == STATUS_SENT:
            raise ProposalFollowupError("already_sent", "Sent emails cannot be edited.")
        data = dict(changes or {})
        recipients = rec["recipients"]
        subject = rec["subject"]
        body = rec["body"]
        attachment = rec.get("attachment") or None
        if "recipients" in data:
            recipients = normalize_recipients(data.get("recipients"))
            if rec.get("send_mode") == "separate" and len(recipients) != 1:
                raise ProposalFollowupError("invalid_recipient", "Separate-send drafts carry exactly one recipient.")
        if "subject" in data:
            subject = (data.get("subject") or "").strip()
        if "body" in data:
            body = (data.get("body") or "").strip()
        if "attachment" in data:
            attachment = normalize_attachment(data.get("attachment"))
        if not subject or not body:
            raise ProposalFollowupError("empty_draft", "Subject and body cannot be empty.")
        violations = guardrail_violations(body, rec.get("task_type") or TASK_FOLLOWUP)
        if violations:
            raise ProposalFollowupError("GUARDRAIL_BLOCK", "Draft failed guardrails.", violations=violations)
        # The attachment flag must track the attachment record (honest modal/chips).
        flags = dict(rec.get("flags") or {})
        flags["attachment_file"] = bool(attachment)
        ts = _now_iso()
        # The old approval is kept only as history — it no longer covers this
        # content (approval_state reports stale_approval; sends require re-approve).
        self._conn.execute(
            "UPDATE proposal_followups SET recipients_json=?, subject=?, body=?, attachment_json=?, "
            "flags_json=?, status=?, updated_at=? WHERE id=? AND tenant_id=?",
            (
                json.dumps(recipients), subject, body,
                json.dumps(attachment) if attachment else "null",
                json.dumps(flags, sort_keys=True),
                STATUS_PENDING, ts, item_id, tenant_id,
            ),
        )
        self._conn.commit()
        self._log(tenant_id, item_id, "PF_EDITED_REAPPROVAL_REQUIRED")
        return self.get(tenant_id, item_id)

    # ---- approval (covers that specific email) ----
    def approve(self, tenant_id: str, item_id: str, actor: str = "") -> Dict[str, Any]:
        rec = self.get(tenant_id, item_id, include_attachment_data=True)
        if rec.get("status") == STATUS_SENT:
            raise ProposalFollowupError("already_sent", "This email was already sent.")
        if rec.get("gap") or rec.get("missing_facts"):
            raise ProposalFollowupError(
                "needs_you_gap",
                "Quote facts are missing — fill the gap before drafting.",
                missing_facts=list(rec.get("missing_facts") or []),
            )
        try:
            assert_guardrails(rec.get("body") or "", rec.get("task_type") or TASK_FOLLOWUP)
        except ValueError as exc:
            raise ProposalFollowupError("guardrail_blocked", str(exc))
        fingerprint = approval_fingerprint(
            rec.get("recipients") or [], rec.get("subject") or "", rec.get("body") or "", rec.get("attachment") or None,
        )
        ts = _now_iso()
        self._conn.execute(
            "UPDATE proposal_followups SET status=?, approved_fingerprint=?, approved_at=?, approved_by=?, updated_at=? "
            "WHERE id=? AND tenant_id=?",
            (STATUS_APPROVED, fingerprint, ts, (actor or "").strip(), ts, item_id, tenant_id),
        )
        self._conn.commit()
        self._log(tenant_id, item_id, "PF_APPROVED")
        return self.get(tenant_id, item_id)

    def approval_state(self, tenant_id: str, item_id: str) -> Dict[str, Any]:
        """Current content vs approval: approved only when fingerprints match."""
        rec = self.get(tenant_id, item_id, include_attachment_data=True)
        current = approval_fingerprint(
            rec.get("recipients") or [], rec.get("subject") or "", rec.get("body") or "", rec.get("attachment") or None,
        )
        approved_fp = rec.get("approved_fingerprint") or ""
        return {
            "approved": bool(approved_fp) and approved_fp == current,
            "stale_approval": bool(approved_fp) and approved_fp != current,
            "fingerprint": current,
            "approved_fingerprint": approved_fp,
            "status": rec.get("status") or "",
        }

    def require_preapproved(self, tenant_id: str, item_id: str) -> Dict[str, Any]:
        """Send gate: only THIS exact email (recipients+body+attachment) may go."""
        rec = self.get(tenant_id, item_id, include_attachment_data=True)
        state = self.approval_state(tenant_id, item_id)
        if not state["approved"]:
            raise ProposalFollowupError(
                "reapproval_required",
                "This specific email is not approved. Approve it again before sending.",
                stale_approval=bool(state.get("stale_approval")),
                status=state.get("status") or "",
            )
        return rec

    # ---- send bookkeeping ----
    def mark_sent(
        self,
        tenant_id: str,
        item_id: str,
        *,
        actor: str = "",
        provider: str = "",
        provider_id: str = "",
    ) -> Dict[str, Any]:
        rec = self.get(tenant_id, item_id)
        if rec.get("status") == STATUS_SENT:
            return rec
        ts = _now_iso()
        self._conn.execute(
            "UPDATE proposal_followups SET status=?, sent_at=?, sent_by=?, provider=?, provider_id=?, updated_at=? "
            "WHERE id=? AND tenant_id=?",
            (STATUS_SENT, ts, (actor or "").strip(), provider or "", provider_id or "", ts, item_id, tenant_id),
        )
        self._conn.commit()
        self._log(tenant_id, item_id, f"PF_SENT:{rec.get('to') or ''}")
        return self.get(tenant_id, item_id)

    # ---- chain: next recommended draft (draft only) ----
    def chain_nudge(self, tenant_id: str, sent_record: Dict[str, Any], *, style_sign_off: str = "", sandbox: bool = False) -> Optional[Dict[str, Any]]:
        """After send (or manual send), queue the 3-day nudge as a draft only."""
        if not sent_record:
            return None
        result = self.create(
            tenant_id,
            {
                "opportunity_id": sent_record.get("opportunity_id") or "",
                "customer_name": sent_record.get("customer_name") or "",
                "recipients": sent_record.get("recipients") or [],
                "send_mode": "one",
                "subject": "Quick follow-up on your proposal",
                "task_type": TASK_NUDGE,
                "chained_from": sent_record.get("id") or "",
            },
            style_sign_off=style_sign_off,
            sandbox=sandbox,
        )
        drafts = result.get("drafts") or []
        if not drafts:
            return None
        self._log(tenant_id, drafts[0]["id"], "PF_CHAINED_NUDGE_DRAFT")
        return self.get(tenant_id, drafts[0]["id"])

    def chain_pending_nudges(self, tenant_id: str, *, style_sign_off: str = "") -> List[Dict[str, Any]]:
        """Run the 3-day nudge chain: every SENT record with no chained child gets one.

        Idempotent — a record that already has a chained nudge is skipped. The
        nudge is a draft only and is never auto-sent.
        """
        tid = (tenant_id or "").strip()
        if not tid:
            return []
        records = self.list(tid, mode="live") + self.list(tid, mode="sandbox")
        parents = {r.get("chained_from") for r in records if r.get("chained_from")}
        created: List[Dict[str, Any]] = []
        for rec in records:
            if (rec.get("status") or "") != STATUS_SENT:
                continue
            rid = rec.get("id") or ""
            if not rid or rid in parents:
                continue
            child = self.chain_nudge(
                tid, rec,
                style_sign_off=style_sign_off,
                sandbox=bool(rec.get("sandbox")),
            )
            if child:
                parents.add(child.get("id") or "")
                created.append(child)
        return created


# ---- human one-push: approve that email, then send (never policy auto-send) ----

# MOCK_EMAIL is the process-wide singleton from delivery_providers (shared with
# the fail-closed resolver). Production resolves a real provider fail-closed:
# missing credentials => provider_not_configured, nothing sent.


def one_push_approve_send_email(
    *,
    tenant_id: str,
    store: ProposalFollowupStore,
    authority: Any,
    item_id: str,
    actor: str,
    provider: Optional[Any] = None,
    agent_id: str = "closer",
    rate_allow: Optional[Any] = None,
    chain_next: Optional[Any] = None,
    require_preapproval: bool = False,
    sandbox: bool = False,
) -> Dict[str, Any]:
    """Human one-push of ONE approved email. Not policy auto-send.

    Order: load + guardrail check → (approve this exact content unless the
    caller demands a pre-approval) → audit handoff (reversible) → provider send →
    mark SENT + audit handed_off (not reversible) → chain the next draft.

    require_preapproval=True is the plain send path: it refuses when the current
    recipients/body/attachment no longer match what was approved.

    Fail-closed: when no provider is injected and no real credentials are set,
    the send returns provider_not_configured and nothing is transmitted.
    """
    tid = (tenant_id or "").strip().lower()
    if not tid:
        raise ProposalFollowupError("invalid_request", "tenant_id required")
    if not actor:
        raise ProposalFollowupError("invalid_request", "actor required (human one-push)")
    if provider is None:
        resolved = resolve_email_provider()
        if not resolved.get("ok"):
            result = resolved.get("result") or {}
            raise ProposalFollowupError(
                PROVIDER_NOT_CONFIGURED,
                result.get("message") or "Email provider not configured.",
                provider=result.get("provider") or "none",
            )
        provider = resolved["instance"]

    try:
        rec = store.get(tid, item_id, include_attachment_data=True)
    except KeyError:
        raise ProposalFollowupError("not_found", "Draft not found.")

    status = (rec.get("status") or "").upper()
    if status == STATUS_SENT:
        raise ProposalFollowupError("already_sent", "This email was already sent.")
    if rec.get("gap") or rec.get("missing_facts"):
        raise ProposalFollowupError(
            "needs_you_gap",
            "Quote facts are missing — this is a needs-you gap, not a sendable draft.",
            missing_facts=list(rec.get("missing_facts") or []),
        )

    body = rec.get("body") or ""
    try:
        assert_guardrails(body, rec.get("task_type") or TASK_FOLLOWUP)
    except ValueError as exc:
        raise ProposalFollowupError("guardrail_blocked", str(exc))

    to = [e for e in (rec.get("to") or []) if e]
    if not to:
        raise ProposalFollowupError("invalid_recipient", "At least one recipient is required.")
    subject = (rec.get("subject") or "").strip()
    if not subject:
        raise ProposalFollowupError("invalid_request", "A subject is required.")
    attachment = rec.get("attachment") or None
    if attachment and not (attachment.get("filename") or "").strip():
        raise ProposalFollowupError("invalid_attachment", "Attachment is missing its filename.")

    if rate_allow is not None:
        if not rate_allow(f"pf_send:{tid}"):
            raise ProposalFollowupError(
                "rate_limited",
                "Send rate limit reached. Try again shortly.",
                authority_state="needs-you",
            )

    if require_preapproval:
        rec = store.require_preapproved(tid, item_id)
    elif (rec.get("status") or "").upper() in (STATUS_PENDING, STATUS_GAP, STATUS_DRAFT):
        # The one-push IS the explicit approval of this specific email.
        rec = store.approve(tid, item_id, actor=actor)

    item_payload = {
        "id": rec.get("id"),
        "task_type": rec.get("task_type") or TASK_FOLLOWUP,
        "draft_text": body,
        "to_email": ", ".join(to),
        "opportunity_id": rec.get("opportunity_id") or "",
        "template_id": rec.get("task_type") or TASK_FOLLOWUP,
        "channel": "email",
        "status": rec.get("status") or "",
        "subject": subject,
    }

    handoff = authority.record_send_handoff_started(
        tenant_id=tid,
        agent_id=agent_id,
        item=item_payload,
        decision=_human_decision(item_payload),
        actor=actor,
        authority_state="human_approved",
    )

    # Attachment honesty: pass the full record (with data_b64) so the provider
    # can attach real PDF bytes. attachment_meta strips bytes for screens only.
    send_attachments: List[Dict[str, Any]] = []
    if attachment:
        if attachment_is_real(attachment):
            send_attachments = [attachment]
        # Filename-only (content_pending) attachments are NOT attached and the
        # body must not claim they are (build_body already enforces this).

    sent = provider.send(
        to,
        subject,
        body,
        attachments=send_attachments,
        metadata={"item_id": rec.get("id"), "opportunity_id": rec.get("opportunity_id") or ""},
    )
    if not sent.get("ok"):
        authority.record_send_provider_failure(
            tenant_id=tid,
            agent_id=agent_id,
            item_id=rec.get("id"),
            to_email=", ".join(to),
            error=sent.get("error") or "send_failed",
            actor=actor,
        )
        raise ProposalFollowupError(
            "send_failed",
            "Could not deliver this email. Draft remains reversible; try again.",
            provider=sent.get("provider") or provider.name,
        )

    sent_rec = store.mark_sent(
        tid, rec["id"], actor=actor,
        provider=sent.get("provider") or provider.name,
        provider_id=sent.get("provider_id") or "",
    )
    handed = authority.record_send_handed_off(
        tenant_id=tid,
        agent_id=agent_id,
        item_id=rec["id"],
        to_email=", ".join(to),
        provider=sent.get("provider") or provider.name,
        provider_id=sent.get("provider_id") or "",
        actor=actor,
        authority_state="human_approved",
    )

    chained: Optional[Dict[str, Any]] = None
    if chain_next is not None:
        try:
            chained = chain_next(tid, sent_rec)
        except Exception:
            chained = None

    return {
        "ok": True,
        "id": rec["id"],
        "status": sent_rec.get("status") or STATUS_SENT,
        "to": to,
        "subject": subject,
        "attachment": attachment_meta(attachment),
        "channel": "email",
        "provider": sent.get("provider") or provider.name,
        "provider_id": sent.get("provider_id") or "",
        **test_mode_fields(sent.get("provider") or provider.name),
        "reversible": False,
        "reversibility": "handed_off",
        "authority_state": "human_approved",
        "audit_ids": [handoff.get("audit_id"), handed.get("audit_id")],
        "chained": chained,
        "human_approved": True,
        "policy_auto_send": False,
        "send_authority_enabled": False,
        "sandbox": bool(sandbox),
    }


class _HumanDecision:
    """Minimal PolicyDecision-shaped object for audit calls (human send)."""

    def __init__(self, item: Dict[str, Any]) -> None:
        self.allowed = True
        self.authority_state = "human_approved"
        self.reason = "human_one_push_approve"
        self.failed_clauses: List[str] = []
        self.matched_clauses: List[str] = [
            "human_explicit_approve",
            "channel_email",
            "guardrails_passed",
            "recipients_body_attachment_approved",
        ]
        self.policy_snapshot = {"path": "human_one_push", "item_id": item.get("id"), "channel": "email"}

    def to_dict(self) -> Dict[str, Any]:
        return {
            "allowed": self.allowed,
            "authority_state": self.authority_state,
            "reason": self.reason,
            "failed_clauses": list(self.failed_clauses),
            "matched_clauses": list(self.matched_clauses),
            "policy_snapshot": dict(self.policy_snapshot),
        }


def _human_decision(item: Dict[str, Any]) -> _HumanDecision:
    return _HumanDecision(item)
