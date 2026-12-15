"""OAuth2 provider catalog + authorization-code client (no API keys for users)."""

import base64
import hashlib
import json
import os
import secrets
import sqlite3

import db as dbmod
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from auth_store import data_dir
from token_seal import seal, unseal

USER_AGENT = "HandlOS/1.0"


@dataclass
class OAuthProvider:
    id: str
    name: str
    category: str
    authorize_url: str
    token_url: str
    scopes: str
    client_id_env: str = ""
    client_secret_env: str = ""
    redirect_path: str = "/oauth/callback"


# Broad catalog: CRMs, mail, FSM, proposals, finance, messaging.
OAUTH_PROVIDERS: List[OAuthProvider] = [
    OAuthProvider("salesforce", "Salesforce", "CRM", "https://login.salesforce.com/services/oauth2/authorize", "https://login.salesforce.com/services/oauth2/token", "api refresh_token"),
    OAuthProvider("hubspot", "HubSpot", "CRM", "https://app.hubspot.com/oauth/authorize", "https://api.hubspot.com/oauth/v1/token", "crm.objects.contacts.read crm.objects.deals.read"),
    OAuthProvider("google", "Google / Gmail", "Email", "https://accounts.google.com/o/oauth2/v2/auth", "https://oauth2.googleapis.com/token", "openid email https://www.googleapis.com/auth/gmail.readonly"),
    OAuthProvider("microsoft", "Microsoft / Outlook", "Email", "https://login.microsoftonline.com/common/oauth2/v2.0/authorize", "https://login.microsoftonline.com/common/oauth2/v2.0/token", "openid email offline_access Mail.Read"),
    OAuthProvider("zoho", "Zoho CRM / Mail", "CRM", "https://accounts.zoho.com/oauth/v2/auth", "https://accounts.zoho.com/oauth/v2/token", "ZohoCRM.modules.ALL,ZohoMail.accounts.READ"),
    OAuthProvider("pipedrive", "Pipedrive", "CRM", "https://oauth.pipedrive.com/oauth/authorize", "https://oauth.pipedrive.com/oauth/token", "deals:read contacts:read"),
    OAuthProvider("close", "Close", "CRM", "https://api.close.com/oauth2/authorize/", "https://api.close.com/oauth2/token/", "lead_read contact_read opportunity_read"),
    OAuthProvider("freshsales", "Freshsales", "CRM", "https://auth.freshworks.com/oauth/authorize", "https://api.freshworks.com/crm/sales/api/oauth/token", "crm.contacts.read crm.deals.read"),
    OAuthProvider("copper", "Copper", "CRM", "https://app.copper.com/oauth/authorize", "https://api.copper.com/oauth/token", "user.person.read user.opportunity.read"),
    OAuthProvider("insightly", "Insightly", "CRM", "https://api.insightly.com/oauth/authorize", "https://api.insightly.com/oauth/token", "read"),
    OAuthProvider("servicetitan", "ServiceTitan", "Home Services FSM", "https://auth-integration.servicetitan.io/connect/authorize", "https://auth-integration.servicetitan.io/connect/token", "jobs.read customers.read"),
    OAuthProvider("jobnimbus", "JobNimbus", "Roofing CRM", "https://app.jobnimbus.com/oauth2/authorize", "https://app.jobnimbus.com/oauth2/token", "read"),
    OAuthProvider("quickbooks", "QuickBooks", "Finance", "https://appcenter.intuit.com/connect/oauth2", "https://oauth.platform.intuit.com/v2/oauth2/token", "com.intuit.quickbooks.accounting"),
    OAuthProvider("xero", "Xero", "Finance", "https://login.xero.com/identity/connect/authorize", "https://identity.xero.com/connect/token", "offline_access accounting.transactions.read"),
    OAuthProvider("stripe", "Stripe", "Finance", "https://connect.stripe.com/oauth/authorize", "https://connect.stripe.com/oauth/token", "read_write"),
    OAuthProvider("mailchimp", "Mailchimp", "Marketing", "https://login.mailchimp.com/oauth2/authorize", "https://login.mailchimp.com/oauth2/token", ""),
    OAuthProvider("activecampaign", "ActiveCampaign", "Marketing", "https://www.activecampaign.com/api.php/oauth/authorize", "https://www.activecampaign.com/api.php/oauth/token", ""),
    OAuthProvider("slack", "Slack", "Messaging", "https://slack.com/oauth/v2/authorize", "https://slack.com/api/oauth.v2.access", "channels:history channels:read"),
    OAuthProvider("zendesk", "Zendesk", "Support", "https://SUBDOMAIN.zendesk.com/oauth/authorizations/new", "https://SUBDOMAIN.zendesk.com/oauth/tokens", "read"),
    OAuthProvider("intercom", "Intercom", "Support", "https://app.intercom.com/oauth", "https://api.intercom.io/auth/oauth/token", ""),
    OAuthProvider("notion", "Notion", "Docs", "https://api.notion.com/v1/oauth/authorize", "https://api.notion.com/v1/oauth/token", ""),
    OAuthProvider("airtable", "Airtable", "Docs", "https://airtable.com/oauth2/v1/authorize", "https://airtable.com/oauth2/v1/token", "data.records:read"),
    OAuthProvider("dropbox", "Dropbox", "Files", "https://www.dropbox.com/oauth2/authorize", "https://api.dropboxapi.com/oauth2/token", "files.content.read"),
    OAuthProvider("asana", "Asana", "Projects", "https://app.asana.com/-/oauth_authorize", "https://app.asana.com/-/oauth_token", "default"),
]

PROVIDER_BY_ID = {p.id: p for p in OAUTH_PROVIDERS}

# Identity (sign-in) OAuth: Google / Microsoft. Separate from data-connector scopes.
LOGIN_PROVIDER_IDS = ("google", "microsoft")
LOGIN_SCOPES = {
    "google": "openid email profile",
    "microsoft": "openid email profile",
}
IDENTITY_URLS = {
    "google": "https://openidconnect.googleapis.com/v1/userinfo",
    "microsoft": "https://graph.microsoft.com/oidc/userinfo",
}


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def new_pkce() -> Dict[str, str]:
    verifier = _b64url(secrets.token_bytes(32))
    challenge = _b64url(hashlib.sha256(verifier.encode("ascii")).digest())
    return {"verifier": verifier, "challenge": challenge, "method": "S256"}


@dataclass
class OAuthToken:
    provider: str
    tenant_id: str
    access_token: str
    refresh_token: str = ""
    expires_at: float = 0.0
    scope: str = ""
    status: str = "connected"
    raw: Dict[str, Any] = field(default_factory=dict)


class OAuthStore:
    """Per-tenant OAuth tokens + provider app credentials (client id/secret)."""

    def __init__(self, db_path: str = "") -> None:
        path = db_path or str(data_dir() / "handl.db")
        self._conn = dbmod.connection(path)
        self.db_path = Path(path)
        self._conn.execute(
            """CREATE TABLE IF NOT EXISTS oauth_tokens (
                provider TEXT, tenant_id TEXT, access_token TEXT, refresh_token TEXT,
                expires_at REAL, scope TEXT, status TEXT, raw TEXT,
                PRIMARY KEY (provider, tenant_id))"""
        )
        self._conn.execute(
            """CREATE TABLE IF NOT EXISTS oauth_apps (
                provider TEXT PRIMARY KEY, client_id TEXT, client_secret TEXT)"""
        )
        self._conn.commit()
        dbmod.ensure_schema(str(self.db_path))
        self._pending: Dict[str, Dict[str, str]] = {}

    def set_app_credentials(self, provider: str, client_id: str, client_secret: str = "") -> None:
        self._conn.execute(
            "INSERT OR REPLACE INTO oauth_apps (provider, client_id, client_secret) VALUES (?, ?, ?)",
            (provider, client_id, seal(client_secret) if client_secret else ""),
        )
        self._conn.commit()

    def get_app_credentials(self, provider: str) -> Dict[str, str]:
        env = PROVIDER_BY_ID.get(provider)
        cid = os.environ.get(env.client_id_env, "") if env and env.client_id_env else ""
        csec = os.environ.get(env.client_secret_env, "") if env and env.client_secret_env else ""
        if not cid:
            key = provider.upper().replace("-", "_")
            for prefix in ("HANDL_OAUTH_", "HANDL_"):
                cid = os.environ.get(f"{prefix}{key}_CLIENT_ID", "")
                if cid:
                    csec = os.environ.get(f"{prefix}{key}_CLIENT_SECRET", csec)
                    break
        row = self._conn.execute(
            "SELECT client_id, client_secret FROM oauth_apps WHERE provider = ?", (provider,)
        ).fetchone()
        if row and row[0]:
            stored_secret = unseal(row[1]) if row[1] else ""
            return {"client_id": row[0], "client_secret": stored_secret or csec}
        return {"client_id": cid, "client_secret": csec}

    def save_pending(self, state: str, payload: Dict[str, str]) -> None:
        self._pending[state] = payload
        try:
            dbmod.save_oauth_pending(str(self.db_path), state, payload)
        except Exception:
            pass

    def pop_pending(self, state: str) -> Optional[Dict[str, str]]:
        """Single-use: always consume both the in-memory and SQLite copy."""
        got = self._pending.pop(state, None)
        try:
            stored = dbmod.pop_oauth_pending(str(self.db_path), state)
        except Exception:
            stored = None
        return got if got is not None else stored

    def upsert_token(self, tok: OAuthToken) -> None:
        self._conn.execute(
            """INSERT OR REPLACE INTO oauth_tokens
            (provider, tenant_id, access_token, refresh_token, expires_at, scope, status, raw)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                tok.provider,
                tok.tenant_id.strip().lower(),
                seal(tok.access_token),
                seal(tok.refresh_token),
                tok.expires_at,
                tok.scope,
                tok.status,
                seal(json.dumps(tok.raw or {})),
            ),
        )
        self._conn.commit()

    def get_token(self, provider: str, tenant_id: str) -> Optional[OAuthToken]:
        row = self._conn.execute(
            "SELECT provider, tenant_id, access_token, refresh_token, expires_at, scope, status, raw FROM oauth_tokens WHERE provider = ? AND tenant_id = ?",
            (provider, tenant_id.strip().lower()),
        ).fetchone()
        if not row:
            return None
        try:
            raw = json.loads(unseal(row[7]) or "{}")
        except (json.JSONDecodeError, ValueError):
            raw = {}
        return OAuthToken(
            row[0], row[1], unseal(row[2]), unseal(row[3]), row[4] or 0.0, row[5] or "", row[6] or "connected", raw
        )

    def list_tokens(self, tenant_id: str) -> List[OAuthToken]:
        rows = self._conn.execute(
            "SELECT provider, tenant_id, access_token, refresh_token, expires_at, scope, status, raw FROM oauth_tokens WHERE tenant_id = ?",
            (tenant_id.strip().lower(),),
        ).fetchall()
        out = []
        for row in rows:
            try:
                raw = json.loads(unseal(row[7]) or "{}")
            except (json.JSONDecodeError, ValueError):
                raw = {}
            out.append(
                OAuthToken(row[0], row[1], unseal(row[2]), unseal(row[3]), row[4] or 0.0, row[5] or "", row[6] or "connected", raw)
            )
        return out

    def disconnect(self, provider: str, tenant_id: str) -> bool:
        cur = self._conn.execute(
            "DELETE FROM oauth_tokens WHERE provider = ? AND tenant_id = ?",
            (provider, tenant_id.strip().lower()),
        )
        self._conn.commit()
        return cur.rowcount > 0


def build_authorize_url(provider: OAuthProvider, client_id: str, redirect_uri: str, state: str, pkce: Dict[str, str]) -> str:
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "scope": provider.scopes,
        "state": state,
        "code_challenge": pkce["challenge"],
        "code_challenge_method": pkce["method"],
    }
    if provider.id == "google":
        params["access_type"] = "offline"
        params["prompt"] = "consent"
    if provider.id == "microsoft":
        params["prompt"] = "select_account"
    return provider.authorize_url + "?" + urllib.parse.urlencode(params)


def build_login_authorize_url(provider_id: str, client_id: str, redirect_uri: str, state: str, pkce: Dict[str, str]) -> str:
    """Authorize URL for OAuth LOGIN (identity scopes, PKCE S256)."""
    prov = PROVIDER_BY_ID.get(provider_id)
    if not prov:
        raise ValueError("unknown_provider")
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "scope": LOGIN_SCOPES.get(provider_id, "openid email profile"),
        "state": state,
        "code_challenge": pkce["challenge"],
        "code_challenge_method": pkce["method"],
    }
    if provider_id in ("google", "microsoft"):
        params["prompt"] = "select_account"
    return prov.authorize_url + "?" + urllib.parse.urlencode(params)


def fetch_identity(provider_id: str, access_token: str) -> Dict[str, Any]:
    """Resolve the signed-in identity from the provider.

    Returns {email, email_verified, subject}. Never logs or returns tokens.
    """
    url = IDENTITY_URLS.get(provider_id or "")
    if not url or not access_token:
        return {}
    req = urllib.request.Request(
        url,
        headers={"Authorization": f"Bearer {access_token}", "User-Agent": USER_AGENT},
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if not isinstance(data, dict):
        return {}
    verified = data.get("email_verified")
    if isinstance(verified, str):
        verified = verified.strip().lower() in ("true", "1", "yes")
    return {
        "email": (data.get("email") or "").strip().lower(),
        "email_verified": bool(verified),
        "subject": (data.get("sub") or data.get("id") or "").strip()[:255],
    }


def exchange_code(provider: OAuthProvider, client_id: str, client_secret: str, code: str, redirect_uri: str, verifier: str) -> Dict[str, Any]:
    data = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "client_id": client_id,
    }
    if verifier:
        data["code_verifier"] = verifier
    if client_secret:
        data["client_secret"] = client_secret
    req = urllib.request.Request(
        provider.token_url,
        data=urllib.parse.urlencode(data).encode("ascii"),
        headers={"Content-Type": "application/x-www-form-urlencoded", "User-Agent": USER_AGENT},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def refresh_token(provider: OAuthProvider, client_id: str, client_secret: str, refresh: str) -> Dict[str, Any]:
    data = {
        "grant_type": "refresh_token",
        "refresh_token": refresh,
        "client_id": client_id,
    }
    if client_secret:
        data["client_secret"] = client_secret
    req = urllib.request.Request(
        provider.token_url,
        data=urllib.parse.urlencode(data).encode("ascii"),
        headers={"Content-Type": "application/x-www-form-urlencoded", "User-Agent": USER_AGENT},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"refresh_failed:{exc.code}") from exc
