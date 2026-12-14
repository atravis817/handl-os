"""Deterministic Salesforce stale-pipeline report for Handl.

This module is the productized version of the REDACTED_CLIENT handoff:
opportunities are read from a Salesforce CSV export (with optional primary
contact columns or a second Contact Roles CSV), stale is measured by
Last Activity (never Last Modified), blank-activity rows are kept in a second
list, duplicates are merged, contact data is cleaned, and the result is
grouped/sorted per rep for .xlsx / PDF export.

The module never writes to a CRM, never sends outreach, and has no network
access.  Every rule below is deterministic so the same CSV + filters produce
the same report.
"""

import csv
import io
import json
import re
import sqlite3
import uuid
import zipfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from auth_store import data_dir

DEFAULT_STALE_DAYS = 90
DEFAULT_STAGES = [
    "1 Appointment Set",
    "2 Quote Preparation",
    "3 Contract Preparation",
]
DEFAULT_STATES = ["NY", "NJ"]
DEFAULT_CREATED_AFTER = "2026-01-01"

STATE_NAMES = {
    "alabama": "AL", "alaska": "AK", "arizona": "AZ", "arkansas": "AR",
    "california": "CA", "colorado": "CO", "connecticut": "CT", "delaware": "DE",
    "district of columbia": "DC", "florida": "FL", "georgia": "GA", "hawaii": "HI",
    "idaho": "ID", "illinois": "IL", "indiana": "IN", "iowa": "IA", "kansas": "KS",
    "kentucky": "KY", "louisiana": "LA", "maine": "ME", "maryland": "MD",
    "massachusetts": "MA", "michigan": "MI", "minnesota": "MN", "mississippi": "MS",
    "missouri": "MO", "montana": "MT", "nebraska": "NE", "nevada": "NV",
    "new hampshire": "NH", "new jersey": "NJ", "new mexico": "NM", "new york": "NY",
    "north carolina": "NC", "north dakota": "ND", "ohio": "OH", "oklahoma": "OK",
    "oregon": "OR", "pennsylvania": "PA", "rhode island": "RI", "south carolina": "SC",
    "south dakota": "SD", "tennessee": "TN", "texas": "TX", "utah": "UT",
    "vermont": "VT", "virginia": "VA", "washington": "WA", "west virginia": "WV",
    "wisconsin": "WI", "wyoming": "WY",
}

MAX_DAYS = 3650
MAX_ROSTER = 500

# Salesforce exports vary wildly by report type.  Aliases are lower-cased by
# _get_col, so keep these human-readable.
OPP_ID_COLS = ("Opportunity ID", "Opportunity_Id", "OpportunityID", "Opp ID", "Id")
OPP_NAME_COLS = ("Opportunity Name", "Opportunity", "Name", "Deal Name")
ACCOUNT_COLS = ("Account Name", "Account", "Customer", "Customer Name", "Account: Name")
STAGE_COLS = ("Stage", "Stage Name", "Opportunity Stage", "Stage: Name")
CREATED_COLS = ("Created Date", "Created On", "Created", "CreatedDate", "Created At")
LAST_ACTIVITY_COLS = (
    "Last Activity",
    "Last Activity Date",
    "Last Activity Date/Time",
    "LastActivityDate",
    "Last Activity: Date",
)
LAST_MODIFIED_COLS = (
    "Last Modified",
    "Last Modified Date",
    "Last Modified Date/Time",
    "LastModifiedDate",
    "Last Modified: Date",
)
OWNER_COLS = (
    "Opportunity Owner",
    "Opportunity Owner Name",
    "Owner",
    "Owner Name",
    "Owner: Full Name",
)
OWNER_EMAIL_COLS = (
    "Opportunity Owner Email",
    "Owner Email",
    "Owner: Email",
    "Owner: Email Address",
)
STATE_COLS = (
    "Billing State",
    "Billing State/Province",
    "BillingState",
    "Opportunity State",
    "State",
    "State/Province",
)
CONTACT_NAME_COLS = (
    "Primary Contact",
    "Primary Contact Name",
    "Contact Name",
    "Contact: Name",
    "Contact Full Name",
    "Contact",
)
CONTACT_PHONE_COLS = (
    "Contact Phone",
    "Primary Contact Phone",
    "Contact: Phone",
)
# Generic "Phone" is ambiguous (often the opportunity/company number).
# It is intentionally NOT a contact-phone column — it falls through to
# OPP_PHONE_COLS so the source label stays honest.
CONTACT_PHONE_COLS_AMBIGUOUS = ("Phone",)
CONTACT_MOBILE_COLS = (
    "Contact Mobile",
    "Primary Contact Mobile",
    "Contact: Mobile",
    "Mobile",
    "Mobile Phone",
)
CONTACT_EMAIL_COLS = (
    "Contact Email",
    "Primary Contact Email",
    "Contact: Email",
    "Email",
    "Email Address",
)
CONTACT_ADDRESS_COLS = (
    "Mailing Address",
    "Contact Mailing Address",
    "Primary Contact Mailing Address",
    "Contact: Mailing Address",
    "Contact Mailing Street",
    "Address",
)
CONTACT_STATE_COLS = (
    "Contact Mailing State",
    "Contact: Mailing State",
    "Mailing State",
    "Mailing State/Province",
)
CONTACT_CITY_COLS = ("Contact Mailing City", "Contact: Mailing City", "Mailing City", "City")
CONTACT_ZIP_COLS = ("Contact Mailing Zip", "Contact: Mailing Zip", "Mailing Zip", "Postal Code", "Zip")
OPP_PHONE_COLS = (
    "Opportunity Phone",
    "Opportunity: Phone",
    "Main Phone",
    "Billing Phone",
    "Company Phone",
    "Phone",
)
STATUS_COLS = ("Opportunity Status", "Status", "Is Closed", "Closed", "Open")
PRIMARY_FLAG_COLS = (
    "Primary",
    "Is Primary",
    "Primary Contact Flag",
    "Contact Role Primary",
    "Primary: Primary",
)

PLACEHOLDER_EMAIL_DOMAINS = {
    "example.com", "example.net", "example.org", "test.com", "test.test",
    "domain.com", "yourdomain.com", "email.com", "noemail.com", "invalid.com",
    "localhost", "sample.com", "mailinator.com",
}
PLACEHOLDER_EMAIL_LOCALS = {
    "noemail", "no-reply", "noreply", "do-not-reply", "donotreply", "test",
    "example", "none", "na", "n/a", "xxx", "unknown", "notreal",
}
PLACEHOLDER_PHONES = {
    "0000000000", "1111111111", "1234567890", "5555555555", "9999999999",
}

DEFAULT_PRESETS: List[Dict[str, Any]] = [
    {
        "id": "preset_stale_90",
        "name": "Stale 90d · phases 1–3 · NY/NJ",
        "builtin": True,
        "filters": {
            "stages": list(DEFAULT_STAGES),
            "stale_days": DEFAULT_STALE_DAYS,
            "created_on_or_after": DEFAULT_CREATED_AFTER,
            "states": list(DEFAULT_STATES),
            "owners": [],
            "exclude_owners": [],
            "open_only": True,
            "include_blank_activity": True,
        },
    },
    {
        "id": "preset_stale_60",
        "name": "Stale 60d · phases 1–3 · NY/NJ",
        "builtin": True,
        "filters": {
            "stages": list(DEFAULT_STAGES),
            "stale_days": 60,
            "created_on_or_after": DEFAULT_CREATED_AFTER,
            "states": list(DEFAULT_STATES),
            "owners": [],
            "exclude_owners": [],
            "open_only": True,
            "include_blank_activity": True,
        },
    },
    {
        "id": "preset_ny_90",
        "name": "NY only · stale 90d",
        "builtin": True,
        "filters": {
            "stages": list(DEFAULT_STAGES),
            "stale_days": DEFAULT_STALE_DAYS,
            "created_on_or_after": DEFAULT_CREATED_AFTER,
            "states": ["NY"],
            "owners": [],
            "exclude_owners": [],
            "open_only": True,
            "include_blank_activity": True,
        },
    },
]


# ---------------------------------------------------------------------------
# Small deterministic helpers
# ---------------------------------------------------------------------------


def _key(value: Any) -> str:
    """Normalize a name for comparisons while preserving display text elsewhere."""
    text = str(value or "").strip().lower()
    text = text.replace("&", " and ")
    text = re.sub(r"[^a-z0-9@.+]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _norm_bool(value: Any) -> bool:
    return str(value or "").strip().lower() in ("1", "true", "yes", "y", "open", "primary")


def _flag(value: Any, default: bool = True) -> bool:
    """Boolean from JSON bool or form text; None keeps the default."""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "y", "on")


def _norm_state(value: Any) -> str:
    """Two-letter state code from 'NY', 'ny', 'New York', or 'New York, NY'."""
    text = str(value or "").strip()
    if not text:
        return ""
    low = re.sub(r"\s+", " ", text.lower())
    if low in STATE_NAMES:
        return STATE_NAMES[low]
    if re.fullmatch(r"[A-Za-z]{2}", text):
        return text.upper()
    loose = re.sub(r"[^a-z ]+", " ", low)
    loose = re.sub(r"\s+", " ", loose).strip()
    if loose in STATE_NAMES:
        return STATE_NAMES[loose]
    return ""


def _row_get(row: Dict[str, str], *names: str) -> str:
    lowered = {str(k).strip().lower(): (v or "").strip() for k, v in row.items() if k}
    for name in names:
        value = lowered.get(name.lower(), "")
        if value:
            return value
    return ""


def _row_has(row: Dict[str, str], *names: str) -> bool:
    lowered = {str(k).strip().lower() for k in row.keys() if k}
    return any(name.lower() in lowered for name in names)


def parse_date(value: Any) -> Optional[date]:
    """Parse the date shapes Salesforce exports use; never raise."""
    text = str(value or "").strip()
    if not text:
        return None
    # Timestamps: keep the date portion; handle Z / offsets / T separators.
    text = text.replace("Z", "+00:00")
    if "T" in text:
        text = text.split("T", 1)[0]
    else:
        text = text.split(" ", 1)[0]
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%Y/%m/%d", "%d-%b-%Y", "%b %d, %Y", "%B %d, %Y"):
        try:
            return datetime.strptime(text[:32], fmt).date()
        except ValueError:
            continue
    return None


def _iso_day(value: Optional[date]) -> str:
    return value.isoformat() if value else ""


def _as_list(value: Any) -> List[str]:
    """Accept a JSON list, comma/newline/semicolon text, or a single string."""
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        raw = [str(v) for v in value]
    else:
        raw = re.split(r"[\n,;]+|\s+and\s+", str(value), flags=re.IGNORECASE)
    out: List[str] = []
    seen = set()
    for item in raw:
        text = re.sub(r"^\s*(?:[-*•]+|\d+[.)])\s*", "", str(item or "")).strip().strip('"').strip("'")
        if not text:
            continue
        key = _key(text)
        if not key or key in seen:
            continue
        seen.add(key)
        out.append(text)
    return out


def parse_roster(value: Any) -> List[str]:
    """Parse pasted rep names, one per line or comma separated.

    Also accepts "Name <email@example.com>" snippets and keeps both tokens so
    owner-name or owner-email matching works.
    """
    if isinstance(value, (list, tuple, set)):
        raw: List[str] = []
        for item in value:
            raw.extend(parse_roster(item))
    else:
        raw = _as_list(value)
    out: List[str] = []
    seen = set()
    for item in raw:
        text = str(item or "").strip()
        if not text:
            continue
        variants = [text]
        match = re.search(r"<([^>]+)>", text)
        if match:
            email = match.group(1).strip()
            name = re.sub(r"<[^>]*>", "", text).strip()
            variants = [name, email] if name else [email]
        for variant in variants:
            key = _key(variant)
            if key and key not in seen:
                seen.add(key)
                out.append(variant)
        if len(out) >= MAX_ROSTER * 2:
            break
    return out[:MAX_ROSTER]


def _stage_matches(stage: str, wanted: Iterable[str]) -> bool:
    s = _key(stage)
    if not s:
        return False
    s_num = re.match(r"(\d+)", s)
    for item in wanted:
        w = _key(item)
        if not w:
            continue
        if s == w or w in s or s in w:
            return True
        w_num = re.match(r"(\d+)", w)
        if s_num and w_num and s_num.group(1) == w_num.group(1):
            return True
    return False


def _owner_matches(owner: str, owner_email: str, candidates: Iterable[str]) -> bool:
    keys = [k for k in (_key(owner), _key(owner_email)) if k]
    if not keys:
        return False
    for candidate in candidates:
        c = _key(candidate)
        if not c:
            continue
        for k in keys:
            if c == k or (len(c) >= 4 and c in k) or (len(k) >= 4 and k in c):
                return True
    return False


def _is_closed(row: Dict[str, str], stage: str) -> bool:
    status = _row_get(row, *STATUS_COLS).strip().lower()
    if status in ("true", "yes", "1", "closed", "won", "lost", "closed won", "closed lost"):
        return True
    if status in ("false", "no", "0", "open"):
        return False
    stage_l = (stage or "").strip().lower()
    return any(token in stage_l for token in ("closed", "won", "lost", "dead"))


def _is_placeholder_email(email: str) -> bool:
    text = (email or "").strip().lower()
    if not text or "@" not in text:
        return False
    local, domain = text.rsplit("@", 1)
    if domain in PLACEHOLDER_EMAIL_DOMAINS:
        return True
    if any(domain.endswith("." + d) for d in PLACEHOLDER_EMAIL_DOMAINS if "." in d):
        return True
    # RFC 2606/6761 reserved TLDs are never real deliverable addresses.
    tld = domain.rsplit(".", 1)[-1] if "." in domain else domain
    if tld in ("invalid", "test", "example", "localhost", "local", "alt"):
        return True
    if local in PLACEHOLDER_EMAIL_LOCALS:
        return True
    if local.startswith(("test", "example", "noreply", "no-reply")):
        return True
    return False


def _clean_phone(value: str) -> str:
    text = (value or "").strip()
    digits = re.sub(r"\D", "", text)
    if not digits or digits in PLACEHOLDER_PHONES:
        return ""
    if len(digits) == 10:
        return f"({digits[:3]}) {digits[3:6]}-{digits[6:]}"
    if len(digits) == 11 and digits.startswith("1"):
        return f"({digits[1:4]}) {digits[4:7]}-{digits[7:]}"
    return text


def _state_from_address(address: str, explicit_state: str = "") -> str:
    state = _norm_state(explicit_state)
    if state:
        return state
    text = (address or "").strip()
    if not text:
        return ""
    match = re.search(r",\s*([A-Za-z]{2})\s+\d{5}(?:-\d{4})?\b", text)
    if match:
        return match.group(1).upper()
    match = re.search(r"\b([A-Za-z]{2})\s+\d{5}(?:-\d{4})?\s*$", text)
    if match:
        return match.group(1).upper()
    return ""


def _contact_key(row: Dict[str, str]) -> str:
    opp = _row_get(row, *OPP_ID_COLS)
    return _key(opp)


def _contact_info(row: Dict[str, str]) -> Dict[str, Any]:
    address = _row_get(row, *CONTACT_ADDRESS_COLS)
    if not address:
        parts = [
            _row_get(row, *CONTACT_CITY_COLS),
            _row_get(row, *CONTACT_STATE_COLS),
            _row_get(row, *CONTACT_ZIP_COLS),
        ]
        address = ", ".join(p for p in parts if p)
    return {
        "contact_name": _row_get(row, *CONTACT_NAME_COLS),
        "contact_phone": _clean_phone(_row_get(row, *CONTACT_PHONE_COLS)),
        "contact_mobile": _clean_phone(_row_get(row, *CONTACT_MOBILE_COLS)),
        "contact_email": _row_get(row, *CONTACT_EMAIL_COLS),
        "mailing_address": address,
        "contact_state": _state_from_address(address, _row_get(row, *CONTACT_STATE_COLS)),
        "is_primary": _norm_bool(_row_get(row, *PRIMARY_FLAG_COLS)),
    }


def build_contact_index(contacts_csv: str) -> Dict[str, Dict[str, Any]]:
    """Index a Contact Roles CSV by Opportunity ID, preferring Primary = True."""
    if not (contacts_csv or "").strip():
        return {}
    reader = csv.DictReader(io.StringIO(contacts_csv.strip()))
    chosen: Dict[str, Dict[str, Any]] = {}
    for raw in reader:
        if not raw or not any((v or "").strip() for v in raw.values()):
            continue
        key = _contact_key(raw)
        if not key:
            continue
        info = _contact_info(raw)
        info["source"] = "contact_csv"
        existing = chosen.get(key)
        if existing is None:
            chosen[key] = info
        elif info.get("is_primary") and not existing.get("is_primary"):
            # Primary contact wins; keep non-primary values only as a fallback.
            for field in ("contact_name", "contact_phone", "contact_mobile", "contact_email", "mailing_address", "contact_state"):
                if not info.get(field) and existing.get(field):
                    info[field] = existing[field]
            chosen[key] = info
        elif not existing.get("is_primary"):
            for field in ("contact_name", "contact_phone", "contact_mobile", "contact_email", "mailing_address", "contact_state"):
                if not existing.get(field) and info.get(field):
                    existing[field] = info[field]
    return chosen


def default_filters() -> Dict[str, Any]:
    return {
        "stages": list(DEFAULT_STAGES),
        "stale_days": DEFAULT_STALE_DAYS,
        "created_on_or_after": DEFAULT_CREATED_AFTER,
        "states": list(DEFAULT_STATES),
        "owners": [],
        "exclude_owners": [],
        "open_only": True,
        "include_blank_activity": True,
        "as_of": "",
    }


def normalize_filters(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Clamp and canonicalize user/voice filters. Never raises on bad numbers."""
    base = default_filters()
    raw = raw or {}
    stages = _as_list(raw.get("stages"))
    if not stages:
        stages = list(DEFAULT_STAGES)
    try:
        stale_days = int(raw.get("stale_days", DEFAULT_STALE_DAYS) or DEFAULT_STALE_DAYS)
    except (TypeError, ValueError):
        stale_days = DEFAULT_STALE_DAYS
    stale_days = max(1, min(MAX_DAYS, stale_days))
    states = _as_list(raw.get("states"))
    states = [s for s in (_norm_state(item) for item in states) if s]
    if not states:
        states = list(DEFAULT_STATES)
    if "created_on_or_after" in raw:
        created_text = _iso_day(parse_date(raw.get("created_on_or_after")))
    else:
        created_text = base["created_on_or_after"]
    as_of = parse_date(raw.get("as_of")) or datetime.now(timezone.utc).date()
    return {
        "stages": stages[:20],
        "stale_days": stale_days,
        "created_on_or_after": created_text,
        "states": states[:20],
        "owners": parse_roster(raw.get("owners")),
        "exclude_owners": parse_roster(raw.get("exclude_owners")),
        "open_only": _flag(raw.get("open_only"), True),
        "include_blank_activity": _flag(raw.get("include_blank_activity"), True),
        "as_of": _iso_day(as_of),
    }


# ---------------------------------------------------------------------------
# Voice / Relay deterministic filter changes
# ---------------------------------------------------------------------------


def apply_voice_changes(utterance: str, filters: Optional[Dict[str, Any]]) -> Tuple[Dict[str, Any], List[str]]:
    """Apply a spoken filter change without touching CRM data.

    Examples supported: "add stage 3", "remove stage 2", "60 days",
    "exclude Dana Manager and Vic VP", "NY only", "since 1/1/2026",
    "include blank activity", "as of 12/13/2026".
    """
    updated = normalize_filters(filters)
    text = str(utterance or "").strip()
    lowered = text.lower()
    changes: List[str] = []
    if not lowered:
        return updated, changes

    # Stages: number references first, then explicit stage names.
    remove_mode = bool(re.search(r"\b(remove|drop|without|exclude)\b[^.]*\bstage\b", lowered))
    for match in re.finditer(r"\bstage\s*(\d{1,2})\b", lowered):
        number = match.group(1)
        label = next((s for s in DEFAULT_STAGES if _key(s).startswith(number + " ")), f"Stage {number}")
        if remove_mode:
            before = len(updated["stages"])
            updated["stages"] = [s for s in updated["stages"] if not _stage_matches(s, [label])]
            if len(updated["stages"]) != before:
                changes.append(f"Removed stage {number}")
        else:
            if not _stage_matches(label, updated["stages"]):
                updated["stages"].append(label)
                changes.append(f"Added stage {number}")
    # Explicit named stages.
    for label in DEFAULT_STAGES:
        name = _key(label)
        if name and name in lowered and not _stage_matches(label, updated["stages"]):
            updated["stages"].append(label)
            changes.append(f"Added {label}")

    # Stale threshold.
    day_match = re.search(r"\b(\d{1,4})\s*(?:day|days|d)\b", lowered)
    if day_match:
        days = max(1, min(MAX_DAYS, int(day_match.group(1))))
        if days != updated["stale_days"]:
            updated["stale_days"] = days
            changes.append(f"Stale threshold set to {days} days")

    # Created-on-or-after.
    date_match = re.search(
        r"\b(?:created\s+)?(?:after|since|from)\s+(\d{1,2}/\d{1,2}/\d{2,4}|\d{4}-\d{2}-\d{2})",
        lowered,
    )
    if date_match:
        parsed = parse_date(date_match.group(1))
        if parsed:
            updated["created_on_or_after"] = parsed.isoformat()
            changes.append(f"Created on or after {parsed.isoformat()}")
    as_of_match = re.search(r"\bas of\s+(\d{1,2}/\d{1,2}/\d{2,4}|\d{4}-\d{2}-\d{2})", lowered)
    if as_of_match:
        parsed = parse_date(as_of_match.group(1))
        if parsed:
            updated["as_of"] = parsed.isoformat()
            changes.append(f"As of {parsed.isoformat()}")

    # States.
    states: List[str] = []
    if "new york" in lowered or re.search(r"\bny\b", lowered):
        states.append("NY")
    if "new jersey" in lowered or re.search(r"\bnj\b", lowered):
        states.append("NJ")
    if "all states" in lowered:
        states = list(DEFAULT_STATES)
    if states:
        if "only" in lowered or "just" in lowered:
            updated["states"] = states
            changes.append("States set to " + "/".join(states))
        else:
            for state in states:
                if state not in updated["states"]:
                    updated["states"].append(state)
            changes.append("Added state " + "/".join(states))

    # Exclusions.
    exclude_match = re.search(
        r"\b(?:exclude|excluding|minus)\s+(?:these\s+)?(?:names?\s*:?\s*)?([^.;]+?)(?=\s+(?:from|and run|then)\b|[.;]|$)",
        text,
        flags=re.IGNORECASE,
    )
    if exclude_match:
        names = [
            name for name in parse_roster(exclude_match.group(1))
            if not re.match(r"^\d+\s*days?\b", name, re.IGNORECASE)
            and not re.match(r"^(?:stage|state|as of|include|show|hide|only)\b", name, re.IGNORECASE)
        ]
        added = 0
        for name in names:
            if not _owner_matches(name, "", updated["exclude_owners"]):
                updated["exclude_owners"].append(name)
                added += 1
        if added:
            changes.append("Excluded " + ", ".join(names))

    # Only / for a named rep (kept conservative: a trailing name list).
    only_match = re.search(r"\b(?:only|for|team(?: is| of)?)\s+([A-Z][A-Za-z.'-]+(?:\s+[A-Z][A-Za-z.'-]+){0,3})\s*$", text)
    if only_match and "stage" not in only_match.group(1).lower():
        name = only_match.group(1).strip()
        if not _owner_matches(name, "", updated["owners"]):
            updated["owners"].append(name)
            changes.append(f"Owner filter: {name}")

    # Blank activity list.
    if re.search(r"\b(hide|drop|remove|without)\b[^.]*\bblank", lowered):
        updated["include_blank_activity"] = False
        changes.append("Blank-activity rows hidden")
    elif "blank" in lowered and re.search(r"\b(include|show|with)\b", lowered):
        updated["include_blank_activity"] = True
        changes.append("Blank-activity rows included")

    return updated, changes


# ---------------------------------------------------------------------------
# Report engine
# ---------------------------------------------------------------------------


def _prepare_row(
    row: Dict[str, str],
    contacts: Dict[str, Dict[str, Any]],
    filters: Dict[str, Any],
    activity_status: str,
    last_activity: Optional[date],
    as_of: date,
) -> Dict[str, Any]:
    name = _row_get(row, *OPP_NAME_COLS) or _row_get(row, *ACCOUNT_COLS) or "Untitled opportunity"
    account = _row_get(row, *ACCOUNT_COLS)
    stage = _row_get(row, *STAGE_COLS)
    owner = _row_get(row, *OWNER_COLS) or "Unassigned"
    owner_email = _row_get(row, *OWNER_EMAIL_COLS)
    opp_state = _norm_state(_row_get(row, *STATE_COLS))
    opp_id = _row_get(row, *OPP_ID_COLS)
    info = _contact_info(row)
    joined = contacts.get(_contact_key(row)) or {}
    contact_source = "inline"
    for field in ("contact_name", "contact_phone", "contact_mobile", "contact_email", "mailing_address", "contact_state"):
        if not info.get(field) and joined.get(field):
            info[field] = joined.get(field)
            contact_source = "contact_csv"
    if joined and not info.get("is_primary"):
        info["is_primary"] = bool(joined.get("is_primary"))

    flags: List[str] = []
    email = (info.get("contact_email") or "").strip()
    if email and _is_placeholder_email(email):
        flags.append("placeholder_email")
        email = ""
    elif not email:
        flags.append("missing_email")
    phone = _clean_phone(info.get("contact_phone") or "")
    opp_phone = _clean_phone(_row_get(row, *OPP_PHONE_COLS))
    phone_source = "contact"
    if not phone:
        if opp_phone:
            phone = opp_phone
            phone_source = "opportunity"
            flags.append("phone_from_opportunity")
        else:
            phone_source = ""
            flags.append("missing_phone")
    mobile = _clean_phone(info.get("contact_mobile") or "")
    address = (info.get("mailing_address") or "").strip()
    address_state = _state_from_address(address, info.get("contact_state") or "")
    if address_state and filters.get("states") and address_state not in filters["states"]:
        flags.append("address_out_of_state")
    if not address:
        flags.append("missing_address")
    if not info.get("contact_name"):
        flags.append("missing_contact")

    days_stale = (as_of - last_activity).days if last_activity else None
    return {
        "opportunity_id": opp_id,
        "name": name,
        "account": account,
        "stage": stage,
        "owner": owner,
        "owner_email": owner_email,
        "state": opp_state,
        "created_date": _iso_day(parse_date(_row_get(row, *CREATED_COLS))),
        "last_activity": _iso_day(last_activity),
        "last_modified": _iso_day(parse_date(_row_get(row, *LAST_MODIFIED_COLS))),
        "days_stale": days_stale,
        "activity_status": activity_status,
        "contact_name": info.get("contact_name") or "",
        "contact_title": "",
        "contact_phone": phone,
        "contact_mobile": mobile,
        "contact_email": email,
        "mailing_address": address,
        "address_state": address_state,
        "phone_source": phone_source,
        "primary_contact": bool(info.get("is_primary")),
        "contact_source": contact_source if joined else "inline",
        "flags": flags,
        "merged_opportunity_ids": [opp_id] if opp_id else [],
        "duplicate_count": 1,
    }


def _merge_duplicates(rows: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], int]:
    groups: Dict[str, List[Dict[str, Any]]] = {}
    order: List[str] = []
    for row in rows:
        key = _customer_key_from_row(row)
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(row)
    merged: List[Dict[str, Any]] = []
    merged_count = 0
    for key in order:
        group = groups[key]
        if len(group) == 1:
            merged.append(group[0])
            continue
        merged_count += len(group) - 1
        stale_rows = [r for r in group if r.get("activity_status") == "stale" and r.get("last_activity")]
        if stale_rows:
            keep = min(stale_rows, key=lambda r: (r.get("last_activity") or "", r.get("opportunity_id") or ""))
        else:
            keep = group[0]
        keep = dict(keep)
        flags = set(keep.get("flags") or [])
        ids = list(keep.get("merged_opportunity_ids") or [])
        for other in group:
            if other is keep:
                continue
            flags.update(other.get("flags") or [])
            for oid in other.get("merged_opportunity_ids") or []:
                if oid and oid not in ids:
                    ids.append(oid)
            # A real contact phone from a duplicate beats an opportunity fallback.
            if (
                other.get("contact_phone")
                and keep.get("phone_source") in ("", "opportunity")
                and other.get("phone_source") == "contact"
            ):
                keep["contact_phone"] = other["contact_phone"]
                keep["phone_source"] = "contact"
                flags.discard("phone_from_opportunity")
            for field in ("contact_name", "contact_phone", "contact_mobile", "contact_email", "mailing_address", "address_state", "contact_title"):
                if not keep.get(field) and other.get(field):
                    keep[field] = other.get(field)
                    if field == "contact_phone" and other.get("phone_source"):
                        keep["phone_source"] = other["phone_source"]
            if not keep.get("account") and other.get("account"):
                keep["account"] = other["account"]
        # A field supplied by a duplicate satisfies its "missing" flag.
        if keep.get("contact_name"):
            flags.discard("missing_contact")
        if keep.get("contact_email"):
            flags.discard("missing_email")
            flags.discard("placeholder_email")
        if keep.get("contact_phone"):
            flags.discard("missing_phone")
        if keep.get("mailing_address"):
            flags.discard("missing_address")
        flags.add("merged_duplicate")
        keep["flags"] = sorted(flags)
        keep["merged_opportunity_ids"] = ids
        keep["duplicate_count"] = len(group)
        merged.append(keep)
    return merged, merged_count


def _customer_key_from_row(row: Dict[str, Any]) -> str:
    source = row.get("account") or row.get("name") or ""
    key = _key(source)
    key = re.sub(r"\b(llc|inc|corp|corporation|co|company|ltd)\b", "", key)
    key = re.sub(r"\b(meters?|service|services|install|installation)\b", "", key)
    return re.sub(r"\s+", " ", key).strip() or _key(row.get("opportunity_id") or "")


def _per_rep_summary(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    by_owner: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        owner = row.get("owner") or "Unassigned"
        entry = by_owner.setdefault(owner, {
            "owner": owner,
            "stale_count": 0,
            "blank_count": 0,
            "total": 0,
            "oldest_last_activity": "",
            "flagged": {"placeholder_email": 0, "phone_from_opportunity": 0, "address_out_of_state": 0, "merged_duplicate": 0},
        })
        entry["total"] += 1
        if row.get("activity_status") == "blank":
            entry["blank_count"] += 1
        else:
            entry["stale_count"] += 1
        activity = row.get("last_activity") or ""
        if activity and (not entry["oldest_last_activity"] or activity < entry["oldest_last_activity"]):
            entry["oldest_last_activity"] = activity
        for flag in row.get("flags") or []:
            if flag in entry["flagged"]:
                entry["flagged"][flag] += 1
    return sorted(by_owner.values(), key=lambda r: _key(r["owner"]))


def build_stale_report(
    csv_text: str,
    filters: Optional[Dict[str, Any]] = None,
    contacts_csv: str = "",
    as_of: Any = None,
) -> Dict[str, Any]:
    """Build the read-only stale-pipeline report from a CSV export.

    Filtering order: open -> stage -> created -> state -> owner -> activity.
    Last Modified is carried for display only; it never decides staleness.
    """
    f = normalize_filters(filters)
    if as_of is not None:
        parsed_as_of = parse_date(as_of)
        if parsed_as_of:
            f["as_of"] = parsed_as_of.isoformat()
    as_of_date = parse_date(f["as_of"]) or datetime.now(timezone.utc).date()
    cutoff = as_of_date - timedelta(days=int(f["stale_days"]))
    created_after = parse_date(f.get("created_on_or_after")) if f.get("created_on_or_after") else None
    contacts = build_contact_index(contacts_csv)

    counters = {
        "total_rows": 0,
        "closed_rows": 0,
        "stage_excluded": 0,
        "created_excluded": 0,
        "state_excluded": 0,
        "owner_excluded": 0,
        "not_stale": 0,
        "unparsed_activity": 0,
        "missing_created": 0,
        "missing_owner": 0,
    }
    stale_rows: List[Dict[str, Any]] = []
    blank_rows: List[Dict[str, Any]] = []

    reader = csv.DictReader(io.StringIO((csv_text or "").strip()))
    for raw in reader:
        if not raw or not any((v or "").strip() for v in raw.values()):
            continue
        counters["total_rows"] += 1
        name = _row_get(raw, *OPP_NAME_COLS) or _row_get(raw, *ACCOUNT_COLS)
        stage = _row_get(raw, *STAGE_COLS)
        owner = _row_get(raw, *OWNER_COLS)
        owner_email = _row_get(raw, *OWNER_EMAIL_COLS)
        opp_state = _norm_state(_row_get(raw, *STATE_COLS))
        created = parse_date(_row_get(raw, *CREATED_COLS))

        if f.get("open_only") and _is_closed(raw, stage):
            counters["closed_rows"] += 1
            continue
        if not _stage_matches(stage, f["stages"]):
            counters["stage_excluded"] += 1
            continue
        if created_after:
            if not created:
                counters["missing_created"] += 1
                continue
            if created < created_after:
                counters["created_excluded"] += 1
                continue
        if f.get("states"):
            if not opp_state:
                counters["state_excluded"] += 1
                continue
            if opp_state not in f["states"]:
                counters["state_excluded"] += 1
                continue
        if f.get("owners") and not _owner_matches(owner, owner_email, f["owners"]):
            counters["owner_excluded"] += 1
            continue
        if f.get("exclude_owners") and _owner_matches(owner, owner_email, f["exclude_owners"]):
            counters["owner_excluded"] += 1
            continue

        activity_raw = _row_get(raw, *LAST_ACTIVITY_COLS)
        activity = parse_date(activity_raw)
        if not activity_raw:
            activity_status = "blank"
        elif activity is None:
            counters["unparsed_activity"] += 1
            activity_status = "blank"
        elif activity <= cutoff:
            activity_status = "stale"
        else:
            counters["not_stale"] += 1
            continue

        prepared = _prepare_row(raw, contacts, f, activity_status, activity, as_of_date)
        if activity_status == "blank":
            if f.get("include_blank_activity", True):
                if not (prepared.get("owner") and prepared.get("owner") != "Unassigned"):
                    counters["missing_owner"] += 1
                blank_rows.append(prepared)
        else:
            if not (prepared.get("owner") and prepared.get("owner") != "Unassigned"):
                counters["missing_owner"] += 1
            stale_rows.append(prepared)

    stale_rows, merged_stale = _merge_duplicates(stale_rows)
    blank_rows, merged_blank = _merge_duplicates(blank_rows)

    stale_rows.sort(key=lambda r: (_key(r.get("owner")), r.get("last_activity") or "9999-12-31", _key(r.get("name"))))
    blank_rows.sort(key=lambda r: (_key(r.get("owner")), _key(r.get("name"))))

    all_rows = stale_rows + blank_rows
    per_rep = _per_rep_summary(all_rows)
    flag_counts: Dict[str, int] = {}
    for row in all_rows:
        for flag in row.get("flags") or []:
            flag_counts[flag] = flag_counts.get(flag, 0) + 1

    warnings: List[str] = [
        "Stale is measured by Last Activity, not Last Modified. Last Modified is displayed but ignored for filtering.",
        "Salesforce has no reliable team field; the owner roster (with exclusions) is the team filter.",
    ]
    if blank_rows:
        warnings.append(f"{len(blank_rows)} row(s) have blank Last Activity and are listed separately, after the stale list.")
    header_probe = next(csv.reader(io.StringIO((csv_text or "").strip())), [])
    header_keys = {str(h).strip().lower() for h in header_probe}
    contact_fields_present = any(
        key in header_keys
        for cols in (CONTACT_NAME_COLS, CONTACT_PHONE_COLS, CONTACT_MOBILE_COLS, CONTACT_EMAIL_COLS, CONTACT_ADDRESS_COLS)
        for key in (c.lower() for c in cols)
    )
    if not contacts and not contact_fields_present:
        warnings.append("No primary-contact columns or Contact Roles CSV were found; rows keep opportunity-only fields.")
    if counters.get("missing_created"):
        warnings.append(f"{counters['missing_created']} row(s) had no Created Date and were excluded by the created-on-or-after filter.")
    if counters.get("unparsed_activity"):
        warnings.append(f"{counters['unparsed_activity']} row(s) had an unreadable Last Activity value and are treated as blank activity.")

    return {
        "read_only": True,
        "crm_writes": 0,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "filters": f,
        "stale_cutoff": cutoff.isoformat(),
        "as_of": as_of_date.isoformat(),
        "summary": {
            "total_rows_in_csv": counters["total_rows"],
            "stale_count": len(stale_rows),
            "blank_activity_count": len(blank_rows),
            "reps": len(per_rep),
            "duplicates_merged": merged_stale + merged_blank,
            "stale_rows_after_merge": len(stale_rows),
            "blank_rows_after_merge": len(blank_rows),
            "excluded": {
                "closed": counters["closed_rows"],
                "stage": counters["stage_excluded"],
                "created": counters["created_excluded"],
                "state": counters["state_excluded"],
                "owner": counters["owner_excluded"],
                "not_stale": counters["not_stale"],
                "missing_created": counters["missing_created"],
            },
            "flags": dict(sorted(flag_counts.items())),
        },
        "per_rep": per_rep,
        "rows": stale_rows,
        "blank_activity": blank_rows,
        "warnings": warnings,
    }


def report_rows_for_rep(report: Dict[str, Any], rep: str = "") -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Return (stale, blank) rows, optionally narrowed to one owner."""
    rows = list(report.get("rows") or [])
    blank = list(report.get("blank_activity") or [])
    if rep:
        key = _key(rep)
        rows = [r for r in rows if _key(r.get("owner")) == key]
        blank = [r for r in blank if _key(r.get("owner")) == key]
    return rows, blank


EXPORT_COLUMNS = [
    ("Owner", "owner"),
    ("Opportunity ID", "opportunity_id"),
    ("Opportunity", "name"),
    ("Account", "account"),
    ("Stage", "stage"),
    ("State", "state"),
    ("Created Date", "created_date"),
    ("Last Activity", "last_activity"),
    ("Days Stale", "days_stale"),
    ("Activity Status", "activity_status"),
    ("Contact", "contact_name"),
    ("Contact Phone", "contact_phone"),
    ("Contact Mobile", "contact_mobile"),
    ("Contact Email", "contact_email"),
    ("Mailing Address", "mailing_address"),
    ("Phone Source", "phone_source"),
    ("Flags", "flags"),
    ("Merged Opportunity IDs", "merged_opportunity_ids"),
]


def _export_cell(row: Dict[str, Any], field: str) -> Any:
    value = row.get(field, "")
    if field == "flags":
        return ", ".join(value or [])
    if field == "merged_opportunity_ids":
        return ", ".join(value or [])
    if field == "days_stale":
        return "" if value is None else value
    if field == "activity_status" and value == "blank":
        return "blank activity"
    return "" if value is None else value


def export_rows(report: Dict[str, Any], rep: str = "") -> List[List[Any]]:
    stale, blank = report_rows_for_rep(report, rep)
    return [[_export_cell(row, field) for _, field in EXPORT_COLUMNS] for row in stale + blank]


# ---------------------------------------------------------------------------
# XLSX writer (no third-party dependencies)
# ---------------------------------------------------------------------------


def _xml_escape(value: Any) -> str:
    text = str(value if value is not None else "")
    text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    text = text.replace('"', "&quot;")
    # XML 1.0 forbids most control characters.
    return "".join(ch for ch in text if ch in "\t\n\r" or ord(ch) >= 32)


def _sheet_name(name: str, used: set) -> str:
    cleaned = re.sub(r"[\[\]:*?/\\]", " ", str(name or "Sheet"))
    cleaned = re.sub(r"\s+", " ", cleaned).strip()[:31] or "Sheet"
    base = cleaned
    n = 2
    while cleaned.lower() in used:
        suffix = f" ({n})"
        cleaned = base[: max(1, 31 - len(suffix))] + suffix
        n += 1
    used.add(cleaned.lower())
    return cleaned


def _col_letter(index: int) -> str:
    letters = ""
    while index > 0:
        index, rem = divmod(index - 1, 26)
        letters = chr(65 + rem) + letters
    return letters or "A"


def _xlsx_sheet_xml(rows: List[List[Any]]) -> str:
    out = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">',
        f'<dimension ref="A1:{_col_letter(max(1, len(EXPORT_COLUMNS)))}{max(1, len(rows) + 1)}"/>',
        '<sheetViews><sheetView workbookViewId="0"><pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/></sheetView></sheetViews>',
        '<sheetFormatPr defaultRowHeight="15"/>',
        '<cols>',
    ]
    for idx, (label, _) in enumerate(EXPORT_COLUMNS, start=1):
        width = 26 if label in ("Mailing Address", "Flags", "Merged Opportunity IDs") else 18
        out.append(f'<col min="{idx}" max="{idx}" width="{width}" customWidth="1"/>')
    out.append("</cols><sheetData>")
    header = [label for label, _ in EXPORT_COLUMNS]
    all_rows = [header] + rows
    for r_idx, row in enumerate(all_rows, start=1):
        out.append(f'<row r="{r_idx}">')
        for c_idx, value in enumerate(row, start=1):
            ref = f"{_col_letter(c_idx)}{r_idx}"
            style = ' s="1"' if r_idx == 1 else ""
            out.append(f'<c r="{ref}" t="inlineStr"{style}><is><t xml:space="preserve">{_xml_escape(value)}</t></is></c>')
        out.append("</row>")
    out.append("</sheetData></worksheet>")
    return "".join(out)


def report_to_xlsx(report: Dict[str, Any], rep: str = "") -> bytes:
    """Real .xlsx (zip + OOXML) with an "All by rep" tab and one tab per rep."""
    used: set = set()
    sheets: List[Tuple[str, List[List[Any]]]] = []
    reps = [_per_rep_summary((report.get("rows") or []) + (report.get("blank_activity") or []))]
    if rep:
        sheets.append((_sheet_name(rep, used), export_rows(report, rep)))
    else:
        sheets.append(("All by rep", export_rows(report, "")))
        summaries = reps[0] if reps else []
        for entry in summaries:
            if not entry.get("owner"):
                continue
            sheets.append((_sheet_name(entry["owner"], used), export_rows(report, entry["owner"])))
        summary_rows: List[List[Any]] = [
            ["Owner", "Stale", "Blank activity", "Total", "Oldest Last Activity"],
        ]
        for entry in summaries:
            summary_rows.append([
                entry.get("owner", ""),
                entry.get("stale_count", 0),
                entry.get("blank_count", 0),
                entry.get("total", 0),
                entry.get("oldest_last_activity", ""),
            ])
        sheets.append((_sheet_name("Summary", used), summary_rows))

    content_types = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">',
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>',
        '<Default Extension="xml" ContentType="application/xml"/>',
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>',
        '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>',
    ]
    for idx in range(1, len(sheets) + 1):
        content_types.append(
            f'<Override PartName="/xl/worksheets/sheet{idx}.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        )
    content_types.append("</Types>")

    workbook = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">',
        '<sheets>',
    ]
    for idx, (name, _rows) in enumerate(sheets, start=1):
        workbook.append(f'<sheet name="{_xml_escape(name)}" sheetId="{idx}" r:id="rId{idx}"/>')
    workbook.append("</sheets></workbook>")

    rels = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">',
    ]
    for idx in range(1, len(sheets) + 1):
        rels.append(
            f'<Relationship Id="rId{idx}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet{idx}.xml"/>'
        )
    rels.append(
        f'<Relationship Id="rId{len(sheets) + 1}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
    )
    rels.append("</Relationships>")

    styles = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<fonts count="2"><font><sz val="11"/><name val="Calibri"/></font>'
        '<font><b/><sz val="11"/><name val="Calibri"/></font></fonts>'
        '<fills count="2"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill></fills>'
        '<borders count="1"><border/></borders>'
        '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
        '<cellXfs count="2"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
        '<xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1"/></cellXfs>'
        '</styleSheet>'
    )

    root_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
        '</Relationships>'
    )

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", "".join(content_types))
        zf.writestr("_rels/.rels", root_rels)
        zf.writestr("xl/workbook.xml", "".join(workbook))
        zf.writestr("xl/_rels/workbook.xml.rels", "".join(rels))
        zf.writestr("xl/styles.xml", styles)
        for idx, (_name, rows) in enumerate(sheets, start=1):
            zf.writestr(f"xl/worksheets/sheet{idx}.xml", _xlsx_sheet_xml(rows))
    return buffer.getvalue()


# ---------------------------------------------------------------------------
# PDF writer (simple, dependency-free, text-based and testable)
# ---------------------------------------------------------------------------


def _pdf_escape(value: Any) -> str:
    text = str(value if value is not None else "")
    text = text.encode("latin-1", "replace").decode("latin-1")
    text = text.replace("\\", r"\\").replace("(", r"\(").replace(")", r"\)")
    return text.replace("\r", " ").replace("\n", " ")


def _pdf_wrap(text: Any, width: int = 112) -> List[str]:
    words = str(text or "").split()
    if not words:
        return [""]
    lines: List[str] = []
    current = ""
    for word in words:
        if len(current) + len(word) + 1 <= width:
            current = (current + " " + word).strip()
        else:
            if current:
                lines.append(current)
            current = word[:width]
    if current:
        lines.append(current)
    return lines or [""]


def _pdf_page(lines: List[Tuple[str, int, str]]) -> str:
    """lines = [(text, font_size, font)]; returns a content stream."""
    out = ["BT"]
    y = 752
    for text, size, font in lines:
        if y < 42:
            break
        out.append(f"/{font} {size} Tf")
        out.append(f"1 0 0 1 48 {y} Tm")
        out.append(f"({_pdf_escape(text)}) Tj")
        y -= max(size + 4, 12)
    out.append("ET")
    return "\n".join(out)


def _paginate(lines: List[Tuple[str, int, str]]) -> List[List[Tuple[str, int, str]]]:
    pages: List[List[Tuple[str, int, str]]] = []
    current: List[Tuple[str, int, str]] = []
    y = 752
    for item in lines:
        text, size, _font = item
        height = max(size + 4, 12)
        if y - height < 42:
            pages.append(current)
            current = []
            y = 752
        current.append(item)
        y -= height
    if current or not pages:
        pages.append(current)
    return pages


def report_to_pdf(report: Dict[str, Any], rep: str = "") -> bytes:
    """Dependency-free PDF: summary page, then one section per rep."""
    summary = report.get("summary") or {}
    filters = report.get("filters") or {}
    stale, blank = report_rows_for_rep(report, rep)
    lines: List[Tuple[str, int, str]] = [
        ("Handl OS — Stale pipeline report", 16, "F2"),
        (f"Generated {str(report.get('generated_at') or '')[:19]} UTC · read-only · no CRM writes", 8, "F1"),
        (f"As of {report.get('as_of', '')} · stale cutoff {report.get('stale_cutoff', '')}", 9, "F1"),
        ("Filters: " + "; ".join([
            "stages " + ", ".join(filters.get("stages") or []),
            f"stale {filters.get('stale_days', '')}d",
            "created on/after " + (filters.get("created_on_or_after") or "any"),
            "states " + "/".join(filters.get("states") or []),
            "owners " + ("all" if not filters.get("owners") else ", ".join(filters.get("owners") or [])),
            "excluded " + ("none" if not filters.get("exclude_owners") else ", ".join(filters.get("exclude_owners") or [])),
        ]), 8, "F1"),
        (f"Stale: {len(stale)} · Blank activity: {len(blank)} · Reps: {summary.get('reps', 0)} · Duplicates merged: {summary.get('duplicates_merged', 0)}", 10, "F2"),
        ("", 8, "F1"),
        ("Per-rep summary", 11, "F2"),
    ]
    per_rep = [e for e in (report.get("per_rep") or []) if not rep or _key(e.get("owner")) == _key(rep)]
    for entry in per_rep:
        lines.append((
            f"{entry.get('owner', '')}: {entry.get('stale_count', 0)} stale, {entry.get('blank_count', 0)} blank, oldest {entry.get('oldest_last_activity') or '—'}",
            8, "F1",
        ))
    lines.append(("", 8, "F1"))
    lines.append(("Stale rows — sorted by owner, then Last Activity oldest first; blank-activity rows last", 10, "F2"))
    for row in stale + blank:
        if rep and _key(row.get("owner")) != _key(rep):
            continue
        activity = row.get("last_activity") or "blank activity"
        parts = [
            f"{row.get('owner', '')} | {row.get('name', '')} | {row.get('stage', '')}",
            f"last activity {activity} ({row.get('days_stale') if row.get('days_stale') is not None else '—'}d)",
            f"contact {row.get('contact_name') or '—'} · {row.get('contact_phone') or '—'} · {row.get('contact_email') or '—'}",
            f"{row.get('mailing_address') or '—'}",
        ]
        if row.get("flags"):
            parts.append("flags: " + ", ".join(row.get("flags") or []))
        wrapped = _pdf_wrap(" · ".join(parts), 118)
        for idx, line in enumerate(wrapped):
            lines.append((line, 8 if idx else 8, "F1"))
        lines.append(("", 7, "F1"))

    pages = _paginate(lines)
    objects: List[Optional[str]] = [None]

    def reserve() -> int:
        objects.append(None)
        return len(objects) - 1

    catalog_id = reserve()
    pages_id = reserve()
    font1_id = reserve()
    font2_id = reserve()
    page_ids: List[Tuple[int, int]] = []
    streams: List[str] = []
    for page_lines in pages:
        page_id = reserve()
        content_id = reserve()
        page_ids.append((page_id, content_id))
        streams.append(_pdf_page(page_lines))

    objects[catalog_id] = f"<< /Type /Catalog /Pages {pages_id} 0 R >>"
    objects[pages_id] = (
        f"<< /Type /Pages /Kids [{' '.join(str(pid) + ' 0 R' for pid, _ in page_ids)}] /Count {len(page_ids)} >>"
    )
    objects[font1_id] = "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>"
    objects[font2_id] = "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>"
    for (page_id, content_id), stream in zip(page_ids, streams):
        objects[page_id] = (
            f"<< /Type /Page /Parent {pages_id} 0 R /MediaBox [0 0 612 792] "
            f"/Resources << /Font << /F1 {font1_id} 0 R /F2 {font2_id} 0 R >> >> "
            f"/Contents {content_id} 0 R >>"
        )
        data = stream.encode("latin-1", "replace")
        objects[content_id] = f"<< /Length {len(data)} >>\nstream\n{stream}\nendstream"

    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets: List[int] = [0]
    for idx in range(1, len(objects)):
        offsets.append(len(out))
        out.extend(f"{idx} 0 obj\n{objects[idx]}\nendobj\n".encode("latin-1", "replace"))
    xref_offset = len(out)
    out.extend(f"xref\n0 {len(objects)}\n0000000000 65535 f \n".encode("latin-1"))
    for offset in offsets[1:]:
        out.extend(f"{offset:010d} 00000 n \n".encode("latin-1"))
    out.extend(
        f"trailer\n<< /Size {len(objects)} /Root {catalog_id} 0 R >>\nstartxref\n{xref_offset}\n%%EOF\n".encode("latin-1")
    )
    return bytes(out)


# ---------------------------------------------------------------------------
# Relay answer (voice: "What is stuck / stale?")
# ---------------------------------------------------------------------------


def relay_stale_answer(report: Optional[Dict[str, Any]]) -> str:
    if not report:
        return (
            "No stale pipeline report yet. Open Mission → Stale pipeline report, paste or upload "
            "your Salesforce opportunity CSV (Last Activity column required), then ask again."
        )
    summary = report.get("summary") or {}
    per_rep = report.get("per_rep") or []
    reps = len(per_rep)
    oldest = ""
    for entry in per_rep:
        value = entry.get("oldest_last_activity") or ""
        if value and (not oldest or value < oldest):
            oldest = value
    return (
        f"Stale pipeline: {summary.get('stale_count', 0)} stale opportunity(s) across {reps} rep(s); "
        f"{summary.get('blank_activity_count', 0)} with blank Last Activity listed separately."
        + (f" Oldest activity {oldest}." if oldest else "")
        + " Report is read-only and exportable as .xlsx or PDF."
    )


# ---------------------------------------------------------------------------
# Presets store
# ---------------------------------------------------------------------------


class StalePipelineStore:
    """Per-tenant saved filter presets. Built-in presets are always available."""

    def __init__(self, db_path: str = "") -> None:
        self.db_path = Path(db_path) if db_path else data_dir() / "handl.db"
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.execute(
            """CREATE TABLE IF NOT EXISTS stale_pipeline_presets (
                id TEXT PRIMARY KEY, tenant_id TEXT, name TEXT, filters TEXT, created_at TEXT)"""
        )
        self._conn.commit()

    def list_presets(self, tenant_id: str) -> List[Dict[str, Any]]:
        tid = (tenant_id or "").strip().lower()
        rows = self._conn.execute(
            "SELECT id, tenant_id, name, filters, created_at FROM stale_pipeline_presets WHERE tenant_id = ? ORDER BY created_at",
            (tid,),
        ).fetchall()
        presets = [json.loads(json.dumps(p)) for p in DEFAULT_PRESETS]
        for row in rows:
            try:
                filters = json.loads(row[3]) if row[3] else {}
            except (TypeError, ValueError, json.JSONDecodeError):
                filters = {}
            presets.append({
                "id": row[0],
                "name": row[2] or "Saved preset",
                "filters": filters,
                "builtin": False,
                "created_at": row[4] or "",
            })
        return presets

    def get_preset(self, tenant_id: str, preset_id: str) -> Optional[Dict[str, Any]]:
        wanted = (preset_id or "").strip()
        if not wanted:
            return None
        for preset in self.list_presets(tenant_id):
            if preset.get("id") == wanted:
                return preset
        return None

    def save_preset(self, tenant_id: str, name: str, filters: Dict[str, Any]) -> Dict[str, Any]:
        tid = (tenant_id or "").strip().lower()
        if not tid:
            raise ValueError("INVALID_TENANT")
        clean_name = " ".join(str(name or "").split())[:80] or "Saved stale preset"
        norm = normalize_filters(filters)
        preset_id = "preset_" + str(uuid.uuid4())[:8]
        created_at = datetime.now(timezone.utc).isoformat()
        self._conn.execute(
            "INSERT INTO stale_pipeline_presets (id, tenant_id, name, filters, created_at) VALUES (?, ?, ?, ?, ?)",
            (preset_id, tid, clean_name, json.dumps(norm), created_at),
        )
        self._conn.commit()
        return {"id": preset_id, "name": clean_name, "filters": norm, "builtin": False, "created_at": created_at}

    def delete_preset(self, tenant_id: str, preset_id: str) -> bool:
        tid = (tenant_id or "").strip().lower()
        cur = self._conn.execute(
            "DELETE FROM stale_pipeline_presets WHERE tenant_id = ? AND id = ?",
            (tid, (preset_id or "").strip()),
        )
        self._conn.commit()
        return cur.rowcount == 1
