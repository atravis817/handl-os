"""Read-only Salesforce / HubSpot sync into the pipeline CSV rows.

Opportunities are pulled through the OAuth tokens stored by oauth_client
(list_tokens/get_token), refreshed automatically on 401, and mapped into the
same CSV column names the stale_pipeline / triage alias layer consumes, so
build_stale_report() and triage_pipeline_csv() run unchanged on synced data.

The module never writes to a CRM. Sync cursors are stored per org so an
incremental run only asks for records modified since the previous sync.
"""

from __future__ import annotations

import csv
import io
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import date as _date
from typing import Any, Callable, Dict, List, Optional, Tuple

import db as dbmod
import oauth_client
from oauth_client import OAuthToken, OAuthStore, PROVIDER_BY_ID

USER_AGENT = "HandlOS-CRMSync/1.0"
SFDC_API = "v59.0"
HUBSPOT_API = "https://api.hubspot.com"

# Canonical CSV header — a superset of the stale_pipeline / triage aliases.
CSV_COLUMNS = (
    "Opportunity ID",
    "Opportunity Name",
    "Account Name",
    "Stage",
    "Days in Stage",
    "Track C",
    "Open Cases",
    "Opportunity Owner",
    "Owner Email",
    "Created Date",
    "Last Activity",
    "Last Modified",
    "Billing State",
    "Opportunity Phone",
    "Primary Contact",
    "Primary",
    "Contact Phone",
    "Contact Mobile",
    "Contact Email",
    "Mailing Address",
    "Contact Mailing State",
)

SFDC_OPPORTUNITY_SOQL = (
    "SELECT Id, Name, StageName, Amount, LastActivityDate, CreatedDate, "
    "LastModifiedDate, LastStageChangeDate, SystemModstamp, Owner.Name, Owner.Email, "
    "Account.Name, Account.BillingState, Account.Phone "
    "FROM Opportunity WHERE IsClosed = false"
)
SFDC_CONTACT_ROLE_SOQL = (
    "SELECT OpportunityId, IsPrimary, Contact.Name, Contact.Phone, "
    "Contact.MobilePhone, Contact.Email, Contact.MailingStreet, "
    "Contact.MailingCity, Contact.MailingState, Contact.MailingPostalCode "
    "FROM OpportunityContactRole WHERE Opportunity.IsClosed = false"
)
HUBSPOT_DEAL_PROPS = (
    "dealname,dealstage,pipeline,amount,createdate,hs_lastmodifieddate,"
    "hs_last_sales_activity_date,notes_last_contacted,hubspot_owner_id"
)
HUBSPOT_CONTACT_PROPS = (
    "firstname,lastname,email,phone,mobilephone,address,city,state,zip,company"
)


class SyncError(Exception):
    """Sync failed with a machine-readable code (never leaks tokens)."""

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message or code

    def to_dict(self) -> Dict[str, str]:
        return {"error": self.code, "message": self.message}


@dataclass
class SyncOutcome:
    ok: bool
    provider: str
    rows: int = 0
    csv_text: str = ""
    cursor: str = ""
    error: str = ""
    message: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "provider": self.provider,
            "rows": self.rows,
            "cursor": self.cursor,
            "error": self.error,
            "message": self.message,
        }


# ---------------------------------------------------------------------------
# Transport (injectable for tests)
# ---------------------------------------------------------------------------

HttpTransport = Callable[..., Tuple[int, Dict[str, str], bytes]]


def default_http(
    method: str,
    url: str,
    headers: Optional[Dict[str, str]] = None,
    body: Optional[bytes] = None,
    timeout: int = 30,
) -> Tuple[int, Dict[str, str], bytes]:
    req = urllib.request.Request(url, data=body, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers or {}), exc.read()


# ---------------------------------------------------------------------------
# Sync cursors (per org + provider)
# ---------------------------------------------------------------------------


class SyncCursorStore:
    """Last successful sync point per (tenant, provider)."""

    def __init__(self, db_path: str = "") -> None:
        self.db_path = db_path
        self._conn = dbmod.connection(db_path)
        self._conn.execute(
            """CREATE TABLE IF NOT EXISTS crm_sync_cursors (
                tenant_id TEXT NOT NULL,
                provider TEXT NOT NULL,
                cursor TEXT NOT NULL DEFAULT '',
                last_sync_at REAL NOT NULL DEFAULT 0,
                last_status TEXT NOT NULL DEFAULT '',
                last_error TEXT NOT NULL DEFAULT '',
                rows_synced INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (tenant_id, provider))"""
        )
        self._conn.commit()

    def get(self, tenant_id: str, provider: str) -> Dict[str, Any]:
        row = self._conn.execute(
            "SELECT cursor, last_sync_at, last_status, last_error, rows_synced "
            "FROM crm_sync_cursors WHERE tenant_id = ? AND provider = ?",
            (tenant_id, provider),
        ).fetchone()
        if not row:
            return {"cursor": "", "last_sync_at": 0.0, "last_status": "", "last_error": "", "rows_synced": 0}
        return {
            "cursor": row[0] or "",
            "last_sync_at": row[1] or 0.0,
            "last_status": row[2] or "",
            "last_error": row[3] or "",
            "rows_synced": int(row[4] or 0),
        }

    def save(
        self,
        tenant_id: str,
        provider: str,
        cursor: str,
        *,
        status: str = "ok",
        error: str = "",
        rows_synced: int = 0,
        now: Optional[float] = None,
    ) -> None:
        self._conn.execute(
            """INSERT OR REPLACE INTO crm_sync_cursors
            (tenant_id, provider, cursor, last_sync_at, last_status, last_error, rows_synced)
            VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (tenant_id, provider, cursor, float(now if now is not None else time.time()), status, error, int(rows_synced)),
        )
        self._conn.commit()

    def list_all(self) -> List[Dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT tenant_id, provider, cursor, last_sync_at, last_status, last_error, rows_synced "
            "FROM crm_sync_cursors ORDER BY tenant_id, provider"
        ).fetchall()
        return [
            {
                "tenant_id": r[0],
                "provider": r[1],
                "cursor": r[2] or "",
                "last_sync_at": r[3] or 0.0,
                "last_status": r[4] or "",
                "last_error": r[5] or "",
                "rows_synced": int(r[6] or 0),
            }
            for r in rows
        ]


# ---------------------------------------------------------------------------
# Row mapping (into the CSV alias layer's canonical columns)
# ---------------------------------------------------------------------------


def _sfdc_date(value: Any) -> str:
    """Keep the date portion of a Salesforce ISO timestamp; blank stays blank."""
    text = str(value or "").strip()
    return text.split("T", 1)[0] if "T" in text else text


def _hubspot_date(value: Any) -> str:
    """HubSpot dates are epoch-millis strings or ISO; normalize to YYYY-MM-DD."""
    text = str(value or "").strip()
    if not text:
        return ""
    if text.isdigit():
        try:
            return time.strftime("%Y-%m-%d", time.gmtime(int(text) / 1000.0))
        except (ValueError, OSError):
            return ""
    return text.split("T", 1)[0] if "T" in text else text


def _days_since(day_text: str, as_of: str = "") -> str:
    """Whole days between a YYYY-MM-DD date and as_of (default today, UTC). Blank if unknown."""
    day_text = (day_text or "").strip()[:10]
    if not day_text:
        return ""
    end = (as_of or "").strip()[:10] or time.strftime("%Y-%m-%d", time.gmtime())
    try:
        days = (_date.fromisoformat(end) - _date.fromisoformat(day_text)).days
    except ValueError:
        return ""
    return str(max(0, days))


def rows_to_csv(rows: List[Dict[str, str]]) -> str:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=list(CSV_COLUMNS), extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        writer.writerow({col: (row.get(col) or "") for col in CSV_COLUMNS})
    return buf.getvalue()


def _sfdc_get(record: Dict[str, Any], path: str) -> str:
    """Follow dotted relationship paths like Account.Name / Owner.Email."""
    cur: Any = record
    for part in path.split("."):
        if not isinstance(cur, dict):
            return ""
        cur = cur.get(part)
    return "" if cur is None else (cur if isinstance(cur, str) else str(cur))


def map_salesforce_opportunities(
    records: List[Dict[str, Any]],
    roles_by_opp: Optional[Dict[str, List[Dict[str, Any]]]] = None,
    as_of: str = "",
) -> List[Dict[str, str]]:
    """Map SOQL Opportunity records (+ OpportunityContactRole) to CSV rows."""
    roles_by_opp = roles_by_opp or {}
    rows: List[Dict[str, str]] = []
    for rec in records or []:
        opp_id = str(rec.get("Id") or "")
        if not opp_id:
            continue
        role_rows = roles_by_opp.get(opp_id) or []
        primary = next((r for r in role_rows if str(r.get("IsPrimary")).lower() == "true"), role_rows[0] if role_rows else {})
        contact = primary.get("Contact") if isinstance(primary.get("Contact"), dict) else {}
        street = str(contact.get("MailingStreet") or "").strip()
        city = str(contact.get("MailingCity") or "").strip()
        zipc = str(contact.get("MailingPostalCode") or "").strip()
        address = ", ".join(p for p in (street, city, zipc) if p)
        # Stage age: time since the last stage change; created date when never changed.
        stage_entered = _sfdc_date(rec.get("LastStageChangeDate")) or _sfdc_date(rec.get("CreatedDate"))
        rows.append(
            {
                "Opportunity ID": opp_id,
                "Opportunity Name": str(rec.get("Name") or ""),
                "Account Name": _sfdc_get(rec, "Account.Name"),
                "Stage": str(rec.get("StageName") or ""),
                "Days in Stage": _days_since(stage_entered, as_of),
                "Track C": "",
                "Open Cases": "",
                "Opportunity Owner": _sfdc_get(rec, "Owner.Name") or "Unassigned",
                "Owner Email": _sfdc_get(rec, "Owner.Email"),
                "Created Date": _sfdc_date(rec.get("CreatedDate")),
                "Last Activity": _sfdc_date(rec.get("LastActivityDate")),
                "Last Modified": _sfdc_date(rec.get("LastModifiedDate")),
                "Billing State": _sfdc_get(rec, "Account.BillingState"),
                "Opportunity Phone": _sfdc_get(rec, "Account.Phone"),
                "Primary Contact": str(contact.get("Name") or ""),
                "Primary": "True" if str(primary.get("IsPrimary")).lower() == "true" else ("False" if primary else ""),
                "Contact Phone": str(contact.get("Phone") or ""),
                "Contact Mobile": str(contact.get("MobilePhone") or ""),
                "Contact Email": str(contact.get("Email") or ""),
                "Mailing Address": address,
                "Contact Mailing State": str(contact.get("MailingState") or ""),
            }
        )
    return rows


def map_hubspot_deals(
    deals: List[Dict[str, Any]],
    contacts_by_id: Optional[Dict[str, Dict[str, Any]]] = None,
    stage_names: Optional[Dict[str, str]] = None,
) -> List[Dict[str, str]]:
    """Map CRM v3 deal objects (+ associated contacts) to the same CSV rows."""
    contacts_by_id = contacts_by_id or {}
    stage_names = stage_names or {}
    rows: List[Dict[str, str]] = []
    for deal in deals or []:
        deal_id = str(deal.get("id") or "")
        if not deal_id:
            continue
        props = deal.get("properties") or {}
        assoc = (((deal.get("associations") or {}).get("contacts") or {}).get("results")) or []
        contact: Dict[str, Any] = {}
        if assoc:
            cid = str(assoc[0].get("id") or "")
            contact = (contacts_by_id.get(cid) or {}).get("properties") or {}
        first = str(contact.get("firstname") or "").strip()
        last = str(contact.get("lastname") or "").strip()
        name = " ".join(p for p in (first, last) if p)
        stage_id = str(props.get("dealstage") or "")
        street = str(contact.get("address") or "").strip()
        city = str(contact.get("city") or "").strip()
        zipc = str(contact.get("zip") or "").strip()
        address = ", ".join(p for p in (street, city, zipc) if p)
        last_activity = (
            props.get("hs_last_sales_activity_date")
            or props.get("notes_last_contacted")
            or props.get("hs_lastmodifieddate")
            or ""
        )
        rows.append(
            {
                "Opportunity ID": deal_id,
                "Opportunity Name": str(props.get("dealname") or ""),
                "Account Name": str(contact.get("company") or ""),
                "Stage": stage_names.get(stage_id) or stage_id,
                "Days in Stage": str(props.get("hs_time_in_current_stage") or props.get("days_in_stage") or ""),
                "Track C": "",
                "Open Cases": "",
                "Opportunity Owner": str(props.get("hubspot_owner_id") or "Unassigned"),
                "Owner Email": "",
                "Created Date": _hubspot_date(props.get("createdate")),
                "Last Activity": _hubspot_date(last_activity),
                "Last Modified": _hubspot_date(props.get("hs_lastmodifieddate")),
                "Billing State": str(contact.get("state") or ""),
                "Opportunity Phone": "",
                "Primary Contact": name,
                "Primary": "True" if assoc else "",
                "Contact Phone": str(contact.get("phone") or ""),
                "Contact Mobile": str(contact.get("mobilephone") or ""),
                "Contact Email": str(contact.get("email") or ""),
                "Mailing Address": address,
                "Contact Mailing State": str(contact.get("state") or ""),
            }
        )
    return rows


# ---------------------------------------------------------------------------
# Salesforce fetch (read-only SOQL over the REST API)
# ---------------------------------------------------------------------------


def fetch_salesforce_records(
    instance_url: str,
    access_token: str,
    soql: str,
    http: Optional[HttpTransport] = None,
) -> List[Dict[str, Any]]:
    """Run a SOQL query, following nextRecordsUrl until done."""
    http = http or default_http
    base = (instance_url or "").rstrip("/")
    if not base:
        raise SyncError("instance_url_missing", "Salesforce token has no instance URL.")
    url = f"{base}/services/data/{SFDC_API}/query?q={urllib.parse.quote(soql)}"
    out: List[Dict[str, Any]] = []
    for _ in range(50):  # hard cap on pagination hops
        status, _headers, body = http("GET", url, {"Authorization": f"Bearer {access_token}", "User-Agent": USER_AGENT})
        if status == 401:
            raise SyncError("unauthorized", "Salesforce rejected the access token.")
        if status != 200:
            raise SyncError(f"http_{status}", f"Salesforce query failed ({status}).")
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SyncError("bad_response", "Salesforce returned invalid JSON.") from exc
        out.extend(payload.get("records") or [])
        next_url = payload.get("nextRecordsUrl") or ""
        if payload.get("done") or not next_url:
            return out
        url = next_url if next_url.startswith("http") else base + next_url
    return out


def _index_roles(role_records: List[Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
    by_opp: Dict[str, List[Dict[str, Any]]] = {}
    for rec in role_records or []:
        opp_id = str(rec.get("OpportunityId") or "")
        if opp_id:
            by_opp.setdefault(opp_id, []).append(rec)
    return by_opp


# ---------------------------------------------------------------------------
# HubSpot fetch (CRM v3, read-only)
# ---------------------------------------------------------------------------


def _hubspot_json(
    http: HttpTransport,
    method: str,
    url: str,
    token: str,
    payload: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    headers = {"Authorization": f"Bearer {token}", "User-Agent": USER_AGENT}
    body = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(payload).encode("utf-8")
    status, _headers, raw = http(method, url, headers, body)
    if status == 401:
        raise SyncError("unauthorized", "HubSpot rejected the access token.")
    if status != 200:
        raise SyncError(f"http_{status}", f"HubSpot request failed ({status}).")
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SyncError("bad_response", "HubSpot returned invalid JSON.") from exc
    return parsed if isinstance(parsed, dict) else {}


def fetch_hubspot_deals(
    access_token: str,
    cursor: str = "",
    http: Optional[HttpTransport] = None,
    base_url: str = HUBSPOT_API,
) -> List[Dict[str, Any]]:
    """List deals (with contact associations), paging with `after`."""
    http = http or default_http
    base = (base_url or HUBSPOT_API).rstrip("/")
    out: List[Dict[str, Any]] = []
    after = "0"
    while True:
        params = {
            "limit": "100",
            "after": after,
            "properties": HUBSPOT_DEAL_PROPS,
            "associations": "contacts",
        }
        url = f"{base}/crm/v3/objects/deals?{urllib.parse.urlencode(params)}"
        payload = _hubspot_json(http, "GET", url, access_token)
        out.extend(payload.get("results") or [])
        paging = payload.get("paging") or {}
        after = str(((paging.get("next") or {}).get("after")) or "")
        if not after:
            break
    return out


def fetch_hubspot_contacts(
    access_token: str,
    contact_ids: List[str],
    http: Optional[HttpTransport] = None,
    base_url: str = HUBSPOT_API,
) -> Dict[str, Dict[str, Any]]:
    """Read the associated contacts by id (read-only GETs)."""
    http = http or default_http
    base = (base_url or HUBSPOT_API).rstrip("/")
    found: Dict[str, Dict[str, Any]] = {}
    for cid in contact_ids[:200]:
        url = f"{base}/crm/v3/objects/contacts/{urllib.parse.quote(str(cid))}?properties={HUBSPOT_CONTACT_PROPS}"
        try:
            payload = _hubspot_json(http, "GET", url, access_token)
        except SyncError:
            continue
        if payload.get("id"):
            found[str(payload["id"])] = payload
    return found


def hubspot_stage_labels(
    access_token: str,
    http: Optional[HttpTransport] = None,
    base_url: str = HUBSPOT_API,
) -> Dict[str, str]:
    """Map dealstage ids to human labels via the pipelines API (best effort)."""
    http = http or default_http
    base = (base_url or HUBSPOT_API).rstrip("/")
    labels: Dict[str, str] = {}
    try:
        payload = _hubspot_json(http, "GET", f"{base}/crm/v3/pipelines/deals", access_token)
    except SyncError:
        return labels
    for pipeline in payload.get("results") or []:
        for stage in pipeline.get("stages") or []:
            sid = str(stage.get("id") or "")
            if sid:
                labels[sid] = str(stage.get("label") or sid)
    return labels


def hubspot_contact_ids(deals: List[Dict[str, Any]]) -> List[str]:
    ids: List[str] = []
    for deal in deals or []:
        results = (((deal.get("associations") or {}).get("contacts") or {}).get("results")) or []
        for rel in results:
            cid = str(rel.get("id") or "")
            if cid and cid not in ids:
                ids.append(cid)
    return ids


# ---------------------------------------------------------------------------
# Token refresh + orchestration
# ---------------------------------------------------------------------------


RefreshFn = Callable[..., Dict[str, Any]]


def _refresh_token(
    token_store: OAuthStore,
    token: OAuthToken,
    refresh_fn: Optional[RefreshFn] = None,
) -> OAuthToken:
    """Refresh a Salesforce/HubSpot token and persist the new one."""
    provider = PROVIDER_BY_ID.get(token.provider)
    if provider is None or not token.refresh_token:
        raise SyncError("not_connected", f"No refresh token stored for {token.provider}.")
    creds = token_store.get_app_credentials(token.provider)
    client_id = creds.get("client_id") or ""
    if not client_id:
        raise SyncError("oauth_app_missing", f"No OAuth app configured for {token.provider}.")
    fn = refresh_fn or oauth_client.refresh_token
    try:
        data = fn(provider, client_id, creds.get("client_secret") or "", token.refresh_token)
    except Exception as exc:  # noqa: BLE001 - normalize any transport failure
        raise SyncError("refresh_failed", f"Could not refresh the {token.provider} token.") from exc
    access = str(data.get("access_token") or "")
    if not access:
        raise SyncError("refresh_failed", f"{token.provider} refresh returned no access token.")
    updated = OAuthToken(
        token.provider,
        token.tenant_id,
        access,
        str(data.get("refresh_token") or token.refresh_token),
        float(time.time()) + float(data.get("expires_in") or 0),
        str(data.get("scope") or token.scope),
        "connected",
        dict(token.raw or {}),
    )
    token_store.upsert_token(updated)
    return updated


def _authorized_get(
    http: HttpTransport,
    token_store: OAuthStore,
    token: OAuthToken,
    fetch: Callable[[str], Any],
    refresh_fn: Optional[RefreshFn] = None,
) -> Any:
    """Run a fetcher with the access token; on 401 refresh once and retry."""
    try:
        return fetch(token.access_token)
    except SyncError as exc:
        if exc.code != "unauthorized":
            raise
    token = _refresh_token(token_store, token, refresh_fn)
    return fetch(token.access_token)


def sync_provider(
    provider: str,
    tenant_id: str,
    *,
    token_store: OAuthStore,
    cursor_store: Optional[SyncCursorStore] = None,
    http: Optional[HttpTransport] = None,
    refresh_fn: Optional[RefreshFn] = None,
    hubspot_base: str = HUBSPOT_API,
    now: Optional[float] = None,
) -> SyncOutcome:
    """Read-only sync for one org + provider; returns mapped CSV rows."""
    provider = (provider or "").strip().lower()
    if provider not in ("salesforce", "hubspot"):
        return SyncOutcome(False, provider, error="unsupported_provider", message="Only Salesforce and HubSpot sync today.")
    tenant_id = (tenant_id or "").strip().lower()
    if not tenant_id:
        return SyncOutcome(False, provider, error="tenant_required", message="Sign in to sync.")
    http = http or default_http
    cursor_store = cursor_store or SyncCursorStore(str(getattr(token_store, "db_path", "") or ""))
    cursor_state = cursor_store.get(tenant_id, provider)
    token = token_store.get_token(provider, tenant_id)
    if token is None or token.status != "connected":
        return SyncOutcome(False, provider, error="not_connected", message=f"Connect {provider.title()} on Tech Stack & Vault first.")
    try:
        if provider == "salesforce":
            cursor = cursor_state.get("cursor") or ""
            soql = SFDC_OPPORTUNITY_SOQL + (f" AND SystemModstamp > {cursor}" if cursor else "")

            def _fetch(access: str) -> Tuple[List[Dict[str, Any]], Dict[str, List[Dict[str, Any]]]]:
                instance = str((token.raw or {}).get("instance_url") or "")
                opps = fetch_salesforce_records(instance, access, soql, http)
                roles = _index_roles(fetch_salesforce_records(instance, access, SFDC_CONTACT_ROLE_SOQL, http))
                return opps, roles

            opps, roles = _authorized_get(http, token_store, token, _fetch, refresh_fn)
            rows = map_salesforce_opportunities(opps, roles)
        else:
            def _fetch(access: str) -> Tuple[List[Dict[str, Any]], Dict[str, Dict[str, Any]], Dict[str, str]]:
                deals = fetch_hubspot_deals(access, cursor_state.get("cursor") or "", http, base_url=hubspot_base)
                contacts = fetch_hubspot_contacts(access, hubspot_contact_ids(deals), http, base_url=hubspot_base)
                stages = hubspot_stage_labels(access, http, base_url=hubspot_base)
                return deals, contacts, stages

            deals, contacts, stages = _authorized_get(http, token_store, token, _fetch, refresh_fn)
            rows = map_hubspot_deals(deals, contacts, stages)

        new_cursor = _next_cursor(provider, rows, cursor_state.get("cursor") or "", now)
        cursor_store.save(tenant_id, provider, new_cursor, status="ok", rows_synced=len(rows), now=now)
        return SyncOutcome(True, provider, rows=len(rows), csv_text=rows_to_csv(rows), cursor=new_cursor)
    except SyncError as exc:
        cursor_store.save(
            tenant_id, provider, cursor_state.get("cursor") or "", status="error", error=exc.code, now=now
        )
        return SyncOutcome(False, provider, error=exc.code, message=exc.message)


def _next_cursor(provider: str, rows: List[Dict[str, str]], previous: str, now: Optional[float]) -> str:
    """Monotonic cursor: max modified date seen, else keep previous, else now."""
    best = previous
    for row in rows:
        stamp = row.get("Last Modified") or row.get("Last Activity") or ""
        if stamp and stamp > best:
            best = stamp
    if not best:
        best = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now if now is not None else time.time()))
    return best
