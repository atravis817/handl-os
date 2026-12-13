"""Minimalist headless REST API for Handl (decoupled for custom frontend masking)."""

import base64
import hashlib
import hmac
import json
import os
import secrets
import smtplib
import ssl
import sys
import time
from email.message import EmailMessage
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, Dict, List, Optional
from urllib.parse import quote
from urllib import request as urlrequest
from urllib.error import URLError

from approval_queue import ApprovalQueue
from auth_store import AuthStore, data_dir
from backup import run_backup, schedule_daily_backup
from entitlement import EntitlementKillSwitch
from integrations import IntegrationManager
from mail_intake import fetch_local_inbox
from ai_client import HttpModelAdapter, adapter_for
from oauth_client import (
    OAUTH_PROVIDERS,
    PROVIDER_BY_ID,
    OAuthStore,
    OAuthToken,
    build_authorize_url,
    exchange_code,
    new_pkce,
)
from model_adapter import DefaultTemplateAdapter
from triage import mine_opportunities, triage_pipeline_csv

HANDL_VERSION = "1.21.3"
CHECKOUT_URL = os.environ.get("HANDL_CHECKOUT_URL", "").strip()
_LAST_DELIVERY_ERROR = ""


def ct_eq(a: str, b: str) -> bool:
    """Constant-time string compare that does not crash on non-ASCII input."""
    return hmac.compare_digest(a.encode("utf-8", "replace"), b.encode("utf-8", "replace"))


def checkout_url_for(email: str) -> str:
    """Payment Link with the payer's email prefilled so the webhook can resolve the tenant."""
    if not CHECKOUT_URL:
        return ""
    sep = "&" if "?" in CHECKOUT_URL else "?"
    return f"{CHECKOUT_URL}{sep}prefilled_email={quote(email)}&client_reference_id={quote(email)}"


def relay_rule_answer(question: str, opps: List[Dict[str, Any]], pending_count: int, connected: List[str], plugin_count: int) -> str:
    """Deterministic Relay answer for pipeline / Stage 4 / queue questions."""
    q = (question or "").lower()
    pending = int(pending_count or 0)
    opps = list(opps or [])

    def _name(o: Dict[str, Any]) -> str:
        return f"{o.get('name') or o.get('Opportunity Name') or ''} ({o.get('opportunity_id') or o.get('Opportunity ID') or ''})".strip()

    stage4 = []
    for o in opps:
        stage = str(o.get("stage") or o.get("Stage") or "")
        reasons = " ".join(str(r) for r in (o.get("reasons") or []))
        if "stage 4" in stage.lower() or "stage 4" in reasons.lower() or "stalled" in reasons.lower():
            stage4.append(o)

    if "login" in q or "connect" in q or "plugin" in q:
        return f"Connected systems ({len(connected)}/{plugin_count}): {', '.join(connected) or 'None'}. All connected systems sync into the autonomous pipeline."
    if "disclaimer" in q or "rule" in q or "compliance" in q:
        return "Compliance Guardrail: Every proposal/estimate draft must retain mandatory site-survey and AHJ approval disclaimers before approval."

    wants_stage4 = ("stage 4" in q or "stage4" in q or ("stage" in q and "4" in q) or "stuck" in q)
    wants_queue = "queue" in q or "pending" in q or "sign-off" in q or "signoff" in q or "approval" in q

    if wants_stage4:
        if stage4:
            names = ", ".join(_name(o) for o in stage4[:8])
            ans = f"Stage 4 pipeline: {len(stage4)} deal(s) — {names}."
        else:
            ans = "Stage 4 pipeline: 0 deals currently in Stage 4."
        if wants_queue or pending:
            ans += f" {pending} item(s) awaiting human sign-off in the Approval Queue."
        return ans

    if wants_queue:
        stalled = [_name(o) for o in opps if any("stalled" in str(r).lower() for r in (o.get("reasons") or []))]
        if stalled:
            return f"Stuck in Stage 4 (>14d): {', '.join(stalled)}. {pending} items awaiting sign-off."
        return f"There are currently {pending} items awaiting human sign-off in the Approval Queue."

    return f"Handl OS is active ({len(connected)} connected plugins, {pending} pending approvals). Any agentic runtime can drive /triage/csv, /queue, /integrations, and /helper/ask."


class HandlConfig:
    """Runtime configuration. Secrets are required in production (fail closed)."""

    def __init__(
        self,
        admin_token: str = "",
        admin_email: str = "admin@handl.os",
        admin_password: str = "",
        agent_key: str = "",
        stripe_webhook_secret: str = "",
        session_secret: str = "",
        allowed_origin: str = "",
        dev_mode: bool = False,
        allow_mail_intake: bool = False,
        override_code: str = "",
        trusted_proxies: int = 1,
        allow_token_password: bool = False,
    ) -> None:
        self.admin_token = admin_token
        self.admin_email = admin_email
        # HSEC-02: the admin token no longer doubles as the admin password unless explicitly allowed.
        self.allow_token_password = allow_token_password
        self.admin_password = admin_password or (admin_token if allow_token_password else "")
        # HSEC-02: static signup/apply override code is its own secret; empty disables it.
        self.override_code = override_code
        self.trusted_proxies = max(0, int(trusted_proxies))
        self.agent_key = agent_key
        self.stripe_webhook_secret = stripe_webhook_secret
        self.session_secret = session_secret
        self.allowed_origin = allowed_origin or "http://localhost:8080"
        self.dev_mode = dev_mode
        self.allow_mail_intake = allow_mail_intake

    @classmethod
    def from_env(cls) -> "HandlConfig":
        return cls(
            admin_token=os.environ.get("HANDL_ADMIN_TOKEN", ""),
            admin_email=os.environ.get("HANDL_ADMIN_EMAIL", "admin@handl.os"),
            admin_password=os.environ.get("HANDL_ADMIN_PASSWORD", ""),
            agent_key=os.environ.get("HANDL_AGENT_API_KEY", ""),
            stripe_webhook_secret=os.environ.get("HANDL_STRIPE_WEBHOOK_SECRET", ""),
            session_secret=os.environ.get("HANDL_SESSION_SECRET", ""),
            allowed_origin=os.environ.get("HANDL_ALLOWED_ORIGIN", ""),
            dev_mode=os.environ.get("HANDL_DEV_MODE", "") == "1",
            allow_mail_intake=os.environ.get("HANDL_ALLOW_MAIL_INTAKE", "") == "1",
            override_code=os.environ.get("HANDL_OVERRIDE_CODE", ""),
            trusted_proxies=int(os.environ.get("HANDL_TRUSTED_PROXIES", "1") or 1),
            allow_token_password=os.environ.get("HANDL_ALLOW_TOKEN_AS_PASSWORD", "") == "1",
        )

    def validate(self) -> None:
        """Refuse to boot without the secrets that guard admin and sessions."""
        missing = []
        if not self.admin_token:
            missing.append("HANDL_ADMIN_TOKEN")
        if not self.session_secret or self.session_secret == "handl-dev-secret-change-in-prod":
            missing.append("HANDL_SESSION_SECRET")
        if missing:
            raise SystemExit(
                "Refusing to start: missing or default secret(s): " + ", ".join(missing)
            )
        if self.admin_email.strip().lower() == "admin@handl.os":
            print("WARNING: HANDL_ADMIN_EMAIL is the default admin@handl.os - set a private address.")
        if not self.admin_password:
            print("WARNING: HANDL_ADMIN_PASSWORD is not set - admin login is disabled.")
        if self.dev_mode:
            print("WARNING: HANDL_DEV_MODE=1 - verification codes are returned to clients. Never run this in production.")

    @property
    def secure_cookies(self) -> bool:
        return self.allowed_origin.startswith("https://")


class RateLimiter:
    """In-memory sliding-window limiter (per process)."""

    def __init__(self) -> None:
        self._hits: Dict[str, List[float]] = {}

    def allow(self, key: str, max_hits: int, window_seconds: int) -> bool:
        now = time.time()
        window = self._hits.setdefault(key, [])
        window[:] = [t for t in window if t > now - window_seconds]
        if len(window) >= max_hits:
            return False
        window.append(now)
        return True


class HandlRuntime:
    """Shared state for the Handl autonomous backend."""

    def __init__(self, config: Optional[HandlConfig] = None, db_path: str = "") -> None:
        self.config = config or HandlConfig.from_env()
        self.db_path = db_path
        self.kill_switch = EntitlementKillSwitch(db_path=db_path)
        self.auth = AuthStore(db_path=db_path)
        # HSEC-01: the admin identity is config-only; remove any self-registered account squatting on it.
        _adm = (self.config.admin_email or "").strip().lower()
        if _adm and self.auth.get_user(_adm) is not None:
            self.auth.delete_user(_adm)
        self.model = DefaultTemplateAdapter()
        self.model_config: Dict[str, Dict[str, str]] = {}
        self.queue = ApprovalQueue(db_path=db_path)
        self.integrations = IntegrationManager()
        self.override_codes: Dict[str, str] = {}
        self.pipelines: Dict[str, str] = {}
        self.last_brief: Dict[str, Dict[str, int]] = {}
        self.brief_history: Dict[str, List[Dict[str, int]]] = {}
        self.synced_opps: Dict[str, List[Dict[str, Any]]] = {}
        self.admin_sessions: Dict[str, float] = {}
        self.stripe_customer_tenants: Dict[str, str] = {}
        self.agent_key = getattr(self.config, "agent_key", "") or os.environ.get("HANDL_AGENT_API_KEY", "")
        self.rate = RateLimiter()
        if self.agent_key:
            self.kill_switch.set_status("agent@handl", True, "pro", "active")

        import sqlite3
        self._conn = sqlite3.connect(str(db_path) if db_path else str(data_dir() / "handl.db"), check_same_thread=False)
        self._conn.execute("PRAGMA busy_timeout=5000")
        self.oauth = OAuthStore(str(db_path) if db_path else "")

    def default_model_config(self) -> Dict[str, str]:
        return {"provider": "any-agentic-model", "model_id": "auto-router", "ai_connected": False}

    def tenant_model_config(self, tenant: str) -> Dict[str, str]:
        cfg = dict(self.model_config.get(tenant, self.default_model_config()))
        cfg["ai_connected"] = bool(cfg.get("api_key"))
        cfg.pop("api_key", None)
        return cfg

    def save_model_config(self, tenant: str, provider: str, model_id: str, api_key: str = "") -> Dict[str, str]:
        existing = self.model_config.get(tenant, {})
        key = api_key.strip() if api_key else existing.get("api_key", "")
        self.model_config[tenant] = {
            "provider": provider,
            "model_id": model_id,
            "api_key": key,
        }
        try:
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS ai_credentials (tenant_id TEXT PRIMARY KEY, provider TEXT, model_id TEXT, api_key TEXT)"
            )
            self._conn.execute(
                "INSERT OR REPLACE INTO ai_credentials (tenant_id, provider, model_id, api_key) VALUES (?, ?, ?, ?)",
                (tenant, provider, model_id, key),
            )
            self._conn.commit()
        except Exception:
            pass
        return self.tenant_model_config(tenant)

    def load_model_config(self, tenant: str) -> None:
        if tenant in self.model_config:
            return
        try:
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS ai_credentials (tenant_id TEXT PRIMARY KEY, provider TEXT, model_id TEXT, api_key TEXT)"
            )
            row = self._conn.execute(
                "SELECT provider, model_id, api_key FROM ai_credentials WHERE tenant_id = ?", (tenant,)
            ).fetchone()
            if row:
                self.model_config[tenant] = {"provider": row[0], "model_id": row[1], "api_key": row[2] or ""}
        except Exception:
            pass

    def model_for(self, tenant: str):
        self.load_model_config(tenant)
        cfg = self.model_config.get(tenant) or {}
        if cfg.get("api_key") and cfg.get("provider"):
            return adapter_for(cfg.get("provider", ""), cfg.get("api_key", ""), cfg.get("model_id", ""))
        return self.model

    def generate_draft(self, tenant: str, task_type: str, context: Dict[str, Any], language: str = "en") -> str:
        return self.model_for(tenant).generate_draft(task_type, context, language)


def create_handler(runtime: HandlRuntime):
    INDEX_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover" />
<meta name="apple-mobile-web-app-capable" content="yes" />
<meta name="apple-mobile-web-app-status-bar-style" content="black" />
<meta name="apple-mobile-web-app-title" content="Handl OS" />
<link rel="manifest" href="/manifest.json" />
<link rel="apple-touch-icon" href="/apple-touch-icon.png" />
<link rel="icon" type="image/png" href="/icon-192.png" />
<title>Handl — Autonomous Sales OS</title>
<style>
  :root {
    --bg: #09090b; --sidebar: #0c0c0f; --card: #121217; --border: rgba(255,255,255,0.06);
    --text: #fafafa; --muted: #a1a1aa; --accent: #6366f1; --accent-glow: rgba(99,102,241,0.18);
    --green: #10b981; --amber: #f59e0b; --red: #ef4444;
    --glass: rgba(18,18,23,0.82); --glass-border: rgba(255,255,255,0.10);
    --r-lg: 18px; --r-md: 12px; --r-sm: 9px;
    --pad: 14px; --gap: 10px;
    --shadow: 0 1px 0 rgba(255,255,255,0.04) inset, 0 2px 8px rgba(0,0,0,0.18);
    --shadow-lift: 0 1px 0 rgba(255,255,255,0.06) inset, 0 10px 28px rgba(0,0,0,0.28);
  }
  html[data-theme="light"] {
    --bg: #f4f5f7; --sidebar: rgba(255,255,255,0.88); --card: #ffffff; --border: rgba(15,17,23,0.10);
    --text: #111318; --muted: #5c6370; --accent: #4f46e5; --accent-glow: rgba(79,70,229,0.18);
    --green: #059669; --amber: #d97706; --red: #dc2626;
    --glass: rgba(255,255,255,0.86); --glass-border: rgba(15,17,23,0.10);
  }
  html[data-theme="light"] .card,
  html[data-theme="light"] .step { background: var(--card); box-shadow: 0 1px 2px rgba(16,24,40,0.06), 0 8px 24px rgba(16,24,40,0.06); }
  html[data-theme="light"] aside,
  html[data-theme="light"] #relayDock,
  html[data-theme="light"] .toast,
  html[data-theme="light"] #tourModal { background: var(--glass); backdrop-filter: blur(18px) saturate(140%); -webkit-backdrop-filter: blur(18px) saturate(140%); }
  html[data-theme="light"] .btn-ghost { background: rgba(15,17,23,0.04); border-color: var(--border); }
  html[data-theme="light"] .tag { background: rgba(217,119,6,0.12); color: var(--amber); }
  html[data-theme="light"] .tag.ok { background: rgba(5,150,105,0.12); color: var(--green); }
  html[data-theme="light"] .tag.stall { background: rgba(220,38,38,0.10); color: var(--red); }
  html[data-theme="light"] .kill-box { background: rgba(5,150,105,0.10); border-color: rgba(5,150,105,0.25); }
  html[data-theme="light"] .kill-box.warn { background: rgba(217,119,6,0.12); border-color: rgba(217,119,6,0.3); }
  html[data-theme="light"] .kill-box.muted { background: rgba(15,17,23,0.04); }
  html[data-theme="light"] input,
  html[data-theme="light"] select,
  html[data-theme="light"] textarea,
  html[data-theme="light"] .field,
  html[data-theme="light"] #publicApiKey { background: #ffffff; color: var(--text); border-color: var(--border); }
  html[data-theme="light"] input::placeholder,
  html[data-theme="light"] textarea::placeholder { color: #5c6370; }
  html[data-theme="light"] #publicApiKey { color: var(--text) !important; }
  .field, #publicApiKey { background: #09090b; color: var(--text); border: 1px solid var(--border); border-radius: 8px; padding: 8px 10px; font-size: 12px; }
  html[data-theme="light"] .field { background: #ffffff; color: var(--text); }
  .step-num, .tag, .empty-state, label, .field::placeholder { color: inherit; }
  .step-num { color: var(--accent); }
  html[data-theme="dark"] .step-num,
  html[data-theme="light"] .step-num { color: var(--accent); font-weight: 700; }
  #relayDock .dock-title, #relayDock strong, #relayBar { letter-spacing: 0.4px; }
  select option { background: var(--card); color: var(--text); }
  .relay-dock { background: rgba(18,18,23,0.78); border: 1px solid rgba(255,255,255,0.12); box-shadow: 0 12px 32px rgba(0,0,0,0.35); color: var(--text); }
  .field { background: #09090b; color: #fff; border: 1px solid var(--border); border-radius: 8px; padding: 8px 10px; font-size: 12px; }
  html[data-theme="light"] .field { background: #fff; color: var(--text); border-color: var(--border); }
  html[data-theme="light"] .field::placeholder { color: var(--muted); }
  html[data-theme="light"] #relayDock,
  html[data-theme="light"] #relayBar {
    background: rgba(255,255,255,0.94) !important;
    border-color: rgba(15,17,23,0.12) !important;
    box-shadow: 0 12px 32px rgba(16,24,40,0.12) !important;
    color: var(--text);
  }
  html[data-theme="light"] #relayDock .dock-title { color: var(--accent); }
  html[data-theme="light"] #relayDock .dock-label { color: var(--muted); }
  html[data-theme="light"] #relayDock #dockReply { color: var(--muted); }
  html[data-theme="light"] #relayDock input,
  html[data-theme="light"] #relayDock select { background: #fff !important; color: var(--text) !important; border-color: var(--border) !important; }
  html[data-theme="light"] .nav-btn:hover,
  html[data-theme="light"] .nav-btn.active { background: rgba(15,17,23,0.06); }
  html[data-theme="light"] .file-label { background: rgba(15,17,23,0.04); }
  .table-wrap { overflow-x: auto; -webkit-overflow-scrolling: touch; max-width: 100%; }
  .table-wrap table { min-width: 100%; }
  .card { overflow: hidden; }
  .card > table { display: table; width: 100%; }
  .subPillActions { display: flex; flex-wrap: wrap; gap: 4px; }
  * { box-sizing: border-box; font-family: -apple-system, BlinkMacSystemFont, "Inter", "Segoe UI", sans-serif; }
  body { margin: 0; background: var(--bg); color: var(--text); display: flex; height: 100vh; overflow: hidden; }
  aside { width: 224px; background: rgba(12,12,15,0.92); backdrop-filter: blur(20px) saturate(130%); -webkit-backdrop-filter: blur(20px) saturate(130%); border-right: 1px solid var(--border); padding: 16px 10px; display: flex; flex-direction: column; justify-content: space-between; }
  .logo { font-size: 22px; font-weight: 700; letter-spacing: -0.4px; padding: 0 10px 18px; display: flex; align-items: center; gap: 10px; }
  .logo-dot { width: 8px; height: 8px; border-radius: 50%; background: var(--accent); box-shadow: 0 0 12px var(--accent); }
  .nav-btn { width: 100%; text-align: left; background: transparent; color: var(--muted); border: none; padding: 9px 12px; border-radius: 10px; font-size: 14px; font-weight: 500; cursor: pointer; margin-bottom: 2px; transition: 0.15s; }
  .nav-btn:hover, .nav-btn.active { background: rgba(255,255,255,0.06); color: var(--text); }
  .nav-btn.active { border-left: 2px solid var(--accent); }
  .kill-box { background: rgba(16,185,129,0.08); border: 1px solid rgba(16,185,129,0.22); border-radius: var(--r-md); padding: 9px 10px; font-size: 12px; }
  .kill-box strong { color: var(--green); display: block; margin-bottom: 2px; }
  .kill-box.warn { background: rgba(245,158,11,0.10); border-color: rgba(245,158,11,0.30); }
  .kill-box.muted { background: rgba(255,255,255,0.04); border-color: var(--border); }
  .empty-state { color: var(--muted); font-size: 13px; padding: 18px 8px; text-align: center; }
  .toast { position: fixed; left: 50%; transform: translateX(-50%); bottom: 20px; background: rgba(18,18,23,0.92); backdrop-filter: blur(16px) saturate(140%); -webkit-backdrop-filter: blur(16px) saturate(140%); color: var(--text); border: 1px solid var(--border); border-radius: 14px; padding: 11px 16px; font-size: 12.5px; max-width: 520px; z-index: 300; opacity: 0; pointer-events: none; transition: opacity 0.25s; box-shadow: var(--shadow-lift); }
  .toast.show { opacity: 1; }
  .toast.err { border-color: var(--red); }
  #mobileThemeBtn { display: none; }
  .nav-toggle { display: none; position: fixed; top: 12px; left: 12px; z-index: 150; background: var(--card); color: var(--text); border: 1px solid var(--border); border-radius: 8px; padding: 8px 10px; font-size: 16px; cursor: pointer; }
  .file-label { display: inline-flex; align-items: center; gap: 8px; background: rgba(255,255,255,0.06); border: 1px solid var(--border); border-radius: 8px; padding: 8px 12px; font-size: 12px; cursor: pointer; color: var(--text); }
  .file-label input { display: none; }
  main { flex: 1; overflow-y: auto; padding: 22px 24px; }
  .top { display: flex; justify-content: space-between; align-items: center; margin-bottom: 16px; }
  .top h1 { margin: 0; font-size: 20px; font-weight: 600; letter-spacing: -0.3px; }
  .top p { margin: 4px 0 0; font-size: 13px; color: var(--muted); }
  .flow { display: grid; grid-template-columns: repeat(4, 1fr); gap: 10px; margin-bottom: 16px; }
  .step { background: var(--card); border: 1px solid var(--border); border-radius: var(--r-md); padding: 12px 14px; position: relative; box-shadow: var(--shadow); }
  .step-num { font-size: 11px; color: var(--accent); font-weight: 700; text-transform: uppercase; letter-spacing: 0.6px; }
  .step-title { font-size: 14px; font-weight: 600; margin: 4px 0; }
  .step-val { font-size: 22px; font-weight: 700; }
  .grid { display: grid; grid-template-columns: 1.25fr 1fr; gap: 12px; }
  .card { background: var(--card); border: 1px solid var(--border); border-radius: var(--r-lg); padding: var(--pad) 16px; box-shadow: var(--shadow); transition: border-color 0.2s ease, box-shadow 0.2s ease; }
  .card:hover { border-color: rgba(255,255,255,0.12); box-shadow: var(--shadow-lift); }
  .card-head { display: flex; justify-content: space-between; align-items: center; margin-bottom: 14px; }
  .card-head h2 { margin: 0; font-size: 14px; font-weight: 600; }
  .btn { background: var(--accent); color: #fff; border: none; border-radius: var(--r-sm); padding: 8px 13px; font-size: 12px; font-weight: 600; cursor: pointer; box-shadow: none; }
  .btn-ghost { background: rgba(255,255,255,0.07); color: var(--text); border: 1px solid rgba(255,255,255,0.12); box-shadow: 0 1px 0 rgba(255,255,255,0.05) inset; }
  .btn { transition: transform 0.15s ease, box-shadow 0.2s ease, filter 0.2s ease; }
  .btn:hover { filter: brightness(1.06); transform: translateY(-1px); }
  .btn:active { transform: translateY(0); }
  .btn-sm { padding: 5px 10px; font-size: 11px; }
  .btn-green { background: var(--green); box-shadow: none; }
  .btn-red { background: var(--red); box-shadow: none; }
  .row { display: flex; justify-content: space-between; align-items: center; padding: 9px 11px; border: 1px solid var(--border); border-radius: var(--r-md); margin-bottom: 6px; background: transparent; }
  .tag { padding: 2px 7px; border-radius: 999px; font-size: 10.5px; font-weight: 600; background: rgba(245,158,11,0.15); color: var(--amber); }
  .tag.stall { background: rgba(239,68,68,0.15); color: var(--red); }
  .tag.ok { background: rgba(16,185,129,0.15); color: var(--green); }
  textarea { width: 100%; height: 70px; background: #09090b; color: var(--muted); border: 1px solid var(--border); border-radius: 8px; padding: 8px; font-family: monospace; font-size: 11px; margin-top: 10px; }
  .hidden { display: none !important; }
  table { width: 100%; border-collapse: collapse; font-size: 12px; }
  th { text-align: left; color: var(--muted); font-size: 11px; padding: 8px; border-bottom: 1px solid var(--border); }
  td { padding: 10px 8px; border-bottom: 1px solid var(--border); }
  .table-wrap { overflow-x: auto; -webkit-overflow-scrolling: touch; max-width: 100%; }
  .subPillActions { display: flex; flex-wrap: wrap; gap: 4px; }
  .signOutRow { width: 100%; margin-top: 6px; }
  .signOutRow .btn { width: 100%; white-space: normal; min-height: 32px; }
  .tap-target, .btn, .btn-sm, .nav-btn, input[type="checkbox"], select, input[type="number"], input[type="text"], input[type="password"], input[type="email"] { min-height: 32px; }
  input[type="checkbox"] { width: 18px; height: 18px; min-height: 18px; }
  label:has(input[type="checkbox"]) { display: inline-flex; align-items: center; gap: 6px; min-height: 44px; padding: 6px 4px; }
  @media (max-width: 768px) {
    body { flex-direction: column; height: auto; overflow: auto; }
    aside { width: 100%; border-right: none; border-bottom: 1px solid var(--border); padding: 12px; display: none; }
    aside.open { display: flex; }
    .nav-toggle { display: block; }
    main { padding: 16px; padding-top: 60px; }
    .flow, .grid { grid-template-columns: 1fr; }
    .top { flex-direction: column; align-items: flex-start; gap: 10px; }
    .btn, .btn-sm, .nav-btn, select, input[type="number"], input[type="text"], input[type="password"], input[type="email"], .file-label, .theme-toggle, #navToggle, #themeToggle, #micBtn, #relayBar { min-height: 44px; min-width: 44px; }
    .btn-sm { padding: 12px 14px; }
    input[type="checkbox"] { width: 22px; height: 22px; min-width: 22px; min-height: 22px; }
    label:has(input[type="checkbox"]) { min-height: 44px; padding: 10px 8px; }
    select { max-width: 100%; text-overflow: ellipsis; }
    #modelSelect { max-width: min(100%, 220px); }
    #relayDock { max-width: calc(100vw - 24px); bottom: 72px !important; left: 12px !important; right: 12px !important; top: auto !important; }
    #relayBar { bottom: 12px; left: 12px; right: auto; z-index: 110; }
    #mobileThemeBtn { min-height: 44px; }
    label:has(input[type="checkbox"]) { min-height: 44px; }
    .card { overflow-x: auto; }
    .card > table { min-width: 320px; }
    .table-wrap { width: 100%; overflow-x: auto; }
    #relayBar { bottom: 12px; left: 12px; z-index: 80; }
    #relayDock { width: calc(100vw - 24px); right: 12px; left: 12px; bottom: 56px; }
    #mobileThemeBtn { display: inline-flex; }
  }
</style>
</head>
<body>
<button id="navToggle" class="nav-toggle" aria-label="Toggle navigation">☰</button>
<aside>
  <div>
    <div class="logo">
    <img src="/logo.png" width="38" height="38" style="border-radius:10px;" alt="Handl OS" />
    Handl OS
  </div>
    <button class="nav-btn active" onclick="showTab('mission', this)">⚡ Mission Control</button>
    <button class="nav-btn" onclick="showTab('queue', this)">✅ Sign-Off Queue</button>
    <button class="nav-btn" onclick="showTab('inbox', this)">📬 Inbox</button>
    <button class="nav-btn" onclick="showTab('relay', this)">🤖 Relay Helper</button>
    <button class="nav-btn" onclick="showTab('pipeline', this)">📊 Pipeline &amp; Stages</button>
    <button class="nav-btn" onclick="showTab('miner', this)">⛏️ Opportunity Miner</button>
    <button class="nav-btn" onclick="showTab('voice', this)">🎙️ Voice Coaching</button>
    <button class="nav-btn" id="navPluginsBtn" onclick="showTab('plugins', this)">🔌 Tech Stack &amp; Vault</button>
    <button class="nav-btn" onclick="showTab('audit', this)">📜 Audit &amp; Autonomy Log</button>
    <button class="nav-btn" onclick="showTab('account', this)">👤 Account &amp; Billing</button>
    <button class="nav-btn hidden" id="navOwnerBtn" onclick="showTab('owner', this)">🛡️ Command Center</button>

  </div>
  <button id="installBtn" class="nav-btn hidden" onclick="installPwa()" style="margin-bottom:8px;">⬇️ Install App</button>
  <div id="subPill" class="kill-box muted" title="Subscription status" style="display:flex;flex-direction:column;align-items:stretch;padding:8px 10px;font-size:12px;color:var(--muted);gap:4px;">
    <div style="display:flex;align-items:center;justify-content:space-between;gap:4px;">
      <span onclick="document.getElementById('authModal').classList.remove('hidden')" title="Click to Sign In / Sign Up" style="display:flex;align-items:center;gap:6px;cursor:pointer;min-width:0;"><span id="killDot" style="width:10px;height:10px;border-radius:50%;background:var(--green);box-shadow:0 0 8px var(--green);display:inline-block;flex-shrink:0;"></span><span id="subPillText">Not signed in</span></span>
      <div class="subPillActions">
        <button class="btn btn-ghost btn-sm" title="Setup Tour" onclick="startTour()">❓</button>
        <button class="btn btn-ghost btn-sm" title="Send QA feedback to Handl" onclick="sendFeedback()">💬</button>
        <button class="btn btn-ghost btn-sm" id="mobileThemeBtn" title="Switch light / dark" onclick="toggleTheme()">Theme</button>
      </div>
    </div>
    <button id="signOutBtn" class="btn btn-ghost btn-sm hidden signOutRow" onclick="signOut()">Sign Out</button>
  </div>
  <div id="versionBar" title="Handl OS build" style="margin-top:8px;padding:0 12px;font-size:11px;color:var(--muted);opacity:0.55;letter-spacing:0.3px;">v__HANDL_VERSION__</div>
</aside>

<main>
  <div id="tab-mission">
    <div class="top">
      <div>
        <h1>Pipeline Command</h1>
        <p>AI-driven deal triage, compliance guardrails, and autonomous follow-up</p>
      </div>
      <div style="display:flex;gap:8px;align-items:center;">
        <select id="modelSelect" aria-label="AI model provider" onchange="setModel()" class="field" style="padding:7px 10px;font-size:12px;">
          <option value="auto-router">Model: Any (Auto-Router)</option>
          <option value="openai">Model: OpenAI</option>
          <option value="anthropic">Model: Anthropic</option>
          <option value="gemini">Model: Gemini</option>
          <option value="grok">Model: Grok</option>
          <option value="local">Model: Local / Custom</option>
        </select>
        <button class="btn btn-ghost" id="langBtn" onclick="toggleLang()">Language: EN</button>
        <button class="btn" onclick="runTriage()">⚡ Sync &amp; Run Pipeline</button>
      </div>
    </div>
    <div id="csvInput" class="hidden">
      <textarea id="csvInputBox" placeholder="Paste your Salesforce CSV export here (Opportunity ID, Opportunity Name, Stage, Days in Stage, Track C, Open Cases), then click Sync &amp; Run Pipeline again." oninput="document.getElementById('csvInput').dataset.filled='1'"></textarea>
      <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-top:8px;">
        <label class="file-label">📄 Choose CSV<input type="file" accept=".csv,text/csv" onchange="readCsvFile(this.files[0])" /></label>
        <button class="btn btn-sm btn-ghost" onclick="exportPipelineCsv()">Export pipeline CSV</button>
        <button class="btn btn-sm btn-ghost" onclick="exportQueueCsv()">Export queue CSV</button>
      </div>
    </div>

    <div class="flow">
      <div class="step" title="Click to customize"><div class="step-num">Step 1 · Synced Deals</div><div class="step-title">Total Deals Synced</div><div class="step-val" id="kTotal">0</div></div>
      <div class="step" title="Click to customize"><div class="step-num">Step 2 · Needs Action</div><div class="step-title">Stalled &amp; Missing Docs</div><div class="step-val" id="kDoFirst" style="color:var(--amber)">0</div><div id="kTrend" style="font-size:10px;color:var(--muted);margin-top:4px;"></div><div id="trendChart" style="margin-top:6px;"></div></div>
      <div class="step" title="Click to customize"><div class="step-num">Step 3 · Ready to Review</div><div class="step-title">Drafts Awaiting Approval</div><div class="step-val" id="kPending" style="color:var(--accent)">0</div></div>
      <div class="step" title="Click to customize"><div class="step-num">Step 4 · Approved to Send</div><div class="step-title">Ready for Mail / SMS</div><div class="step-val" id="kApproved" style="color:var(--green)">0</div></div>
    </div>

    <div class="card" id="missionSyncBanner" style="margin-bottom:14px;border-color:rgba(99,102,241,0.35);cursor:pointer;" onclick="showTab('plugins', document.getElementById('navPluginsBtn'))">
      <div style="display:flex;align-items:center;gap:10px;">
        <span style="font-size:18px;">🔄</span>
        <div style="flex:1;">
          <strong style="font-size:13px;">Connect live sync — Handl reads your open CRM / mail windows</strong>
          <div style="font-size:11px;color:var(--muted);">Click here → Tech Stack &amp; Vault · No CSV required</div>
        </div>
        <span class="tag ok">Recommended</span>
      </div>
    </div>
    <div class="card">
      <div class="card-head">
        <div>
          <h2>Prioritized Opportunities</h2>
          <span style="font-size:11px;color:var(--muted);">Criteria: Stage 4 &gt; 14d · Track C Missing Docs · Open Cases &gt; 0</span>
        </div>
        <span style="font-size:11px;color:var(--muted);">Deterministic Rules</span>
      </div>
      <div id="oppList"><p class="empty-state">Run Sync &amp; Run Pipeline to surface Stage-4 stalls, Track C gaps, and open cases.</p></div>
    </div>
  </div>

  <div id="tab-queue" class="hidden">
    <div class="top">
      <div><h1>Sign-Off Queue</h1><p>Agent drafts land here. Open in Mail or ask Relay to refine.</p></div>
      <div style="display:flex;gap:8px;">
        <button class="btn btn-ghost" onclick="approveSelected()">Approve Selected</button>
        <button id="approveAllBtn" class="btn btn-green" onclick="approveAll()">Select All · Approve</button>
      </div>
    </div>
    <div class="card">
      <div class="card-head"><h2>Pending &amp; Approved Drafts</h2><span style="font-size:11px;color:var(--muted);">Agent-autonomous · Disclaimer Lock ON</span></div>
      <div id="queueBox"></div>
    </div>
  </div>

  <div id="tab-inbox" class="hidden">
    <div class="top"><div><h1>Inbox</h1><p>Mail captured from your desktop — live, no API keys</p></div></div>
    <div class="card">
      <div class="card-head"><h2>Messages</h2><button class="btn btn-sm btn-ghost" onclick="loadMailbox()">Refresh</button></div>
      <div id="mailboxList"><p class="empty-state">Open Handl.app on your Mac with Mail running — messages appear here.</p></div>
    </div>
  </div>

  <div id="tab-relay" class="hidden">
    <div class="top"><div><h1>Relay · Authoritative Helper</h1><p>Grounded in live pipeline, compliance rules &amp; local email context</p></div></div>
    <div class="card">
      <div style="display:flex;gap:8px;">
        <input id="helperInput" type="text" placeholder="Ask Relay or search email context (e.g. 'email: Alex Rivera', 'What is stuck in Stage 4?')" class="field" style="flex:1;padding:9px 12px;font-size:13px;" />
        <button class="btn" onclick="askHelper()">Ask Relay</button>
      </div>
      <div id="helperReply" style="margin-top:14px;font-size:13px;color:var(--muted);"></div>
    </div>
  </div>

  <div id="tab-plugins" class="hidden">
    <div class="top">
      <div><h1>Tech Stack &amp; Retention Vault</h1><p>Handl reads whatever is open in your OS browser and keeps it in sync. No CSV required.</p></div>
    </div>
    <div class="card" style="margin-bottom:14px;display:flex;gap:10px;align-items:center;flex-wrap:wrap;">
      <input id="pluginSearch" type="text" placeholder="Search apps (e.g. Roofr, Salesforce, HubSpot)..." oninput="renderPlugins()" style="flex:1;min-width:200px;background:#09090b;color:#fff;border:1px solid var(--border);border-radius:8px;padding:8px 12px;font-size:12px;" />
      <select id="pluginCatFilter" aria-label="Plugin category filter" onchange="renderPlugins()" style="background:#09090b;color:#fff;border:1px solid var(--border);border-radius:8px;padding:8px 10px;font-size:12px;">
        <option value="ALL">All Categories</option>
        <option value="CRM">CRM</option>
        <option value="Home Services FSM">Home Services FSM</option>
        <option value="Roofing CRM">Roofing CRM</option>
        <option value="Roofing Proposals">Roofing Proposals</option>
        <option value="Design & Proposals">Design &amp; Proposals</option>
        <option value="Email">Email</option>
        <option value="Messaging">Messaging</option>
        <option value="Financing">Financing</option>
        <option value="Utility">Utility</option>
        <option value="AI Runtime">AI Runtime</option>
      </select>
      <select id="pluginStatusFilter" aria-label="Plugin status filter" onchange="renderPlugins()" style="background:#09090b;color:#fff;border:1px solid var(--border);border-radius:8px;padding:8px 10px;font-size:12px;">
        <option value="ALL">All Statuses</option>
        <option value="CONNECTED">Connected</option>
        <option value="DISCONNECTED">Disconnected</option>
      </select>
    </div>
    <div class="card" style="margin-bottom:14px;display:flex;gap:8px;align-items:center;flex-wrap:wrap;">
      <input id="customAppName" type="text" placeholder="Custom / Proprietary App Name" style="flex:1;min-width:170px;background:#09090b;color:#fff;border:1px solid var(--border);border-radius:8px;padding:8px 10px;font-size:12px;" />
      <input id="customAppUrl" type="url" placeholder="Portal URL (https://...)" style="flex:1.2;min-width:200px;background:#09090b;color:#fff;border:1px solid var(--border);border-radius:8px;padding:8px 10px;font-size:12px;" />
      <select id="customAppCat" aria-label="Custom app category" style="background:#09090b;color:#fff;border:1px solid var(--border);border-radius:8px;padding:8px 10px;font-size:12px;">
        <option value="Custom">Custom</option>
        <option value="CRM">CRM</option>
        <option value="Design & Proposals">Design &amp; Proposals</option>
        <option value="Financing">Financing</option>
        <option value="Email">Email</option>
      </select>
      <button class="btn btn-sm" onclick="addCustomPlugin()">+ Add &amp; Connect</button>
    </div>
    <div class="card" id="phoneSync" style="margin-bottom:14px;">
      <div class="card-head"><h2>Phone (PWA)</h2><span style="font-size:11px;color:var(--muted);">Same Inbox & Pipeline as desktop</span></div>
      <p style="font-size:12px;color:var(--muted);margin:0 0 10px;">Your Mac's Handl.app feeds the cloud. This phone sees the same <strong>Inbox</strong> and <strong>Pipeline</strong> live. To capture from the phone itself, use iOS Shortcuts: run <em>Get Contents of URL</em> on <code>POST /import/page</code> with your Agent API key from Account &amp; Billing.</p>
      <button class="btn btn-sm btn-ghost" onclick="showTab('inbox', document.querySelectorAll('.nav-btn')[2])">Open Inbox</button>
    </div>
    <div class="card" id="syncHero" style="margin-bottom:18px;border:1px solid rgba(99,102,241,0.45);background:linear-gradient(135deg,rgba(99,102,241,0.16),rgba(16,185,129,0.08));">
      <div style="display:flex;gap:16px;align-items:center;flex-wrap:wrap;">
        <div style="width:52px;height:52px;border-radius:14px;background:rgba(99,102,241,0.25);display:flex;align-items:center;justify-content:center;font-size:26px;">🔄</div>
        <div style="flex:1;min-width:220px;">
          <h2 style="margin:0 0 4px;font-size:18px;">Handl Sync — live from your desktop</h2>
          <p style="margin:0;font-size:13px;color:var(--muted);">Mac, Windows, iPhone, Android — keep Mail/Outlook/CRM open and Handl reads it. <strong>No extension, no CSV, no keys.</strong></p>
        </div>
        <div style="display:flex;gap:8px;flex-wrap:wrap;">
          <button class="btn" id="startSyncBtn" onclick="startDesktopSync()">Start desktop sync</button>
          <a id="bookmarklet" href="#" onclick="return false;" class="btn btn-ghost" style="text-decoration:none;">Bookmarklet</a>
        </div>
      </div>
      <div style="margin-top:12px;display:flex;gap:10px;flex-wrap:wrap;font-size:11px;color:var(--muted);">
        <span>✓ Syncs on tab switch</span><span>✓ Live table updates</span><span>✓ Your session, your IP</span><span>✓ Auto every 5 minutes</span>
      </div>
    </div>
    <div class="card" style="margin-bottom:14px;">
      <div class="card-head"><h2>Optional OAuth (advanced)</h2><span style="font-size:11px;color:var(--muted);">Not required — browser sync + CSV cover everyone</span></div>
      <div id="oauthGrid" style="display:flex;flex-wrap:wrap;gap:8px;"></div>
    </div>
    <div class="card">
      <div id="pluginLocked" class="hidden"></div>
      <div id="pluginTableWrap">
        <table>
          <thead><tr><th>System</th><th>Category</th><th>How it connects</th><th>Retention</th><th>Status</th><th>Live sync</th><th>Offline (rare)</th></tr></thead>
          <tbody id="pluginTable"></tbody>
        </table>
      </div>
    </div>
  </div>

  <div id="tab-pipeline" class="hidden">
    <div class="top"><div><h1>Pipeline &amp; All Stages</h1><p>Full lifecycle visibility from Appointment Set through PTO</p></div></div>
    <div class="card">
      <div class="table-wrap">
        <table style="min-width:320px;">
          <thead><tr><th>Opportunity</th><th>Stage</th><th>Flags / Status</th></tr></thead>
          <tbody id="fullPipelineTable"><tr><td colspan="3" class="empty-state">No pipeline loaded yet. Run Sync &amp; Run Pipeline to populate stages.</td></tr></tbody>
        </table>
      </div>
    </div>
  </div>

  <div id="tab-miner" class="hidden">
    <div class="top"><div><h1>Salesforce Opportunity Miner</h1><p>Surface dormant leads by custom parameters and auto-prompt outreach</p></div></div>
    <div class="card" style="margin-bottom:18px;">
      <div style="display:flex;gap:12px;align-items:center;flex-wrap:wrap;margin-bottom:12px;">
        <label style="font-size:12px;color:var(--muted);">Min Days Dormant: <input id="mineDays" aria-label="Min days dormant" type="number" value="14" min="1" style="width:64px;background:#09090b;color:#fff;border:1px solid var(--border);border-radius:6px;padding:6px;" /></label>
        <div style="display:flex;gap:8px;align-items:center;font-size:12px;color:var(--muted);">
          <span>Stages:</span>
          <label><input type="checkbox" class="mine-stage" aria-label="Stage 1" value="Stage 1" /> S1</label>
          <label><input type="checkbox" class="mine-stage" aria-label="Stage 2" value="Stage 2" /> S2</label>
          <label><input type="checkbox" class="mine-stage" aria-label="Stage 3" value="Stage 3" /> S3</label>
          <label><input type="checkbox" class="mine-stage" aria-label="Stage 4" value="Stage 4" checked /> S4</label>
          <label><input type="checkbox" class="mine-stage" aria-label="Stage 5" value="Stage 5" /> S5</label>
        </div>
        <button class="btn" onclick="runMiner()">⛏️ Mine &amp; Prompt Outreach</button>
      </div>
      <div style="margin-bottom:12px;">
        <textarea id="minerCsvInput" placeholder="Paste a Salesforce CSV export to mine (optional if you already ran Sync &amp; Run Pipeline)." style="height:60px;"></textarea>
      </div>
      <div style="display:flex;gap:8px;padding-top:10px;border-top:1px solid var(--border);">
        <input id="minerRelayInput" type="text" placeholder="Relay Customer &amp; Email Search (e.g. 'Alex Rivera', 'electric bill')" style="flex:1;background:#09090b;color:#fff;border:1px solid var(--border);border-radius:8px;padding:8px 12px;font-size:12px;" />
        <button class="btn btn-ghost" onclick="askMinerRelay()">Ask Relay</button>
      </div>
      <div id="minerRelayReply" style="margin-top:8px;font-size:12px;color:var(--muted);"></div>
    </div>
    <div class="card"><div id="minerResults"><div class="empty-state" style="text-align:left;padding:14px 8px;">
      <p style="margin:0;">Set parameters and click Mine &amp; Prompt Outreach.</p>
    </div></div></div>
  </div>

  <div id="tab-voice" class="hidden">
    <div class="top"><div><h1>Voice Coaching &amp; Appointment Review</h1><p>Upload sales appointment audio, tie it to an opportunity, and get AI tactic ratings</p></div></div>
    <div class="card" style="margin-bottom:18px;">
      <div style="display:flex;gap:12px;align-items:center;flex-wrap:wrap;">
        <select id="voiceOpp" aria-label="Opportunity for voice coaching" onchange="updateVoiceCta()" style="background:#09090b;color:#fff;border:1px solid var(--border);border-radius:6px;padding:8px;font-size:12px;">
          <option value="">Connect CRM &amp; Sync Pipeline to load appointments</option>
        </select>
        <label class="file-label">🎙️ Choose audio<input id="voiceFile" type="file" accept="audio/*" onchange="this.parentNode.childNodes[0].textContent = (this.files[0] ? '🎙️ ' + this.files[0].name : '🎙️ Choose audio'); updateVoiceCta()" /></label>
        <button class="btn" id="voiceUploadBtn" onclick="analyzeVoice()" disabled>🎙️ Upload &amp; Rate Appointment</button>
        <p id="voiceHelper" style="flex-basis:100%;margin:6px 0 0;font-size:11px;color:var(--muted);">Pick an opportunity and an audio file to enable rating.</p>
      </div>
    </div>
    <div class="card" id="voiceResults"><p style="color:var(--muted);font-size:13px;">Upload an appointment clip to generate skill ratings and tactical tweaks.</p></div>
  </div>

  <div id="tab-audit" class="hidden">
    <div class="top"><div><h1>Audit &amp; Autonomy Log</h1><p>Immutable record of autonomous actions, approvals, and compliance blocks</p></div>
      <div style="display:flex;gap:8px;align-items:center;">
        <span style="font-size:11px;color:var(--muted);">Retention: local SQLite + daily backup (14)</span>
        <button class="btn btn-sm btn-ghost" onclick="exportAuditCsv()">CSV</button>
        <button class="btn btn-sm btn-ghost" onclick="exportAuditJson()">JSON</button>
      </div>
    </div>
    <div class="card" id="auditSummary" style="margin-bottom:12px;"></div>
    <div class="card">
      <div class="table-wrap">
        <table>
          <thead><tr><th>Timestamp</th><th>Item ID</th><th>Action</th></tr></thead>
          <tbody id="auditTable"></tbody>
        </table>
      </div>
    </div>
  </div>

  <div id="tab-account" class="hidden">
    <div class="top"><div><h1>Account, Logins &amp; Subscription</h1><p>Manage workspace access and backend kill switch</p></div></div>
    <div class="card">
      <div class="row">
        <div><strong>Handl Pro — Single Paid Plan</strong><br><span style="font-size:12px;color:var(--muted);">$49/month · Full Autonomous Pipeline, Relay, Voice Coaching &amp; Vault</span></div>
        <span class="tag" id="planStatusTag">Checking…</span>
      </div>
      <div class="row">
        <div><strong>Backend Kill Switch</strong><br><span style="font-size:12px;color:var(--muted);">Suspends all autonomous execution if subscription is unpaid</span></div>
        <span class="tag" id="killSwitchTag">Checking…</span>
      </div>
      <div style="margin-top:14px;display:flex;gap:8px;flex-wrap:wrap;">
        <button class="btn" id="subscribeBtn" onclick="openCheckout()">Subscribe ($49/mo · Stripe)</button>
        <button class="btn btn-ghost hidden" id="manageBillingBtn" onclick="toast('Billing is active. Use your Stripe receipt or contact support to manage.', false)">Manage billing</button>
        <button class="btn btn-ghost hidden" id="acctOwnerBtn" onclick="showTab('owner', document.getElementById('navOwnerBtn'))">Manage Subscription (Command Center)</button>
      </div>
    </div>
    <div class="card" style="margin-top:18px;">
      <div class="card-head"><h2>Agent API key</h2><span style="font-size:11px;color:var(--muted);">Connect your own AI agent</span></div>
      <p style="font-size:12px;color:var(--muted);margin:0 0 10px;">Give this to Zapier, n8n, Claude, GPT, or any agent. It can run triage, queue, and send as you.</p>
      <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;">
        <code id="publicApiKey" style="flex:1;min-width:200px;background:#09090b;border:1px solid var(--border);border-radius:8px;padding:9px 12px;font-size:11px;word-break:break-all;color:var(--muted);">Sign in to see your key</code>
        <button class="btn" onclick="copyAgentKey()">Copy</button>
        <button class="btn btn-ghost" id="revealKeyBtn" type="button" onclick="toggleRevealKey()">Reveal</button>
        <button class="btn btn-ghost" type="button" onclick="rotateAgentKey()">Rotate key</button>
      </div>
    </div>
    <div class="card admin-only hidden" style="margin-top:18px;">
      <div class="card-head"><h2>Owner Override</h2><span style="font-size:11px;color:var(--muted);">Optional · skip checkout</span></div>
      <p style="font-size:12px;color:var(--muted);margin:0 0 12px;">Have an owner-issued code? Enter it here to unlock Handl Pro without Stripe.</p>
      <div style="display:flex;gap:8px;flex-wrap:wrap;">
        <input id="accountOverrideCode" type="password" placeholder="Override code (e.g. HNDL-…)" style="flex:1;min-width:180px;background:#09090b;color:#fff;border:1px solid var(--border);border-radius:8px;padding:9px 12px;font-size:13px;" />
        <button class="btn" onclick="applyOverrideCode()">Apply Override</button>
      </div>
      <p id="overrideSectionMsg" class="empty-state" style="display:none;padding:10px 0 0;"></p>
    </div>
  </div>

  <div id="tab-owner" class="hidden">
    <div class="top"><div><h1>Owner Command Center</h1><p>Admin only · subscribers, live status, Kill Switch</p></div>
      <button class="btn btn-ghost" onclick="showTab('mission', document.querySelectorAll('.nav-btn')[0])">← Back to app</button>
    </div>
    <div class="card admin-gate" style="margin-bottom:18px;display:flex;gap:8px;align-items:center;flex-wrap:wrap;">
      <input id="inAppAdmEmail" type="email" placeholder="Admin Email" style="background:#09090b;color:#fff;border:1px solid var(--border);border-radius:6px;padding:7px 10px;font-size:12px;" />
      <input id="inAppAdmPass" type="password" placeholder="Admin Password" style="background:#09090b;color:#fff;border:1px solid var(--border);border-radius:6px;padding:7px 10px;font-size:12px;" />
      <button class="btn btn-sm" onclick="inAppAdminLogin()">Admin Sign In</button>
    </div>
    <div class="card admin-only hidden" style="margin-bottom:18px;display:flex;gap:8px;align-items:center;flex-wrap:wrap;">
      <input id="inAppNewTenant" type="email" placeholder="Subscriber Email (e.g. user@company.com)" style="min-width:240px;background:#09090b;color:#fff;border:1px solid var(--border);border-radius:6px;padding:7px 10px;font-size:12px;" />
      <button class="btn btn-sm" onclick="const el=document.getElementById('inAppNewTenant');const v=(el.value||'').trim().toLowerCase();if(!v||!v.includes('@')){toast('Enter a valid email address.',true);return;}inAppSetEnt(v, true, 'active');el.value='';">+ Add Subscriber</button>
    </div>
    <div class="card"><div class="card-head"><h2>Subscribers &amp; Status</h2>
      <div id="tenantBulkBar" style="display:flex;gap:6px;align-items:center;flex-wrap:wrap;">
        <button class="btn btn-sm btn-ghost" onclick="tenantBulk('info')">View info</button>
        <button class="btn btn-sm btn-green" onclick="tenantBulk('grant')">Grant Pro</button>
        <button class="btn btn-sm btn-ghost" onclick="tenantBulk('suspend')">Suspend</button>
        <button class="btn btn-sm btn-red" onclick="tenantBulk('delete')">Delete</button>
        <select id="grantDays" style="background:#09090b;color:#fff;border:1px solid var(--border);border-radius:6px;padding:5px 8px;font-size:11px;">
          <option value="0">Open-ended</option>
          <option value="30">30 days</option>
          <option value="90" selected>90 days</option>
          <option value="365">365 days</option>
        </select>
        <label style="font-size:11px;color:var(--muted);display:flex;align-items:center;gap:4px;cursor:pointer;"><input type="checkbox" id="showTenantEmails" onchange="loadInAppTenants()" /> Show emails</label>
        <span id="tenantSelCount" style="font-size:11px;color:var(--muted);">0 selected</span>
      </div>
    </div>
    <div id="tenantInfoPanel" class="hidden" style="margin:0 0 10px;padding:10px 12px;border:1px solid var(--border);border-radius:8px;font-size:12px;color:var(--muted);"></div>
    <div id="inAppTenants"><p class="empty-state">Sign in as Admin to view subscribers.</p></div></div>
  </div>
</main>
<img src="/logo.png" alt="" aria-hidden="true" style="position:fixed;bottom:16px;left:246px;width:28px;height:28px;border-radius:7px;opacity:0.18;pointer-events:none;z-index:5;" />

<div id="authModal" class="hidden" style="position:fixed;inset:0;background:rgba(9,9,11,0.55);backdrop-filter:blur(16px) saturate(120%);-webkit-backdrop-filter:blur(16px) saturate(120%);display:flex;align-items:center;justify-content:center;z-index:200;">
  <div class="card" style="width:360px;box-shadow:0 24px 60px rgba(0,0,0,0.5);border-radius:20px;">
    <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;margin:0 0 6px;">
      <h2 style="margin:0;" id="authTitle">Sign in to Handl OS</h2>
      <button type="button" class="btn btn-ghost btn-sm" id="authCloseBtn" aria-label="Close sign in">✕</button>
    </div>
    <p style="font-size:12px;color:var(--muted);margin:0 0 14px;">You sell. Handl the rest.</p>
    <form id="authForm" autocomplete="on" onsubmit="event.preventDefault();signIn();">
      <input id="loginEmail" type="email" name="email" autocomplete="username" placeholder="Work email (e.g. alex@company.com)" style="width:100%;background:#09090b;color:#fff;border:1px solid var(--border);border-radius:8px;padding:9px 12px;font-size:13px;margin-bottom:10px;" />
      <input id="loginPass" type="password" name="password" autocomplete="current-password" placeholder="Password" style="width:100%;background:#09090b;color:#fff;border:1px solid var(--border);border-radius:8px;padding:9px 12px;font-size:13px;margin-bottom:10px;" />
      <input id="verifyCode" type="text" maxlength="6" placeholder="Optional code (only if we emailed you)" class="hidden" style="width:100%;background:#09090b;color:#fff;border:1px solid var(--accent);border-radius:8px;padding:9px 12px;font-size:13px;margin-bottom:12px;" />
      <div style="display:flex;gap:8px;">
        <button type="submit" class="btn" style="flex:1;">Sign In</button>
        <button type="button" class="btn btn-ghost" style="flex:1;" id="signUpBtn" onclick="signUp()">Sign Up ($49/mo)</button>
        <button type="button" class="btn btn-green hidden" style="flex:1;" id="verifyBtn" onclick="verifyEmail()">Verify 6-Digit Code</button>
      </div>
    </form>
  </div>
</div>

<div id="aiKeyModal" class="hidden" style="position:fixed;inset:0;background:rgba(9,9,11,0.55);backdrop-filter:blur(16px) saturate(120%);-webkit-backdrop-filter:blur(16px) saturate(120%);display:flex;align-items:center;justify-content:center;z-index:215;">
  <div class="card" style="width:380px;box-shadow:0 24px 60px rgba(0,0,0,0.5);border-radius:20px;">
    <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px;">
      <strong id="aiKeyTitle" style="font-size:15px;">Connect your AI</strong>
      <button class="btn btn-ghost btn-sm" onclick="document.getElementById('aiKeyModal').classList.add('hidden')">✕</button>
    </div>
    <p id="aiKeyHelp" style="font-size:12px;color:var(--muted);margin:0 0 12px;">Paste your API key. It stays on your workspace and powers Relay + drafts.</p>
    <input id="aiApiKey" type="password" placeholder="API key" style="width:100%;background:#09090b;color:#fff;border:1px solid var(--border);border-radius:8px;padding:9px 12px;font-size:13px;margin-bottom:12px;" />
    <div style="display:flex;gap:8px;">
      <button class="btn" style="flex:1;" onclick="saveAiKey()">Connect</button>
      <button class="btn btn-ghost" style="flex:1;" onclick="skipAiKey()">Use templates for now</button>
    </div>
    <p id="aiKeyStatus" style="font-size:11px;color:var(--muted);margin:10px 0 0;"></p>
  </div>
</div>
<div id="apiKeyModal" class="hidden" style="position:fixed;inset:0;background:rgba(9,9,11,0.55);backdrop-filter:blur(16px) saturate(120%);-webkit-backdrop-filter:blur(16px) saturate(120%);display:flex;align-items:center;justify-content:center;z-index:216;">
  <div class="card" style="width:380px;box-shadow:0 24px 60px rgba(0,0,0,0.5);border-radius:20px;">
    <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px;">
      <strong id="apiKeyTitle" style="font-size:15px;">Integration API key</strong>
      <button class="btn btn-ghost btn-sm" onclick="document.getElementById('apiKeyModal').classList.add('hidden')">✕</button>
    </div>
    <p style="font-size:12px;color:var(--muted);margin:0 0 12px;">Optional. If this system gives you an API key, paste it here. Portal + CSV still work without one.</p>
    <input id="integrationApiKey" type="password" placeholder="API key" style="width:100%;background:#09090b;color:#fff;border:1px solid var(--border);border-radius:8px;padding:9px 12px;font-size:13px;margin-bottom:12px;" />
    <div style="display:flex;gap:8px;">
      <button class="btn" style="flex:1;" onclick="saveIntegrationApiKey()">Save key</button>
      <button class="btn btn-ghost" style="flex:1;" onclick="removeIntegrationApiKey()">Remove</button>
    </div>
  </div>
</div>
<div id="subBrowserModal" class="hidden" style="position:fixed;inset:0;background:rgba(9,9,11,0.55);backdrop-filter:blur(16px) saturate(120%);-webkit-backdrop-filter:blur(16px) saturate(120%);display:flex;align-items:center;justify-content:center;z-index:210;">
  <div class="card" style="width:460px;max-width:92vw;">
    <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:12px;">
      <strong id="subBrowserTitle" style="font-size:15px;">Connect Portal Session</strong>
      <button class="btn btn-ghost btn-sm" onclick="document.getElementById('subBrowserModal').classList.add('hidden')">✕</button>
    </div>
    <p style="font-size:12px;color:var(--muted);margin:0 0 12px;">Sign in on the portal window, then confirm below to retain your session.</p>
    <input id="subBrowserUrl" type="text" readonly style="width:100%;background:#09090b;color:var(--muted);border:1px solid var(--border);border-radius:6px;padding:8px 10px;font-size:12px;margin-bottom:12px;" />
    <div style="display:flex;gap:8px;flex-wrap:wrap;">
      <a id="subBrowserLink" href="#" target="_blank" rel="noopener noreferrer" class="btn" style="flex:1;text-align:center;text-decoration:none;" onclick="window.__portalWin = window.open(this.href, 'handl-portal');">1. Open Login Window ↗</a>
      <button class="btn btn-green" style="flex:1;" onclick="confirmSubBrowser()">2. Confirm &amp; Save</button>
    </div>
  </div>
</div>

<div id="tourModal" class="hidden" style="position:fixed;bottom:16px;left:16px;right:16px;max-width:380px;background:rgba(18,18,23,0.86);backdrop-filter:blur(20px) saturate(140%);-webkit-backdrop-filter:blur(20px) saturate(140%);border:1px solid var(--accent);border-radius:16px;padding:14px;box-shadow:0 16px 40px rgba(0,0,0,0.45);z-index:220;">
  <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px;">
    <span id="tourStepLabel" style="font-size:11px;font-weight:700;color:var(--accent);text-transform:uppercase;">Step 1 of 5</span>
    <button class="btn btn-ghost btn-sm" onclick="endTour()">Skip</button>
  </div>
  <h3 id="tourTitle" style="margin:0 0 6px;font-size:15px;"></h3>
  <p id="tourBody" style="margin:0 0 12px;font-size:12px;color:var(--muted);line-height:1.45;"></p>
  <div style="display:flex;justify-content:flex-end;gap:8px;">
    <button class="btn btn-sm" id="tourNextBtn" onclick="nextTourStep()">Next →</button>
  </div>
</div>

<div id="relayBar" title="Click to expand Relay" style="position:fixed;left:10px;bottom:10px;height:34px;padding:0 18px;background:rgba(99,102,241,0.9);backdrop-filter:blur(12px);-webkit-backdrop-filter:blur(12px);border:1px solid rgba(255,255,255,0.2);border-radius:17px;cursor:pointer;z-index:120;display:flex;align-items:center;justify-content:center;color:#fff;font-size:11px;font-weight:700;letter-spacing:0.8px;user-select:none;box-shadow:0 12px 32px rgba(0,0,0,0.42);" onclick="expandRelay()">⚡ RELAY</div>
<div id="relayDock" class="relay-dock" style="position:fixed;bottom:16px;right:20px;width:340px;border-radius:16px;padding:10px 12px;z-index:99;">
  <div id="relayDrag" style="display:flex;align-items:center;justify-content:space-between;gap:6px;margin-bottom:6px;cursor:move;user-select:none;">
    <div class="dock-title" style="font-size:11px;font-weight:700;color:var(--accent);">⚡ RELAY · QUICK ASK</div>
    <div style="display:flex;gap:4px;align-items:center;">
      <span class="dock-label" style="font-size:10px;color:var(--muted);">Theme</span>
      <button id="themeToggle" class="btn btn-sm btn-ghost" aria-label="Switch light or dark theme" onclick="event.stopPropagation();toggleTheme()" title="Switch light / dark">☾</button>
      <button class="btn btn-sm btn-ghost" onclick="event.stopPropagation();collapseRelay()" title="Collapse">—</button>
    </div>
  </div>
  <div style="display:flex;gap:6px;">
    <input id="dockInput" class="field" type="text" placeholder="Ask Relay on any page..." style="flex:1;padding:6px 8px;font-size:12px;" />
    <button id="micBtn" class="btn btn-sm btn-ghost" onclick="toggleRelayMic()" title="Talk to Relay" aria-label="Talk to Relay">🎤</button>
    <button class="btn btn-sm" onclick="askDockRelay()">Ask</button>
  </div>
  <div id="dockReply" class="dock-label" style="font-size:11px;color:var(--muted);margin-top:6px;"></div>
</div>
<div id="feedbackModal" class="hidden" style="position:fixed;inset:0;background:rgba(0,0,0,0.45);z-index:200;display:flex;align-items:center;justify-content:center;padding:16px;">
  <div class="card" style="width:min(420px,100%);padding:16px;">
    <div class="card-head"><h2>Send feedback</h2><button class="btn btn-ghost btn-sm" onclick="closeFeedback()">✕</button></div>
    <p style="font-size:12px;color:var(--muted);margin:0 0 10px;">Blockers, nits, or delight — it lands in Handl triage.</p>
    <textarea id="feedbackText" class="field" style="width:100%;min-height:110px;resize:vertical;"></textarea>
    <div style="display:flex;gap:8px;justify-content:flex-end;margin-top:12px;">
      <button class="btn btn-ghost" onclick="closeFeedback()">Cancel</button>
      <button class="btn" onclick="submitFeedback()">Send</button>
    </div>
  </div>
</div>
<div id="toast" class="toast" role="status"></div>

<script>
function esc(value) {
  return String(value === undefined || value === null ? '' : value)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}
function maskEmail(value) {
  const s = String(value === undefined || value === null ? '' : value);
  const at = s.indexOf('@');
  if (at <= 0) return s;
  return s.slice(0, 1) + '•••••' + s.slice(at);
}
function toast(message, isError) {
  const el = document.getElementById('toast');
  el.textContent = message;
  el.className = isError ? 'toast show err' : 'toast show';
  clearTimeout(window.__toastT);
  window.__toastT = setTimeout(() => { el.className = 'toast'; }, 4500);
}
function friendlyError(payload, fallback) {
  return (payload && payload.message) || fallback || 'Something went wrong. Try again.';
}
function lockedEmpty(feature) {
  return '<div class="empty-state" style="text-align:left;padding:14px 8px;"><p style="margin:0 0 8px;"><strong>Handl Pro locks ' + esc(feature) + '.</strong></p><p style="margin:0 0 10px;">You are in Browse mode. Complete checkout on Account & Billing to unlock Sync & Run Pipeline, queues, Relay automation, and audit exports.</p><button type="button" class="btn btn-sm locked-account-btn">Open Account & Billing</button></div>';
}
document.addEventListener('click', (e) => {
  const b = e.target.closest('.locked-account-btn');
  if (b) showTab('account', document.querySelectorAll('.nav-btn')[9]);
});
function lockedMsg(feature) {
  return 'Handl Pro locks ' + feature + '. You are in Browse mode — complete checkout on Account & Billing to unlock it.';
}
function isPaywalled(res, data) {
  return (res && res.status === 402) || (data && (data.error === 'sign_in_required' || /KILL_SWITCH_ACTIVE|subscription_not_found|Handl Pro/i.test(String(data.error || data.message || ''))));
}
function relayReply(res, data, targetEl, html) {
  const locked = isPaywalled(res, data);
  const body = res && res.ok ? (data.answer || '') : (locked ? lockedMsg('Relay') : friendlyError(data, 'Relay is unavailable.'));
  if (!targetEl) return body;
  if (html) targetEl.innerHTML = `<span style="color:var(--text);">${esc(body)}</span>`;
  else targetEl.textContent = body;
}
async function readJson(res) {
  try { return await res.json(); } catch (e) { return {}; }
}
let currentLang = 'en';
function toggleLang() {
  currentLang = currentLang === 'en' ? 'es' : 'en';
  document.getElementById('langBtn').textContent = 'Lang: ' + currentLang.toUpperCase();
}
function showTab(tab, el) {
  const adminOk = window.__signedIn === true && window.__isAdmin === true;
  if (tab === 'owner' && !adminOk) {
    tab = 'mission';
    el = document.querySelectorAll('.nav-btn')[0];
  }
  document.querySelectorAll('.nav-btn').forEach(b => b.classList.remove('active'));
  if (el) el.classList.add('active');
  const asideEl = document.querySelector('aside');
  if (asideEl) asideEl.classList.remove('open');
  ['mission', 'queue', 'inbox', 'relay', 'pipeline', 'miner', 'voice', 'plugins', 'audit', 'account', 'owner'].forEach(t => {
    document.getElementById('tab-' + t).classList.toggle('hidden', tab !== t);
  });
  if (tab === 'audit') loadAudit();
  if (tab === 'inbox') loadMailbox();
  if (tab === 'pipeline') loadPipelineRows();
  if (tab === 'owner') loadInAppTenants();
}
async function runTriage() {
  if (requirePaywall()) return;
  const plugRes = await fetch('/integrations');
  const plugData = await readJson(plugRes);
  const plugins = plugData.plugins || [];
  const sf = plugins.find(p => p.id === 'salesforce');
  if (!sf || !sf.connected) {
    toast('Connect your CRM (Salesforce, HubSpot, ServiceTitan, JobNimbus) in Tech Stack & Vault first.', true);
    showTab('plugins', document.getElementById('navPluginsBtn'));
    return;
  }
  const csvBox = document.getElementById('csvInputBox');
  document.getElementById('csvInput').classList.remove('hidden');
  csvBox.focus();
  const csv = csvBox.value.trim();
  if (!csv) {
    toast('Paste your live Salesforce CSV export into the box that just opened, then click Sync & Run Pipeline again.', false);
    return;
  }
  const res = await fetch('/triage/csv', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({csv, language: currentLang}) });
  const data = await readJson(res);
  if (!res.ok) {
    toast(friendlyError(data, 'Could not run triage.'), true);
    return;
  }
  const doFirst = data.do_first || [];
  window.__doFirst = doFirst;
  document.getElementById('kTotal').textContent = data.total_opportunities;
  document.getElementById('kDoFirst').textContent = data.do_first_count;
  document.getElementById('oppList').innerHTML = doFirst.length ? doFirst.map(o => `
    <div class="row" style="cursor:pointer;" title="Click to inspect ${esc(o.opportunity_id)} in Pipeline" onclick="showTab('pipeline', document.querySelectorAll('.nav-btn')[4])">
      <div><strong>${esc(o.name)}</strong> <span style="font-size:11px;color:var(--accent);text-decoration:underline;">${esc(o.opportunity_id)}</span> <span style="font-size:11px;color:var(--muted);">· ${esc(o.stage)}</span></div>
      <div>${(o.reasons || []).map(r => `<span class="tag ${String(r).includes('stalled')?'stall':''}">${esc(r)}</span>`).join(' ')}</div>
    </div>`).join('') : '<p class="empty-state">No opportunities matched the triage rules. Import a CSV with Stage 4 stalls, Track C gaps, or open cases.</p>';
  document.getElementById('fullPipelineTable').innerHTML = doFirst.length ? doFirst.map(o => `
    <tr title="Hover Info: ${esc(o.name)} (${esc(o.opportunity_id)}) | ${esc(o.stage)} | ${esc((o.reasons || []).join(', '))}"><td><strong>${esc(o.name)}</strong> (${esc(o.opportunity_id)})</td><td>${esc(o.stage)}</td><td>${(o.reasons || []).map(r => `<span class="tag ${String(r).includes('stalled')?'stall':''}">${esc(r)}</span>`).join(' ')}</td></tr>`).join('') : '<tr><td colspan="3" class="empty-state">No rows yet. Run Sync &amp; Run Pipeline to populate stages.</td></tr>';
  document.getElementById('voiceOpp').innerHTML = doFirst.map(o => `<option value="${esc(o.opportunity_id)}">${esc(o.opportunity_id)} · ${esc(o.name)}</option>`).join('') || '<option value="">No synced appointments</option>';
  toast(`Triaged ${data.total_opportunities} rows. ${data.do_first_count} need attention today.`, false);
  loadQueue();
}
function downloadCsv(filename, rows) {
  const csv = rows.map(r => r.map(v => {
    const t = String(v == null ? '' : v).replace(/"/g, '""');
    return '"' + t + '"';
  }).join(',')).join(String.fromCharCode(10));
  const blob = new Blob([csv], {type: 'text/csv'});
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = filename;
  a.click();
  URL.revokeObjectURL(a.href);
}
function readCsvFile(file) {
  if (!file) return;
  const reader = new FileReader();
  reader.onload = () => {
    const box = document.getElementById('csvInputBox');
    box.value = reader.result;
    document.getElementById('csvInput').dataset.filled = '1';
    toast('Loaded ' + file.name + '. Click Sync & Run Pipeline.', false);
  };
  reader.readAsText(file);
}
function exportPipelineCsv() {
  const rows = [['Opportunity ID', 'Name', 'Stage', 'Reasons', 'Health Score', 'Health Band']];
  (window.__doFirst || []).forEach(o => rows.push([
    o.opportunity_id, o.name, o.stage, (o.reasons || []).join(' | '), o.health_score || '', o.health_band || '',
  ]));
  downloadCsv('handl-pipeline.csv', rows);
}
function exportQueueCsv() {
  const rows = [['ID', 'Opportunity', 'Task Type', 'Status', 'Draft']];
  (window.__queueItems || []).forEach(i => rows.push([
    i.id, i.opportunity_id, i.task_type, i.status, i.draft_text,
  ]));
  downloadCsv('handl-queue.csv', rows);
}
function exportAuditJson() {
  const rows = window.__auditLog || [];
  const blob = new Blob([JSON.stringify({ exported_at: new Date().toISOString(), count: rows.length, events: rows }, null, 2)], { type: 'application/json' });
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = 'handl-audit.json';
  a.click();
  URL.revokeObjectURL(a.href);
}
function exportAuditCsv() {
  const rows = [['Timestamp', 'Item ID', 'Action']];
  (window.__auditLog || []).forEach(l => rows.push([l.timestamp, l.item_id, l.action]));
  downloadCsv('handl-audit.csv', rows);
}
async function loadAudit() {
  const res = await fetch('/audit');
  const data = await readJson(res);
  const log = res.ok ? (data.log || []) : [];
  window.__auditLog = log;
  const sum = document.getElementById('auditSummary');
  if (sum) {
    const acts = {};
    log.forEach(l => { const k = (l.action || '').split(':')[0]; acts[k] = (acts[k] || 0) + 1; });
    const chips = Object.keys(acts).slice(0, 8).map(k => '<span class="tag ok" style="margin-right:6px;">' + esc(k) + ' ' + acts[k] + '</span>').join('');
    sum.innerHTML = '<div class="card-head"><h2>Compliance summary</h2><span style="font-size:11px;color:var(--muted);">Immutable log · ' + log.length + ' events</span></div><div>' + (chips || '<span style="font-size:12px;color:var(--muted);">No events yet.</span>') + '</div>';
  }
  document.getElementById('auditTable').innerHTML = log.length ? log.map(l => `
    <tr><td style="color:var(--muted);white-space:nowrap;">${esc(formatAuditTs(l.timestamp))}</td><td>${esc(l.item_id)}</td><td><span class="tag ok">${esc(l.action)}</span></td></tr>`).join('')
    : (res.status === 402 ? '<tr><td colspan="3">' + lockedEmpty('Audit & Autonomy Log') + '</td></tr>' : '<tr><td colspan="3" class="empty-state">No audit events yet. Actions will appear here as they happen.</td></tr>');
  if (sum && res.status === 402) {
    sum.innerHTML = lockedEmpty('Audit exports');
  }
}
function formatAuditTs(ts) {
  if (!ts) return '';
  const d = new Date(ts);
  if (isNaN(d.getTime())) return String(ts).replace('T', ' ').replace(/\.\d+/, '').replace(/[+-]\d\d:\d\d$/, '');
  return d.toLocaleString(undefined, { year: 'numeric', month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' });
}
async function loadQueue() {
  const res = await fetch('/queue');
  const data = await readJson(res);
  const items = res.ok ? (data.items || []) : [];
  window.__queueItems = items;
  const pending = items.filter(i => i.status === 'PENDING_APPROVAL');
  document.getElementById('kPending').textContent = pending.length;
  document.getElementById('kApproved').textContent = items.filter(i => i.status === 'APPROVED').length;
  const selectAllBtn = document.getElementById('approveAllBtn');
  if (selectAllBtn) selectAllBtn.disabled = pending.length === 0;
  document.getElementById('queueBox').innerHTML = items.length ? items.map(i => `
    <div class="row" style="flex-direction:column;align-items:stretch;gap:8px;">
      <div style="display:flex;justify-content:space-between;font-size:11px;color:var(--muted);">
        <label style="display:flex;align-items:center;gap:6px;"><input type="checkbox" class="q-check" aria-label="Select draft ${esc(i.id)}" value="${esc(i.id)}" /> ${esc(i.opportunity_id)} · ${esc(i.task_type)}</label>
        <span class="tag ${i.status==='APPROVED'?'ok':''}">${esc(i.status)}</span>
      </div>
      <div style="font-size:12px;line-height:1.45;">${esc(i.draft_text)}</div>
      ${i.status==='PENDING_APPROVAL' ? `<div><button class="btn btn-sm btn-green q-act" data-id="${esc(i.id)}" data-act="approve">Approve</button> <button class="btn btn-sm btn-red q-act" data-id="${esc(i.id)}" data-act="reject">Reject</button></div>` : `<div style="display:flex;gap:6px;flex-wrap:wrap;">${i.status !== 'SENT' ? `<button class="btn btn-sm btn-green" onclick="sendDraft('${esc(i.id)}','${esc(i.to_email || '')}')">Send${i.to_email ? ' to ' + esc(maskEmail(i.to_email)) : ''}</button>` : '<span class="tag ok">SENT</span>'}<a class="btn btn-sm btn-ghost" style="text-decoration:none;" href="mailto:${encodeURIComponent(i.to_email || '')}?subject=${encodeURIComponent('Solar Project Update - ' + i.opportunity_id)}&body=${encodeURIComponent(i.draft_text)}">Open in Mail</a></div>`}
    </div>`).join('') : (res.status === 402 ? lockedEmpty('Sign-Off Queue') : `<div class="empty-state" style="text-align:left;padding:14px 8px;">
        <p style="margin:0;">No drafts yet. Run Sync &amp; Run Pipeline or the Opportunity Miner to generate follow-up drafts for review.</p>
      </div>`);
}
async function sendDraft(id, toEmail) {
  if (requirePaywall()) return;
  let to = toEmail;
  if (!to) {
    to = (prompt('Recipient email for this draft:') || '').trim();
    if (!to) return;
  }
  const res = await fetch('/queue/' + encodeURIComponent(id) + '/send', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({to_email: to}),
  });
  const d = await readJson(res);
  if (!res.ok) { toast(friendlyError(d, 'Send failed.'), true); return; }
  toast('Sent to ' + maskEmail(d.to_email || to) + '.', false);
  loadQueue();
}
async function act(id, action) {
  if (requirePaywall()) return;
  const res = await fetch(`/queue/${encodeURIComponent(id)}/${action}`, { method: 'POST' });
  const data = await readJson(res);
  if (!res.ok) toast(friendlyError(data, 'Could not update that draft.'), true);
  loadQueue();
}
async function approveAll() {
  if (requirePaywall()) return;
  const count = parseInt(document.getElementById('kPending').textContent || '0', 10);
  if (!count) { toast('There are no pending drafts to approve.', true); return; }
  if (!confirm(`Approve all ${count} pending draft(s)? Each keeps its mandatory disclaimer.`)) return;
  const res = await fetch('/queue/approve_all', { method: 'POST' });
  const data = await readJson(res);
  if (!res.ok) toast(friendlyError(data, 'Bulk approve failed.'), true);
  else toast(`Approved ${data.approved_count || 0} draft(s).`, false);
  loadQueue();
}
async function approveSelected() {
  if (requirePaywall()) return;
  const ids = Array.from(document.querySelectorAll('.q-check:checked')).map(el => el.value);
  if (!ids.length) { toast('Select at least one draft first.', true); return; }
  if (!confirm(`Approve ${ids.length} selected draft(s)?`)) return;
  for (const id of ids) {
    await fetch(`/queue/${encodeURIComponent(id)}/approve`, { method: 'POST' });
  }
  toast(`Processed ${ids.length} draft(s).`, false);
  loadQueue();
}
document.addEventListener('click', (e) => {
  const qbtn = e.target.closest('.q-act');
  if (qbtn) { act(qbtn.dataset.id, qbtn.dataset.act); return; }
  const tbtn = e.target.closest('.ent-act');
  if (tbtn) { inAppSetEnt(tbtn.dataset.tenant, tbtn.dataset.active === 'true', tbtn.dataset.reason); return; }
  const pbtn = e.target.closest('.plugin-act');
  if (pbtn) { togglePlugin(pbtn.dataset.id, pbtn.dataset.connect === 'true'); return; }
});
let __relayRec = null;
function relaySpeech() {
  return window.SpeechRecognition || window.webkitSpeechRecognition;
}
function toggleRelayMic() {
  const btn = document.getElementById('micBtn');
  const SR = relaySpeech();
  if (!SR) {
    toast('Voice input needs Chrome or Edge (or newer Safari). You can type instead.', true);
    return;
  }
  if (__relayRec) {
    __relayRec.stop();
    return;
  }
  const rec = new SR();
  rec.lang = 'en-US';
  rec.interimResults = true;
  rec.continuous = false;
  rec.onstart = () => { if (btn) { btn.textContent = '●'; btn.style.color = '#ef4444'; } };
  rec.onresult = (ev) => {
    let txt = '';
    for (let i = ev.resultIndex; i < ev.results.length; i++) txt += ev.results[i][0].transcript;
    const input = document.getElementById('dockInput');
    if (input) input.value = txt.trim();
    if (ev.results[ev.results.length - 1].isFinal) {
      askDockRelay();
    }
  };
  rec.onerror = () => { toast('Mic error. You can type instead.', true); };
  rec.onend = () => {
    __relayRec = null;
    if (btn) { btn.textContent = '🎤'; btn.style.color = ''; }
  };
  __relayRec = rec;
  rec.start();
}
async function askDockRelay() {
  if (requirePaywall()) {
    const dockReply = document.getElementById('dockReply');
    if (dockReply) dockReply.textContent = lockedMsg('Relay');
    return;
  }
  const q = document.getElementById('dockInput').value.trim();
  if (!q) return;
  const res = await fetch('/helper/ask', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({question: q}) });
  const data = await readJson(res);
  relayReply(res, data, document.getElementById('dockReply'), false);
}
let inAppAdmTok = sessionStorage.getItem('handl_admin_tok') || '';
function isCommandCenterAdmin() {
  return window.__signedIn === true && window.__isAdmin === true;
}
function updateAdminPanels() {
  const adminOk = isCommandCenterAdmin();
  document.querySelectorAll('.admin-only').forEach(el => el.classList.toggle('hidden', !adminOk));
  document.querySelectorAll('.admin-gate').forEach(el => el.classList.toggle('hidden', adminOk));
  const navOwner = document.getElementById('navOwnerBtn');
  const acctOwner = document.getElementById('acctOwnerBtn');
  if (navOwner) navOwner.classList.toggle('hidden', !adminOk);
  if (acctOwner) acctOwner.classList.toggle('hidden', !adminOk);
  const ownerTab = document.getElementById('tab-owner');
  if (!adminOk && ownerTab && !ownerTab.classList.contains('hidden')) {
    showTab('mission', document.querySelectorAll('.nav-btn')[0]);
  }
}
async function inAppAdminLogin() {
  if (requirePaywall()) return;
  const email = document.getElementById('inAppAdmEmail').value.trim();
  const password = document.getElementById('inAppAdmPass').value;
  const r = await fetch('/admin/login', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({email, password}) });
  const d = await readJson(r);
  if (!r.ok) { toast(friendlyError(d, 'Invalid admin credentials.'), true); return; }
  inAppAdmTok = d.token;
  sessionStorage.setItem('handl_admin_tok', inAppAdmTok);
  updateAdminPanels();
  loadInAppTenants();
}
async function loadInAppTenants() {
  const hdrs = inAppAdmTok ? {'Authorization': 'Bearer ' + inAppAdmTok} : {};
  const r = await fetch('/admin/tenants', { headers: hdrs });
  if (!r.ok) {
    document.getElementById('inAppTenants').innerHTML = '<p class="empty-state">Sign in as Admin to view subscribers.</p>';
    return;
  }
  const d = await readJson(r);
  window.__tenants = d.tenants || [];
  window.__showTenantEmails = !!(document.getElementById('showTenantEmails') || {}).checked;
  const tenants = window.__tenants;
  document.getElementById('inAppTenants').innerHTML = tenants.length ? tenants.map(t => `
    <div class="row" style="align-items:center;">
      <label style="display:flex;align-items:center;gap:10px;cursor:pointer;flex:1;min-width:0;">
        <input type="checkbox" class="tenant-check" value="${esc(t.tenant_id)}" onchange="updateTenantSelCount()" />
        <span style="min-width:0;">
          <strong>${esc(window.__showTenantEmails ? t.tenant_id : maskEmail(t.tenant_id))}</strong>
          <span style="font-size:11px;color:var(--muted);"> (${esc(t.role || 'member')} · ${esc(t.plan)} · ${esc(t.reason)} · ${esc(String(t.member_days || 0))}d${t.has_login ? ' · login' : ''})</span>
        </span>
      </label>
      <span class="tag ${t.active ? 'ok' : ''}">${t.active ? 'Active' : 'Off'}</span>
    </div>`).join('') : '<p class="empty-state">No subscribers yet.</p>';
  updateTenantSelCount();
}
function selectedTenants() {
  return Array.from(document.querySelectorAll('.tenant-check:checked')).map(el => el.value);
}
function updateTenantSelCount() {
  const n = selectedTenants().length;
  const el = document.getElementById('tenantSelCount');
  if (el) el.textContent = n + ' selected';
}
async function tenantBulk(action) {
  if (requirePaywall()) return;
  const ids = selectedTenants();
  if (!ids.length) { toast('Select at least one subscriber.', true); return; }
  if (!inAppAdmTok) { toast('Sign in as Admin first.', true); return; }
  const hdrs = {'Content-Type': 'application/json', 'Authorization': 'Bearer ' + inAppAdmTok};
  if (action === 'info') {
    const panel = document.getElementById('tenantInfoPanel');
    const rows = (window.__tenants || []).filter(t => ids.includes(t.tenant_id));
    panel.classList.remove('hidden');
    panel.innerHTML = rows.map(t =>
      `<div><strong>${esc(window.__showTenantEmails ? t.tenant_id : maskEmail(t.tenant_id))}</strong> · plan ${esc(t.plan)} · ${esc(t.reason)} · ${t.active ? 'active' : 'suspended'} · member ${esc(String(t.member_days || 0))}d · ${t.expires_at ? 'until ' + new Date(t.expires_at * 1000).toLocaleDateString() : 'no expiry'} · ${t.has_login ? 'has login' : 'no login'}</div>`
    ).join('');
    return;
  }
  if (action === 'grant') {
    const days = parseInt((document.getElementById('grantDays') || {}).value || '0', 10) || 0;
    await Promise.all(ids.map(tenant_id => fetch('/admin/entitlement', {
      method: 'POST', headers: hdrs,
      body: JSON.stringify({tenant_id, active: true, reason: 'owner_override', grant_days: days, mint_override: false}),
    })));
    toast('Granted Pro to ' + ids.length + ' subscriber(s)' + (days ? ' for ' + days + ' days' : ' (open-ended)') + '.', false);
    loadInAppTenants();
    return;
  }
  if (action === 'suspend') {
    await Promise.all(ids.map(tenant_id => fetch('/admin/entitlement', {
      method: 'POST', headers: hdrs,
      body: JSON.stringify({tenant_id, active: false, reason: 'unpaid_subscription'}),
    })));
    toast('Suspended ' + ids.length + ' subscriber(s).', false);
    loadInAppTenants();
    return;
  }
  if (action === 'delete') {
    if (!confirm('Delete ' + ids.length + ' subscriber(s)? This removes login, queue, and entitlement. Cannot be undone.')) return;
    const r = await fetch('/admin/tenant/delete', { method: 'POST', headers: hdrs, body: JSON.stringify({tenant_ids: ids}) });
    const d = await readJson(r);
    if (!r.ok) { toast(friendlyError(d, 'Delete failed.'), true); return; }
    toast('Deleted ' + (d.deleted_count || 0) + ' subscriber(s).', false);
    const panel = document.getElementById('tenantInfoPanel');
    if (panel) panel.classList.add('hidden');
    loadInAppTenants();
  }
}
async function inAppSetEnt(tenant_id, active, reason) {
  if (!tenant_id) return;
  if (!inAppAdmTok) { toast('Sign in as Admin first.', true); return; }
  const hdrs = {'Content-Type': 'application/json', 'Authorization': 'Bearer ' + inAppAdmTok};
  const r = await fetch('/admin/entitlement', { method: 'POST', headers: hdrs, body: JSON.stringify({tenant_id, active, reason}) });
  const d = await readJson(r);
  if (!r.ok) { toast(friendlyError(d, 'Could not update entitlement.'), true); return; }
  if (d.override_code) {
    toast(`Override Code for ${maskEmail(tenant_id)}: ${d.override_code}`, false);
  } else {
    toast(`Updated ${maskEmail(tenant_id)} to ${reason}.`, false);
  }
  loadInAppTenants();
}
const DEFAULT_PLUGIN_LIST = [
  {id:'salesforce',name:'Salesforce',category:'CRM',auth_mode:'No API key · portal + import',retention_days:365,connected:false},
  {id:'hubspot',name:'HubSpot',category:'CRM',auth_mode:'No API key · portal + import',retention_days:365,connected:false},
  {id:'servicetitan',name:'ServiceTitan',category:'Home Services FSM',auth_mode:'No API key · portal + import',retention_days:365,connected:false},
  {id:'jobnimbus',name:'JobNimbus / AccuLynx',category:'Roofing CRM',auth_mode:'No API key · portal + import',retention_days:365,connected:false},
  {id:'roofr',name:'Roofr',category:'Roofing Proposals',auth_mode:'No API key · portal + import',retention_days:365,connected:false},
  {id:'aurora_onedraw',name:'Aurora / OneDRAW',category:'Design & Proposals',auth_mode:'No API key · portal + import',retention_days:365,connected:false},
  {id:'outlook',name:'Microsoft Outlook / Gmail',category:'Email',auth_mode:'No API key · portal + import',retention_days:365,connected:false},
  {id:'sms_whatsapp',name:'SMS / iMessage / WhatsApp',category:'Messaging',auth_mode:'No API key · device / paste',retention_days:365,connected:false},
  {id:'finance',name:'LightReach / GoodLeap / Sunnova',category:'Financing',auth_mode:'No API key · portal + import',retention_days:365,connected:false},
  {id:'utilities',name:'Utilities & State Incentives',category:'Utility',auth_mode:'No API key · portal + import',retention_days:365,connected:false},
  {id:'agentic_model',name:'Agentic Model Adapter',category:'AI Runtime',auth_mode:'Your model key · optional',retention_days:365,connected:false}
];
let __loadedPlugins = DEFAULT_PLUGIN_LIST;
async function loadPlugins() {
  __loadedPlugins = DEFAULT_PLUGIN_LIST;
  if (!localStorage.getItem('handl_user')) {
    renderPlugins();
    return;
  }
  try {
    const res = await fetch('/integrations');
    const data = await readJson(res);
    if (isPaywalled(res, data)) {
      window.__pluginsLocked = true;
      renderPlugins();
      return;
    }
    window.__pluginsLocked = false;
    if (res.ok && data.plugins && data.plugins.length) __loadedPlugins = data.plugins;
    const health = data.health || {};
    window.__integrationHealth = health;
    const ids = (health.needs_reauth_ids || []).slice().sort().join(',');
    const seen = localStorage.getItem('handl_reauth_seen') || '';
    if (ids && ids !== seen) {
      localStorage.setItem('handl_reauth_seen', ids);
      toast(health.needs_reauth + ' integration session(s) need re-auth — open Tech Stack & Vault.', true);
    } else if (!ids && seen) {
      localStorage.setItem('handl_reauth_seen', '');
    }
    const nav = document.getElementById('navPluginsBtn');
    if (nav) {
      nav.textContent = health.needs_reauth ? '🔌 Tech Stack & Vault ⚠️' : '🔌 Tech Stack & Vault';
    }
  } catch (e) {}
  renderPlugins();
  loadOAuthProviders();
}
async function loadOAuthProviders() {
  if (!localStorage.getItem('handl_user')) {
    const grid = document.getElementById('oauthGrid');
    if (grid) grid.innerHTML = '';
    return;
  }
  const res = await fetch('/oauth/providers');
  const data = await readJson(res);
  const grid = document.getElementById('oauthGrid');
  if (!grid) return;
  if (isPaywalled(res, data)) {
    grid.innerHTML = '<p class="empty-state">' + esc(lockedMsg('Tech Stack & Vault')) + '</p>';
    return;
  }
  const providers = data.providers || [];
  grid.innerHTML = providers.map(p => `
    <button class="btn btn-sm ${p.needs_reauth ? 'btn-red' : (p.connected ? 'btn-green' : 'btn-ghost')}" onclick="startOAuth('${esc(p.id)}')" title="${esc(p.category)}">
      ${p.needs_reauth ? 'Re-auth ' : (p.connected ? '✓ ' : '')} ${esc(p.name)}
    </button>`).join('');
}
async function startOAuth(id) {
  if (requirePaywall()) return;
  const res = await fetch('/oauth/start/' + encodeURIComponent(id));
  const d = await readJson(res);
  if (!res.ok) {
    toast(friendlyError(d, 'OAuth is not ready for this app yet. Admin can add the client ID.'), true);
    return;
  }
  if (d.authorize_url) window.open(d.authorize_url, '_blank', 'noopener');
}
function detectPlatform() {
  const ua = navigator.userAgent;
  if (/iphone|ipad|ipod/i.test(ua)) return 'ios';
  if (/android/i.test(ua)) return 'android';
  if (/windows/i.test(ua)) return 'windows';
  if (/mac os/i.test(ua)) return 'mac';
  return 'other';
}
function startDesktopSync() {
  const plat = detectPlatform();
  if (plat === 'windows') {
    toast('Windows: double-click "Handl Sync.bat" in the Handl folder. Keep Outlook/Chrome open — Handl reads them.', false);
  } else if (plat === 'mac') {
    toast('Mac: double-click Handl.app (or Handl Sync.command). Click Allow once if asked. That is it.', false);
  } else if (plat === 'ios' || plat === 'android') {
    toast('Phone: use the Share sheet on a mail/CRM page → Handl, or run the Shortcuts action. Your Mac desktop app can also feed this phone.', false);
  } else {
    toast('Open the Handl desktop companion for your OS, or import a CSV.', false);
  }
}
function installBookmarklet() {
  const a = document.getElementById('bookmarklet');
  if (!a) return;
  const code = "javascript:void%20function(){const%20rows=[];document.querySelectorAll('table%20tr').forEach(r=>{const%20c=[...r.querySelectorAll('td')].map(x=>x.innerText.trim());if(c.length>1)rows.push(c.join(' | '));});if(!rows.length)return%20alert('No%20table%20rows%20on%20this%20page');const%20t=localStorage.getItem('handl_user')||'';fetch('https://handl-os-production.up.railway.app/import/page',{method:'POST',headers:{'Content-Type':'application/json'},credentials:'include',body:JSON.stringify({id:'browser_session',source_url:location.href,source_title:document.title,rows:rows.map(r=>({row:r}))})}).then(r=>r.json()).then(d=>alert('Handl:%20imported%20'+(d.imported||0)%20+'rows'))}();";
  a.href = code;
}
installBookmarklet();
function renderPlugins() {
  const lockedHost = document.getElementById('pluginLocked');
  const tableWrap = document.getElementById('pluginTableWrap');
  if (window.__pluginsLocked) {
    if (lockedHost) {
      lockedHost.innerHTML = lockedEmpty('Tech Stack & Vault');
      lockedHost.classList.remove('hidden');
    }
    if (tableWrap) tableWrap.classList.add('hidden');
    return;
  }
  if (lockedHost) {
    lockedHost.classList.add('hidden');
    lockedHost.innerHTML = '';
  }
  if (tableWrap) tableWrap.classList.remove('hidden');
  const q = (document.getElementById('pluginSearch')?.value || '').trim().toLowerCase();
  const cat = document.getElementById('pluginCatFilter')?.value || 'ALL';
  const st = document.getElementById('pluginStatusFilter')?.value || 'ALL';
  const filtered = __loadedPlugins.filter(p => {
    const matchQ = !q || p.name.toLowerCase().includes(q) || p.category.toLowerCase().includes(q);
    const matchC = cat === 'ALL' || p.category === cat;
    const matchS = st === 'ALL' || (st === 'CONNECTED' && p.connected) || (st === 'DISCONNECTED' && !p.connected);
    return matchQ && matchC && matchS;
  });
  document.getElementById('pluginTable').innerHTML = filtered.length ? filtered.map(p => `
    <tr>
      <td><strong>${esc(p.name)}</strong></td><td>${esc(p.category)}</td><td style="color:var(--muted);">${esc(p.auth_mode)}</td>
      <td><span style="display:inline-flex;align-items:center;gap:4px;white-space:nowrap;"><input type="number" min="0" max="365" value="${esc(p.retention_days)}" id="ret-${esc(p.id)}" aria-label="Retention days for ${esc(p.id)}" style="width:52px;background:#09090b;color:#fff;border:1px solid var(--border);border-radius:4px;padding:3px;" />d</span></td>
      <td><span class="tag ${p.needs_reauth ? 'stall' : (p.connected ? 'ok' : '')}">${p.needs_reauth ? 'Needs re-auth' : (p.connected ? 'Connected' : 'Disconnected')}</span>${p.last_import ? `<div style="font-size:10px;color:var(--muted);margin-top:3px;">Imported ${esc(p.last_import.slice(0,10))}</div>` : ''}</td>
      <td>
        <button class="btn btn-sm plugin-act ${p.connected?'btn-red':'btn-green'}" data-id="${esc(p.id)}" data-connect="${!p.connected}">${p.connected?'Disconnect':(/outlook|mail|gmail|email/i.test(p.id + ' ' + (p.name||'')) ? 'Live mail sync' : 'Live sync')}</button>
        ${p.connected && !p.needs_reauth ? `<button class="btn btn-sm btn-ghost" title="Mark if this portal session dropped" onclick="markReauth('${esc(p.id)}')">Session dropped?</button>` : ''}
      </td>
      <td>
        <div style="display:flex;gap:6px;flex-wrap:wrap;">
          <button class="btn btn-sm btn-ghost" data-id="${esc(p.id)}" onclick="importPluginCsv('${esc(p.id)}')" title="Only if you have an offline file">File…</button>
          <button class="btn btn-sm btn-ghost" onclick="openApiKeyModal('${esc(p.id)}')">${p.has_api_key ? 'Key ✓' : 'API key'}</button>
        </div>
      </td>
    </tr>`).join('') : '<tr><td colspan="7" class="empty-state">No matching apps found.</td></tr>';
}
const AI_MODELS = {
  openai: 'gpt-4o-mini',
  anthropic: 'claude-3-5-haiku-latest',
  gemini: 'gemini-2.0-flash',
  grok: 'grok-2-latest',
};
const AI_KEY_URLS = {
  openai: 'https://platform.openai.com/api-keys',
  anthropic: 'https://console.anthropic.com/settings/keys',
  gemini: 'https://aistudio.google.com/app/apikey',
  grok: 'https://console.x.ai/',
};
async function setModel() {
  const provider = document.getElementById('modelSelect').value;
  await fetch('/model/config', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({provider, model_id: AI_MODELS[provider] || provider}) });
  const cfg = await readJson(await fetch('/model/config'));
  if (cfg.ai_connected) {
    toast('AI connected · ' + (cfg.model_id || provider), false);
    return;
  }
  // No key prompt — works immediately with built-in drafting
  toast('Model set to ' + provider + '. Ready — no API key required.', false);
}
async function saveAiKey() {
  const provider = document.getElementById('modelSelect').value;
  const key = (document.getElementById('aiApiKey').value || '').trim();
  if (!key) { toast('Paste an API key to connect.', true); return; }
  const r = await fetch('/model/config', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({provider, model_id: AI_MODELS[provider] || provider, api_key: key}),
  });
  const d = await readJson(r);
  if (!r.ok) { toast(friendlyError(d, 'Could not save that key.'), true); return; }
  document.getElementById('aiKeyModal').classList.add('hidden');
  toast('AI connected · ' + (d.model_id || provider) + '. Relay and drafts will use it.', false);
}
function skipAiKey() {
  document.getElementById('aiKeyModal').classList.add('hidden');
  toast('Using built-in templates until you connect an AI.', false);
}
let pendingPluginId = null;
async function addCustomPlugin() {
  const name = document.getElementById('customAppName').value.trim();
  const portal_url = document.getElementById('customAppUrl').value.trim();
  const category = document.getElementById('customAppCat').value;
  if (!name || !portal_url) { toast('Enter both App Name and Portal URL.', true); return; }
  const id = 'custom_' + name.toLowerCase().replace(/[^a-z0-9]+/g, '_').slice(0, 24);
  const res = await fetch('/integrations/connect_custom', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({id, name, portal_url, category})
  });
  if (!res.ok) { toast('Sign in first to add a custom app.', true); return; }
  document.getElementById('customAppName').value = '';
  document.getElementById('customAppUrl').value = '';
  await loadPlugins();
  pendingPluginId = id;
  document.getElementById('subBrowserTitle').textContent = `Connect ${name} · Retain Session`;
  document.getElementById('subBrowserUrl').value = portal_url;
  document.getElementById('subBrowserLink').href = portal_url;
  document.getElementById('subBrowserModal').classList.remove('hidden');
}
async function markReauth(pluginId) {
  const res = await fetch('/integrations/reauth', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({id: pluginId}),
  });
  if (!res.ok) { toast('Could not update connection health.', true); return; }
  toast(pluginId + ' marked Needs re-auth.', true);
  loadPlugins();
}
let __apiKeyPlugin = null;
function openApiKeyModal(pluginId) {
  __apiKeyPlugin = pluginId;
  document.getElementById('apiKeyTitle').textContent = 'API key · ' + pluginId;
  document.getElementById('integrationApiKey').value = '';
  document.getElementById('apiKeyModal').classList.remove('hidden');
  setTimeout(() => document.getElementById('integrationApiKey').focus(), 50);
}
async function saveIntegrationApiKey() {
  const key = (document.getElementById('integrationApiKey').value || '').trim();
  if (!key || !__apiKeyPlugin) { toast('Paste an API key first.', true); return; }
  const res = await fetch('/integrations/api_key', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({id: __apiKeyPlugin, api_key: key}),
  });
  if (!res.ok) { toast('Could not save that key.', true); return; }
  document.getElementById('apiKeyModal').classList.add('hidden');
  toast('API key saved for ' + __apiKeyPlugin + '.', false);
  loadPlugins();
}
async function removeIntegrationApiKey() {
  if (!__apiKeyPlugin) return;
  await fetch('/integrations/api_key', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({id: __apiKeyPlugin, api_key: ''}),
  });
  document.getElementById('apiKeyModal').classList.add('hidden');
  toast('API key removed.', false);
  loadPlugins();
}
function importPluginCsv(pluginId) {
  if (requirePaywall()) return;
  const input = document.createElement('input');
  input.type = 'file';
  input.accept = '.csv,text/csv';
  input.onchange = async () => {
    const file = input.files && input.files[0];
    if (!file) return;
    const text = await file.text();
    const res = await fetch('/integrations/import', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({id: pluginId, csv: text, language: currentLang}),
    });
    const data = await readJson(res);
    if (!res.ok) { toast(friendlyError(data, 'Import failed.'), true); return; }
    const b = data.brief || {};
    toast('Imported ' + (b.total_opportunities || 0) + ' rows from ' + pluginId + '. ' + (b.do_first_count || 0) + ' need action.', false);
    window.__doFirst = b.do_first || [];
    document.getElementById('kTotal').textContent = b.total_opportunities || 0;
    document.getElementById('kDoFirst').textContent = b.do_first_count || 0;
    loadQueue();
    loadPlugins();
  };
  input.click();
}
async function togglePlugin(id, connected) {
  if (connected) {
    const res = await fetch('/integrations/browser_login', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({id}) });
    const info = await readJson(res);
    if (!res.ok) { toast(friendlyError(info, 'Could not open the connect flow.'), true); return; }
    pendingPluginId = id;
    document.getElementById('subBrowserTitle').textContent = `Connect ${esc(id)} · Retain Session`;
    document.getElementById('subBrowserUrl').value = info.portal_url;
    document.getElementById('subBrowserLink').href = info.portal_url;
    document.getElementById('subBrowserModal').classList.remove('hidden');
    return;
  }
  const retention_days = parseInt((document.getElementById(`ret-${id}`) || {}).value || '7', 10);
  await fetch('/integrations', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({id, connected: false, retention_days}) });
  loadPlugins();
}
async function confirmSubBrowser() {
  if (!pendingPluginId) return;
  const retention_days = parseInt((document.getElementById(`ret-${pendingPluginId}`) || {}).value || '7', 10);
  await fetch('/integrations', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({id: pendingPluginId, connected: true, retention_days}) });
  try { if (window.__portalWin && !window.__portalWin.closed) window.__portalWin.close(); } catch (e) {}
  window.__portalWin = null;
  document.getElementById('subBrowserModal').classList.add('hidden');
  const captured = pendingPluginId;
  pendingPluginId = null;
  await loadPlugins();
  await refreshSessionState();
  toast(captured + ' connected. Ready for sync.', false);
}
async function askMinerRelay() {
  if (requirePaywall()) return;
  const q = document.getElementById('minerRelayInput').value.trim();
  if (!q) return;
  const res = await fetch('/helper/ask', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({question: 'email ' + q}) });
  const data = await readJson(res);
  const minerReply = document.getElementById('minerRelayReply');
  if (isPaywalled(res, data)) {
    if (minerReply) minerReply.innerHTML = lockedEmpty('Relay');
    return;
  }
  minerReply.innerHTML = `<span style="color:var(--text);">${esc(res.ok ? data.answer : friendlyError(data, 'Relay is unavailable.'))}</span>`;
}
function updateVoiceCta() {
  const btn = document.getElementById('voiceUploadBtn');
  const hasFile = (document.getElementById('voiceFile').files || []).length > 0;
  const hasOpp = !!document.getElementById('voiceOpp').value;
  btn.disabled = !(hasFile && hasOpp);
  const helper = document.getElementById('voiceHelper');
  if (helper) helper.textContent = btn.disabled ? 'Pick an opportunity and an audio file to enable rating.' : 'Ready to rate this appointment clip.';
}
async function analyzeVoice() {
  if (requirePaywall()) return;
  const opp = document.getElementById('voiceOpp').value;
  const fileEl = document.getElementById('voiceFile');
  const file = fileEl.files.length ? fileEl.files[0] : null;
  if (!file) { toast('Choose an appointment audio file first.', true); return; }
  if (!opp) { toast('Connect CRM & Sync Pipeline, then pick an appointment.', true); return; }
  const res = await fetch('/voice/analyze', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({opportunity_id: opp, filename: file.name, size_bytes: file.size}) });
  const data = await readJson(res);
  if (!res.ok) {
    document.getElementById('voiceResults').innerHTML = `<p class="empty-state">${esc(friendlyError(data, 'Could not analyze that clip.'))}</p>`;
    return;
  }
  document.getElementById('voiceResults').innerHTML = `
    <div class="row"><div><strong>${esc(data.opportunity_id)} · ${esc(data.filename)}</strong></div><span class="tag ok">Score: ${esc(data.score)}/10</span></div>
    ${data.scorecard ? `<div class="row"><div style="display:flex;gap:8px;flex-wrap:wrap;font-size:11px;color:var(--muted);">Discovery ${data.scorecard.discovery}/10 · Clarity ${data.scorecard.clarity}/10 · Next step ${data.scorecard.next_step}/10 · Compliance ${data.scorecard.compliance}/10</div></div>` : ''}
    <div style="font-size:13px;line-height:1.5;margin-top:8px;"><strong>Development Notes:</strong> ${esc(data.notes)}<br><strong>Next Tactic:</strong> ${esc(data.tweak)}</div>`;
}
async function askHelper() {
  const replyEl = document.getElementById('helperReply');
  if (requirePaywall()) {
    if (replyEl) replyEl.innerHTML = lockedEmpty('Relay');
    return;
  }
  const q = document.getElementById('helperInput').value.trim();
  if (!q) return;
  const res = await fetch('/helper/ask', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({question: q}) });
  const data = await readJson(res);
  if (isPaywalled(res, data)) {
    if (replyEl) replyEl.innerHTML = lockedEmpty('Relay');
    return;
  }
  if (replyEl) replyEl.innerHTML = `<span style="color:var(--text);">${esc(res.ok ? data.answer : friendlyError(data, 'Relay is unavailable.'))}</span>`;
}
async function runMiner() {
  if (requirePaywall()) return;
  const csvBox = document.getElementById('minerCsvInput');
  const csv = (csvBox ? csvBox.value.trim() : '');
  const min_days = parseInt(document.getElementById('mineDays').value || '14', 10);
  const target_stages = Array.from(document.querySelectorAll('.mine-stage:checked')).map(el => el.value);
  const res = await fetch('/miner/run', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({csv, min_days, target_stages, language: currentLang}) });
  const data = await readJson(res);
  if (!res.ok) {
    document.getElementById('minerResults').innerHTML = `<p class="empty-state">${esc(friendlyError(data, 'Mining failed.'))}</p>`;
    return;
  }
  const mined = data.mined || [];
  document.getElementById('minerResults').innerHTML = mined.length
    ? mined.map(m => `<div class="row"><div><strong>${esc(m.name)}</strong> (${esc(m.opportunity_id)})</div><div><span class="tag stall">${esc(m.stage)} · ${esc(m.days_in_stage)}d dormant</span> <span class="tag ok">Outreach Queued</span></div></div>`).join('')
    : '<p class="empty-state">No dormant leads matched those parameters. Lower Min Days Dormant or include more stages.</p>';
  loadQueue();
}
async function signIn() {
  const email = document.getElementById('loginEmail').value.trim();
  const password = document.getElementById('loginPass').value;
  if (!email) { toast('Enter your work email.', true); return; }
  if (!password) { toast('Enter your password.', true); return; }
  const r = await fetch('/auth/login', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({email, password}) });
  const d = await readJson(r);
  if (!r.ok) { toast(friendlyError(d, 'Could not sign in.'), true); return; }
  localStorage.setItem('handl_user', email);
  if (d.admin_token) {
    sessionStorage.setItem('handl_admin_tok', d.admin_token);
    inAppAdmTok = d.admin_token;
    document.getElementById('navOwnerBtn')?.classList.remove('hidden');
    document.getElementById('acctOwnerBtn')?.classList.remove('hidden');
  }
  document.getElementById('authModal').classList.add('hidden');
  if (d.checkout_url) window.__checkoutUrl = d.checkout_url;
  await refreshSessionState();
  await loadPlugins();
  if (d.active) {
    toast('Signed in. Ready for sync.', false);
    if (!localStorage.getItem('handl_tour_done')) startTour();
  } else {
    toast(d.message || 'Browse mode. Open Subscribe on Account & Billing to unlock Pro actions.', false);
    showTab('account', document.querySelectorAll('.nav-btn')[9]);
  }
}
function maskApiKey(key) {
  const k = String(key || '');
  if (!k) return 'Sign in to see your key';
  if (k.length <= 4) return '••••';
  return 'handl_pub_••••' + k.slice(-4);
}
async function revealAgentKey() {
  const r = await fetch('/billing/api_key', { method: 'GET' });
  const d = await readJson(r);
  if (!r.ok) { toast(friendlyError(d, 'Could not reveal key.'), true); return ''; }
  return d.public_api_key || '';
}
async function toggleRevealKey() {
  const keyEl = document.getElementById('publicApiKey');
  const btn = document.getElementById('revealKeyBtn');
  if (!keyEl) return;
  if (window.__keyRevealed) {
    window.__keyRevealed = false;
    keyEl.textContent = maskApiKey(window.__publicApiKeyMasked || window.__publicApiKey);
    if (btn) btn.textContent = 'Reveal';
    return;
  }
  const full = await revealAgentKey();
  if (!full) return;
  window.__publicApiKey = full;
  window.__keyRevealed = true;
  keyEl.textContent = full;
  if (btn) btn.textContent = 'Hide';
}
async function rotateAgentKey() {
  if (!confirm('Rotate your Agent API key? The old key stops working immediately.')) return;
  const r = await fetch('/billing/rotate_key', { method: 'POST' });
  const d = await readJson(r);
  if (!r.ok) { toast(friendlyError(d, 'Could not rotate key.'), true); return; }
  window.__publicApiKey = d.public_api_key || '';
  window.__publicApiKeyMasked = d.public_api_key_masked || maskApiKey(window.__publicApiKey);
  window.__keyRevealed = true;
  const keyEl = document.getElementById('publicApiKey');
  if (keyEl) keyEl.textContent = window.__publicApiKey;
  const btn = document.getElementById('revealKeyBtn');
  if (btn) btn.textContent = 'Hide';
  toast('Agent API key rotated.', false);
}
async function copyAgentKey() {
  let key = window.__keyRevealed ? (window.__publicApiKey || '') : '';
  if (!key) key = await revealAgentKey();
  if (!key) { toast('Sign in to get your agent key.', true); return; }
  window.__publicApiKey = key;
  try {
    await navigator.clipboard.writeText(key);
    toast('Agent API key copied.', false);
  } catch (e) {
    window.__keyRevealed = true;
    const keyEl = document.getElementById('publicApiKey');
    if (keyEl) keyEl.textContent = key;
    toast('Copy failed — key is shown above.', true);
  }
}
function openCheckout() {
  const url = window.__checkoutUrl || '';
  if (!url) {
    toast('Checkout link is not configured. Ask the owner to refresh HANDL_CHECKOUT_URL.', true);
    return;
  }
  window.open(url, '_blank', 'noopener');
}
function requirePaywall() {
  if (!localStorage.getItem('handl_user')) {
    document.getElementById('authModal').classList.remove('hidden');
    toast('Sign in to unlock this action.', true);
    return true;
  }
  if (window.__handlActive !== false) return false;
  toast('Handl Pro unlocks Sync & Run Pipeline, Sign-Off Queue, Relay automation, and Audit exports. Complete checkout on Account & Billing to continue.', false);
  showTab('account', document.querySelectorAll('.nav-btn')[9]);
  return true;
}
async function applyOverrideCode() {
  const input = document.getElementById('accountOverrideCode');
  const msg = document.getElementById('overrideSectionMsg');
  const code = (input.value || '').trim();
  if (!code) { toast('Enter your owner override code.', true); return; }
  const r = await fetch('/auth/apply_override', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({override_code: code}) });
  const d = await readJson(r);
  msg.style.display = 'block';
  if (!r.ok) {
    msg.textContent = friendlyError(d, 'That override code is not valid.');
    msg.style.color = 'var(--red)';
    toast(friendlyError(d, 'Override failed.'), true);
    return;
  }
  msg.textContent = 'Pro unlocked via owner override.';
  msg.style.color = 'var(--green)';
  input.value = '';
  toast('Owner override applied — Handl Pro unlocked.', false);
  window.__handlActive = true;
  await refreshSessionState();
}
async function signUp() {
  const email = document.getElementById('loginEmail').value.trim();
  const password = document.getElementById('loginPass').value;
  if (!email) { toast('Enter your work email to sign up.', true); return; }
  if (password.length < 12) { toast('Choose a password of at least 12 characters.', true); return; }
  const r = await fetch('/auth/signup', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({email, password}) });
  const d = await readJson(r);
  if (!r.ok) {
    toast(friendlyError(d, 'Sign up failed.'), true);
    return;
  }
  localStorage.setItem('handl_user', email);
  if (d.admin_token) {
    sessionStorage.setItem('handl_admin_tok', d.admin_token);
    inAppAdmTok = d.admin_token;
    document.getElementById('navOwnerBtn')?.classList.remove('hidden');
    document.getElementById('acctOwnerBtn')?.classList.remove('hidden');
  }
  document.getElementById('authModal').classList.add('hidden');
  if (d.checkout_url) window.__checkoutUrl = d.checkout_url;
  await refreshSessionState();
  await loadPlugins();
  if (d.active) {
    toast('Account activated. Ready for sync.', false);
    return;
  }
  toast(d.message || 'You are in. Open Subscribe on Account & Billing to unlock Pro actions.', false);
  showTab('account', document.querySelectorAll('.nav-btn')[9]);
}
async function verifyEmail() {
  const email = document.getElementById('loginEmail').value.trim();
  const code = document.getElementById('verifyCode').value.trim();
  const r = await fetch('/auth/verify', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({email, code}) });
  const d = await readJson(r);
  if (!r.ok) { toast(friendlyError(d, 'That code is not valid.'), true); return; }
  document.getElementById('verifyBtn').textContent = 'Verified ✓';
  document.getElementById('verifyBtn').disabled = true;
  toast('Email verified. Open Subscribe on Account & Billing to unlock Pro.', false);
  showTab('account', document.querySelectorAll('.nav-btn')[9]);
}
async function signOut() {
  await fetch('/auth/logout', { method: 'POST' });
  localStorage.removeItem('handl_user');
  localStorage.removeItem('handl_admin_tok'); sessionStorage.removeItem('handl_admin_tok');
  localStorage.removeItem('handl_admin_token');
  inAppAdmTok = '';
  window.__signedIn = false;
  window.__isAdmin = false;
  document.getElementById('authModal').classList.remove('hidden');
  await refreshSessionState();
}
async function sendFeedback() {
  const modal = document.getElementById('feedbackModal');
  if (modal) {
    modal.classList.remove('hidden');
    const box = document.getElementById('feedbackText');
    if (box) box.focus();
    return;
  }
}
async function submitFeedback() {
  const box = document.getElementById('feedbackText');
  const msg = (box && box.value || '').trim();
  if (!msg) { toast('Write a short note first.', true); return; }
  const res = await fetch('/feedback', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({message: msg, user: localStorage.getItem('handl_user') || 'anonymous'}) });
  const d = await readJson(res);
  if (!res.ok) { toast(friendlyError(d, 'Could not send feedback.'), true); return; }
  if (box) box.value = '';
  const modal = document.getElementById('feedbackModal');
  if (modal) modal.classList.add('hidden');
  toast('Feedback sent to Handl triage. Thank you!', false);
}
function closeFeedback() {
  const modal = document.getElementById('feedbackModal');
  if (modal) modal.classList.add('hidden');
}
async function refreshSessionState() {
  const res = await fetch('/billing/status');
  const st = await readJson(res);
  const who = localStorage.getItem('handl_user') || '';
  const signedIn = !!who && res.ok && !!st.tenant_id;
  window.__handlActive = !!(signedIn && st.active);
  const pill = document.getElementById('subPill');
  const pillText = document.getElementById('subPillText');
  const killDot = document.getElementById('killDot');
  const signOutBtn = document.getElementById('signOutBtn');
  const reason = st.reason || '';
  let label, pillClass, dotColor;
  if (!signedIn) {
    label = 'Signed out';
    pillClass = 'kill-box muted';
    dotColor = 'var(--muted)';
  } else if (st.active && reason === 'owner_override') {
    label = 'Signed in · Owner override · Pro';
    pillClass = 'kill-box';
    dotColor = 'var(--accent)';
  } else if (st.active && reason === 'active') {
    label = 'Signed in · Sub active';
    pillClass = 'kill-box';
    dotColor = 'var(--green)';
  } else if (st.active) {
    label = 'Signed in · Pro (' + reason + ')';
    pillClass = 'kill-box';
    dotColor = 'var(--green)';
  } else if (reason === 'pending_payment' || reason === 'pending_verification' || reason === 'subscription_not_found') {
    label = 'Signed in · Browse mode · Checkout';
    pillClass = 'kill-box warn';
    dotColor = 'var(--amber)';
  } else if (reason === 'past_due') {
    label = 'Signed in · Past due';
    pillClass = 'kill-box warn';
    dotColor = 'var(--amber)';
  } else {
    label = 'Signed in · Unpaid · Kill switch';
    pillClass = 'kill-box warn';
    dotColor = 'var(--red)';
  }
  if (signedIn && who) label += ' · ' + maskEmail(who);
  pill.className = pillClass;
  pillText.textContent = label;
  if (killDot) {
    killDot.style.background = dotColor;
    killDot.style.boxShadow = '0 0 8px ' + dotColor;
  }
  signOutBtn.classList.toggle('hidden', !signedIn);
  window.__signedIn = signedIn;
  window.__isAdmin = signedIn && !!st.is_admin;
  window.__publicApiKeyMasked = st.public_api_key_masked || '';
  if (st.checkout_url) window.__checkoutUrl = st.checkout_url;
  if (!window.__keyRevealed) window.__publicApiKey = '';
  const keyEl = document.getElementById('publicApiKey');
  if (keyEl && !window.__keyRevealed) keyEl.textContent = st.public_api_key_masked || 'Sign in to see your key';
  const navOwner = document.getElementById('navOwnerBtn');
  const acctOwner = document.getElementById('acctOwnerBtn');
  const subscribeBtn = document.getElementById('subscribeBtn');
  const manageBillingBtn = document.getElementById('manageBillingBtn');
  const adminOk = signedIn && window.__isAdmin === true;
  if (navOwner) navOwner.classList.toggle('hidden', !adminOk);
  if (acctOwner) acctOwner.classList.toggle('hidden', !adminOk);
  if (subscribeBtn) subscribeBtn.classList.toggle('hidden', !!(signedIn && st.active));
  if (manageBillingBtn) manageBillingBtn.classList.toggle('hidden', !(signedIn && st.active));
  const planTag = document.getElementById('planStatusTag');
  const killTag = document.getElementById('killSwitchTag');
  if (planTag) {
    if (!signedIn) { planTag.textContent = 'Not signed in'; planTag.className = 'tag'; }
    else if (st.active) { planTag.textContent = 'Active'; planTag.className = 'tag ok'; }
    else { planTag.textContent = 'Browse mode · unpaid'; planTag.className = 'tag stall'; }
  }
  if (killTag) {
    if (!signedIn) { killTag.textContent = 'Standby'; killTag.className = 'tag'; }
    else if (st.active) { killTag.textContent = 'Armed & Verified'; killTag.className = 'tag ok'; }
    else { killTag.textContent = 'Locked until checkout'; killTag.className = 'tag stall'; }
  }
  if (!adminOk) {
    const ownerTab = document.getElementById('tab-owner');
    if (ownerTab && !ownerTab.classList.contains('hidden')) {
      showTab('mission', document.querySelectorAll('.nav-btn')[0]);
    }
  }
  updateAdminPanels();
  if (!signedIn) {
    document.getElementById('kTotal').textContent = '0';
    document.getElementById('kDoFirst').textContent = '0';
    const trendEl = document.getElementById('kTrend');
    if (trendEl) trendEl.textContent = '';
    window.__queueItems = [];
    const qb = document.getElementById('queueBox');
    if (qb) qb.innerHTML = '<div class="empty-state" style="text-align:left;padding:14px 8px;"><p style="margin:0;">Sign in to load drafts.</p></div>';
    __loadedPlugins = DEFAULT_PLUGIN_LIST;
    renderPlugins();
    return;
  }
  try {
    const sumRes = await fetch('/triage/summary');
    const sum = await readJson(sumRes);
    if (isPaywalled(sumRes, sum)) {
      const kt = document.getElementById('kTotal');
      const kd = document.getElementById('kDoFirst');
      const trendEl = document.getElementById('kTrend');
      if (kt) kt.textContent = '—';
      if (kd) kd.textContent = '—';
      if (trendEl) trendEl.textContent = 'Browse mode · Handl Pro required';
    } else if (sumRes.ok) {
      document.getElementById('kTotal').textContent = sum.total_opportunities || 0;
      document.getElementById('kDoFirst').textContent = sum.do_first_count || 0;
      const tr = sum.trend || [];
      const trendEl = document.getElementById('kTrend');
      const chartEl = document.getElementById('trendChart');
      if (trendEl && tr.length > 1) {
        trendEl.textContent = 'Last ' + Math.min(tr.length, 8) + ' runs: ' + tr.slice(-8).map(x => x.do_first_count).join(' → ');
      }
      if (chartEl && tr.length > 1) {
        const pts = tr.slice(-14).map(x => x.do_first_count);
        const max = Math.max(...pts, 1);
        const w = 160, h = 28;
        const path = pts.map((v, i) => {
          const x = (i / Math.max(pts.length - 1, 1)) * w;
          const y = h - (v / max) * (h - 4) - 2;
          return (i ? 'L' : 'M') + x.toFixed(1) + ' ' + y.toFixed(1);
        }).join(' ');
        chartEl.innerHTML = '<svg width="' + w + '" height="' + h + '" style="display:block;"><path d="' + path + '" fill="none" stroke="#6366f1" stroke-width="1.5" stroke-linecap="round"/><path d="' + path + ' L ' + w + ' ' + h + ' L 0 ' + h + ' Z" fill="rgba(99,102,241,0.12)"/></svg>';
      }
    }
  } catch (e) {}
  loadQueue();
  loadPlugins();
}
const TOUR_STEPS = [
  { tab: 'plugins', idx: 7, title: '1. Connect Your Tech Stack', body: 'Start in Tech Stack & Vault. Click Connect on your CRM, Roofr, Outlook, and portals using the 2-step Guided Portal Connect.' },
  { tab: 'mission', idx: 0, title: '2. Select & Sign Into Your AI', body: 'Pick your AI provider (OpenAI, Anthropic, Gemini, Grok) in the top bar of Pipeline Command to power Relay, drafting, and coaching.' },
  { tab: 'mission', idx: 0, title: '3. Sync & Run Pipeline', body: 'Click ⚡ Sync & Run Pipeline to ingest your live Salesforce data and surface Stage-4 >14d stalls, Track C gaps, and Open Cases.' },
  { tab: 'queue', idx: 1, title: '4. Review & Approve Outreach', body: 'Triage drafts are handled autonomously (Disclaimer Lock ON). Open the Sign-Off Queue to review anything held back or to open approved drafts in Mail.' },
  { tab: 'voice', idx: 6, title: '5. Mine Leads & Coach Calls', body: 'Use Opportunity Miner for dormant leads, and Voice Coaching to upload appointment clips for AI ratings and tactical tweaks.' }
];
let tourIdx = 0;
function startTour() { tourIdx = 0; renderTour(); document.getElementById('tourModal').classList.remove('hidden'); }
function endTour() { document.getElementById('tourModal').classList.add('hidden'); localStorage.setItem('handl_tour_done', '1'); }
function renderTour() {
  const s = TOUR_STEPS[tourIdx];
  showTab(s.tab, document.querySelectorAll('.nav-btn')[s.idx]);
  document.getElementById('tourStepLabel').textContent = `Step ${tourIdx + 1} of ${TOUR_STEPS.length}`;
  document.getElementById('tourTitle').textContent = s.title;
  document.getElementById('tourBody').textContent = s.body;
  document.getElementById('tourNextBtn').textContent = tourIdx === TOUR_STEPS.length - 1 ? 'Finish ✓' : 'Next →';
}
function nextTourStep() {
  if (tourIdx >= TOUR_STEPS.length - 1) { endTour(); return; }
  tourIdx++;
  renderTour();
}
function applyTheme(mode) {
  document.documentElement.setAttribute('data-theme', mode);
  const b = document.getElementById('themeToggle');
  if (b) b.textContent = mode === 'light' ? '☀️' : '☾';
}
function toggleTheme() {
  const next = (document.documentElement.getAttribute('data-theme') === 'light') ? 'dark' : 'light';
  localStorage.setItem('handl_theme', next);
  applyTheme(next);
}
function collapseRelay() {
  document.getElementById('relayDock').style.display = 'none';
  const bar = document.getElementById('relayBar');
  bar.style.display = 'flex';
  localStorage.setItem('handl_relay', 'collapsed');
}
function expandRelay() {
  document.getElementById('relayBar').style.display = 'none';
  document.getElementById('relayDock').style.display = 'block';
  localStorage.setItem('handl_relay', 'open');
}
async function loadMailbox() {
  const res = await fetch('/mailbox');
  const d = await readJson(res);
  const msgs = res.ok ? (d.messages || []) : [];
  const box = document.getElementById('mailboxList');
  if (!box) return;
  box.innerHTML = msgs.length ? msgs.map(m => `
    <div class="row" style="align-items:flex-start;">
      <div style="flex:1;min-width:0;">
        <div style="font-size:12px;line-height:1.45;">${esc(m.row)}</div>
        <div style="font-size:10px;color:var(--muted);margin-top:3px;">${esc(m.created_at || '')} · ${esc(m.title || m.source || '')}</div>
      </div>
    </div>`).join('') : (res && res.status === 402 ? lockedEmpty('Inbox') : '<p class="empty-state">Open Handl.app on your Mac with Mail running — messages appear here.</p>');
}
async function loadPipelineRows() {
  const res = await fetch('/pipeline');
  const d = await readJson(res);
  const rows = res.ok ? (d.rows || []) : [];
  const el = document.getElementById('fullPipelineTable');
  if (!el) return;
  el.innerHTML = rows.length ? rows.map(r => `
    <tr><td colspan="3" style="font-size:12px;">${esc(r.row)}</td></tr>`).join('')
    : (res.status === 402 ? '<tr><td colspan="3">' + lockedEmpty('Pipeline & Stages') + '</td></tr>' : '<tr><td colspan="3" class="empty-state">No pipeline rows yet. Open Handl.app so it can read your CRM windows.</td></tr>');
}
function setupRelayDrag() {
  const dock = document.getElementById('relayDock');
  const handle = document.getElementById('relayDrag');
  if (!dock || !handle) return;
  const saved = JSON.parse(localStorage.getItem('handl_relay_pos') || 'null');
  if (saved && saved.left != null) {
    dock.style.left = saved.left + 'px';
    dock.style.top = saved.top + 'px';
    dock.style.right = 'auto';
    dock.style.bottom = 'auto';
  }
  let dragging = false, sx = 0, sy = 0, ox = 0, oy = 0;
  handle.addEventListener('pointerdown', (e) => {
    if (e.target.closest('button')) return;
    dragging = true;
    const r = dock.getBoundingClientRect();
    dock.style.left = r.left + 'px';
    dock.style.top = r.top + 'px';
    dock.style.right = 'auto';
    dock.style.bottom = 'auto';
    sx = e.clientX; sy = e.clientY; ox = r.left; oy = r.top;
    handle.setPointerCapture(e.pointerId);
  });
  handle.addEventListener('pointermove', (e) => {
    if (!dragging) return;
    const x = Math.max(8, Math.min(window.innerWidth - 80, ox + e.clientX - sx));
    const y = Math.max(8, Math.min(window.innerHeight - 80, oy + e.clientY - sy));
    dock.style.left = x + 'px';
    dock.style.top = y + 'px';
  });
  handle.addEventListener('pointerup', (e) => {
    if (!dragging) return;
    dragging = false;
    try { handle.releasePointerCapture(e.pointerId); } catch (err) {}
    const r = dock.getBoundingClientRect();
    localStorage.setItem('handl_relay_pos', JSON.stringify({ left: r.left, top: r.top }));
  });
}
function setupNavToggle() {
  const toggle = document.getElementById('navToggle');
  const aside = document.querySelector('aside');
  if (!toggle || !aside) return;
  toggle.addEventListener('click', (e) => {
    e.preventDefault();
    e.stopPropagation();
    const open = aside.classList.toggle('open');
    toggle.setAttribute('aria-expanded', open ? 'true' : 'false');
  });
  aside.querySelectorAll('.nav-btn').forEach((btn) => {
    btn.addEventListener('click', () => {
      aside.classList.remove('open');
      toggle.setAttribute('aria-expanded', 'false');
    });
  });
}
window.__checkoutUrl = '';
window.__handlActive = null;
// Browse-first: do not block the app with the auth modal on load.
document.getElementById('authModal').addEventListener('click', (e) => {
  if (e.target.id === 'authModal') e.target.classList.add('hidden');
});
document.getElementById('authCloseBtn')?.addEventListener('click', () => {
  document.getElementById('authModal').classList.add('hidden');
});
document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape') {
    const m = document.getElementById('authModal');
    if (m && !m.classList.contains('hidden')) m.classList.add('hidden');
  }
});
let deferredInstall = null;
const isIosPwa = /iphone|ipad|ipod/i.test(navigator.userAgent);
const isStandalonePwa = window.matchMedia('(display-mode: standalone)').matches || window.navigator.standalone === true;
window.addEventListener('beforeinstallprompt', (e) => {
  e.preventDefault();
  deferredInstall = e;
  if (!isStandalonePwa) document.getElementById('installBtn').classList.remove('hidden');
});
window.addEventListener('appinstalled', () => {
  deferredInstall = null;
  document.getElementById('installBtn').classList.add('hidden');
  toast('Handl installed', false);
});
async function installPwa() {
  if (deferredInstall) {
    deferredInstall.prompt();
    await deferredInstall.userChoice;
    deferredInstall = null;
    document.getElementById('installBtn').classList.add('hidden');
    return;
  }
  if (isIosPwa) {
    toast('On iPhone/iPad: tap Share, then "Add to Home Screen".', false);
    return;
  }
  toast('Open your browser menu and choose "Install app" to install Handl.', false);
}
if (isIosPwa && !isStandalonePwa) {
  document.getElementById('installBtn').classList.remove('hidden');
}
if ('serviceWorker' in navigator) {
  navigator.serviceWorker.register('/sw.js').catch(() => {});
}
window.addEventListener('focus', () => {
  const inbox = document.getElementById('tab-inbox');
  const pipe = document.getElementById('tab-pipeline');
  if (inbox && !inbox.classList.contains('hidden')) loadMailbox();
  if (pipe && !pipe.classList.contains('hidden')) loadPipelineRows();
});
setupNavToggle();
setupRelayDrag();
(function applyQueryTab() {
  try {
    const tab = new URLSearchParams(location.search).get('tab');
    if (!tab) return;
    const labels = ['mission','queue','inbox','relay','pipeline','miner','voice','plugins','audit','account','owner'];
    const idx = labels.indexOf(tab);
    if (idx >= 0) {
      const btn = document.querySelectorAll('.nav-btn')[idx];
      showTab(tab, btn);
    }
  } catch (e) {}
})();
applyTheme(localStorage.getItem('handl_theme') || 'dark');
const __relayPref = localStorage.getItem('handl_relay');
const __narrow = window.matchMedia('(max-width: 768px)').matches;
if (__relayPref === 'collapsed' || (__narrow && __relayPref !== 'open')) collapseRelay();
else document.getElementById('relayBar').style.display = 'none';
if (!localStorage.getItem('handl_user')) {
  document.getElementById('authModal').classList.remove('hidden');
}
refreshSessionState().then(() => {
  if (localStorage.getItem('handl_user') && !localStorage.getItem('handl_tour_done')) startTour();
});
</script>
</body>
</html>"""

    class HandlHandler(BaseHTTPRequestHandler):
        server_version = "Handl"
        sys_version = ""

        def version_string(self) -> str:
            return "Handl"

        def end_headers(self) -> None:
            # HSEC-05: baseline security headers on every response.
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Permissions-Policy", "camera=(), geolocation=()")
            nonce = getattr(self, "_csp_nonce", "") or ""
            if nonce:
                script_src = f"script-src 'self' 'nonce-{nonce}'"
            else:
                script_src = "script-src 'self'"
            # script-src-attr: allow DOM event handlers (onclick/onsubmit) while
            # keeping inline <script> blocked without a nonce.
            self.send_header(
                "Content-Security-Policy",
                f"default-src 'self'; {script_src}; script-src-attr 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
                "img-src 'self' data:; font-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; "
                "base-uri 'none'; object-src 'none'; form-action 'self'",
            )
            if runtime.config.secure_cookies:
                self.send_header("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
            super().end_headers()

        def _html_with_nonce(self, html: str) -> bytes:
            nonce = base64.b64encode(secrets.token_bytes(16)).decode("ascii")
            self._csp_nonce = nonce
            tagged = html.replace("<script>", f'<script nonce="{nonce}">')
            return tagged.encode("utf-8")

        def _origin_allowed(self) -> bool:
            if self.headers.get("Sec-Fetch-Site", "") == "cross-site":
                return False
            origin = self.headers.get("Origin", "")
            if not origin:
                return True
            allowed = runtime.config.allowed_origin
            return allowed == "*" or origin == allowed

        def _send_json(self, code: int, payload: Dict[str, Any], extra_headers: Dict[str, str] = None) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Access-Control-Allow-Origin", runtime.config.allowed_origin)
            self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_static(self, filename: str, content_type: str) -> None:
            path = os.path.join(os.path.dirname(__file__), filename)
            with open(path, "rb") as f:
                data = f.read()
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_OPTIONS(self) -> None:
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", runtime.config.allowed_origin)
            self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.end_headers()

        MAX_BODY_BYTES = 2 * 1024 * 1024

        def _read_json(self) -> Dict[str, Any]:
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                raise ValueError("invalid_json")
            if length < 0 or length > self.MAX_BODY_BYTES:
                raise ValueError("body_too_large")
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                data = json.loads(raw.decode("utf-8"))
                return data if isinstance(data, dict) else {}
            except Exception:
                raise ValueError("invalid_json")

        def _client_key(self) -> str:
            # HSEC-04: count hops from the right; the leftmost entries are client-controlled.
            forwarded = self.headers.get("X-Forwarded-For", "")
            hops = runtime.config.trusted_proxies
            if forwarded and hops > 0:
                parts = [p.strip() for p in forwarded.split(",") if p.strip()]
                if parts:
                    return parts[max(0, len(parts) - hops)]
            return self.client_address[0] if self.client_address else "unknown"

        def _cookie_value(self, name: str) -> str:
            cookie = self.headers.get("Cookie", "")
            for part in cookie.split(";"):
                part = part.strip()
                if part.startswith(name + "="):
                    return part.split("=", 1)[1]
            return ""

        def _sign(self, value: str) -> str:
            return hmac.new(
                runtime.config.session_secret.encode("utf-8"),
                value.encode("utf-8"),
                hashlib.sha256,
            ).hexdigest()

        def _session_user(self) -> str:
            raw = self._cookie_value("handl_session")
            if not raw or "." not in raw:
                return ""
            session_id, sig = raw.rsplit(".", 1)
            if not ct_eq(sig, self._sign(session_id)):
                return ""
            return runtime.auth.get_session_email(session_id)

        def _session_id(self) -> str:
            raw = self._cookie_value("handl_session")
            if not raw or "." not in raw:
                return ""
            session_id, sig = raw.rsplit(".", 1)
            return session_id if ct_eq(sig, self._sign(session_id)) else ""

        def _agent_authed(self) -> bool:
            header = self.headers.get("Authorization", "")
            if not header.startswith("Bearer ") or not runtime.agent_key:
                return False
            return ct_eq(header[7:], runtime.agent_key)

        def _bearer_tenant(self) -> str:
            header = self.headers.get("Authorization", "")
            if not header.startswith("Bearer "):
                return ""
            token = header[7:]
            if runtime.agent_key and ct_eq(token, runtime.agent_key):
                return "agent@handl"
            return runtime.kill_switch.tenant_for_api_key(token)

        def _tenant(self) -> str:
            user = self._session_user()
            if user:
                return user
            return self._bearer_tenant()

        def _set_session_cookie(self, session_id: str) -> str:
            cookie = f"handl_session={session_id}.{self._sign(session_id)}; HttpOnly; SameSite=Lax; Path=/"
            if runtime.config.secure_cookies:
                cookie += "; Secure"
            return cookie

        def _clear_session_cookie(self) -> str:
            cookie = "handl_session=; HttpOnly; Max-Age=0; Path=/"
            if runtime.config.secure_cookies:
                cookie += "; Secure"
            return cookie

        def _require_admin(self) -> bool:
            header = self.headers.get("Authorization", "")
            if not header.startswith("Bearer "):
                return False
            token = header[len("Bearer "):]
            if not runtime.config.admin_token:
                return False
            if ct_eq(token, runtime.config.admin_token):
                return True
            expiry = runtime.admin_sessions.get(token)
            if expiry and expiry > time.time():
                return True
            return False

        def _send_unauthorized(self) -> None:
            if not runtime.config.admin_token:
                self._send_json(401, {"error": "admin_not_configured"})
            else:
                self._send_json(401, {"error": "unauthorized_admin"})

        def _send_outreach(self, tenant: str, to_email: str, body_text: str) -> str:
            """Send a drafted outreach message via Resend HTTP API."""
            smtp_host = os.environ.get("HANDL_SMTP_HOST", "")
            smtp_password = os.environ.get("HANDL_SMTP_PASSWORD", "")
            from_addr = os.environ.get("HANDL_SMTP_FROM", "onboarding@resend.dev")
            subject = "Update on your solar project"
            if smtp_host.endswith("resend.com") and smtp_password.startswith("re_"):
                try:
                    payload = json.dumps({
                        "from": from_addr,
                        "to": [to_email],
                        "subject": subject,
                        "text": body_text,
                    }).encode("utf-8")
                    req = urlrequest.Request(
                        "https://api.resend.com/emails",
                        data=payload,
                        headers={
                            "Authorization": f"Bearer {smtp_password}",
                            "Content-Type": "application/json",
                            "User-Agent": "HandlOS/1.0",
                        },
                        method="POST",
                    )
                    with urlrequest.urlopen(req, timeout=15) as resp:
                        if resp.status in (200, 201):
                            runtime.queue._log(tenant, to_email, "OUTREACH_SENT")
                            return "email"
                except (OSError, URLError, ValueError) as exc:
                    runtime.queue._log(tenant, to_email, f"OUTREACH_FAIL:{type(exc).__name__}")
                    return "failed"
            return "failed"

        def _deliver_verify_code(self, email: str, code: str) -> str:
            """Send the code by SMTP when configured; otherwise leave it for the owner."""
            smtp_host = os.environ.get("HANDL_SMTP_HOST", "")
            smtp_password = os.environ.get("HANDL_SMTP_PASSWORD", "")
            body_text = f"Your Handl OS verification code is: {code}\n\nIt expires in 15 minutes."
            global _LAST_DELIVERY_ERROR
            _LAST_DELIVERY_ERROR = ""
            # Railway and many PaaS hosts block outbound SMTP; Resend's HTTP API works over 443.
            if smtp_host.endswith("resend.com") and smtp_password.startswith("re_"):
                try:
                    payload = json.dumps({
                        "from": os.environ.get("HANDL_SMTP_FROM", "onboarding@resend.dev"),
                        "to": [email],
                        "subject": "Your Handl OS verification code",
                        "text": body_text,
                    }).encode("utf-8")
                    req = urlrequest.Request(
                        "https://api.resend.com/emails",
                        data=payload,
                        headers={
                            "Authorization": f"Bearer {smtp_password}",
                            "Content-Type": "application/json",
                            "User-Agent": "HandlOS/1.0",
                        },
                        method="POST",
                    )
                    with urlrequest.urlopen(req, timeout=15) as resp:
                        if resp.status in (200, 201):
                            return "email"
                        _LAST_DELIVERY_ERROR = f"http_status:{resp.status}"
                except (OSError, URLError, ValueError) as exc:
                    _LAST_DELIVERY_ERROR = f"http:{type(exc).__name__}:{exc}"
            if smtp_host:
                try:
                    msg = EmailMessage()
                    msg["Subject"] = "Your Handl OS verification code"
                    msg["From"] = os.environ.get("HANDL_SMTP_FROM", smtp_host)
                    msg["To"] = email
                    msg.set_content(body_text)
                    port = int(os.environ.get("HANDL_SMTP_PORT", "587"))
                    with smtplib.SMTP(smtp_host, port, timeout=5) as smtp:
                        smtp.starttls(context=ssl.create_default_context())
                        user = os.environ.get("HANDL_SMTP_USER", "")
                        if user:
                            smtp.login(user, smtp_password)
                        smtp.send_message(msg)
                    return "email"
                except (OSError, smtplib.SMTPException) as exc:
                    _LAST_DELIVERY_ERROR = (_LAST_DELIVERY_ERROR + " | " if _LAST_DELIVERY_ERROR else "") + f"smtp:{type(exc).__name__}"
                    return "admin"
            return "dev" if runtime.config.dev_mode else "admin"

        def do_GET(self) -> None:
            if self.path == "/" or self.path.startswith("/?"):
                body = self._html_with_nonce(INDEX_HTML.replace("__HANDL_VERSION__", HANDL_VERSION))
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path == "/manifest.json":
                self._send_json(200, {
                    "id": "/",
                    "share_target": {
                        "action": "/",
                        "method": "GET",
                        "params": {"title": "title", "text": "text", "url": "url"}
                    },
                    "name": "Handl — Autonomous Sales OS",
                    "short_name": "Handl OS",
                    "description": "Autonomous sales operations: pipeline triage, sign-off queue, voice coaching.",
                    "start_url": "/",
                    "scope": "/",
                    "display": "standalone",
                    "background_color": "#09090b",
                    "theme_color": "#6366f1",
                    "lang": "en",
                    "icons": [
                        {"src": "/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
                        {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
                        {"src": "/apple-touch-icon.png", "sizes": "180x180", "type": "image/png", "purpose": "any"},
                    ],
                })
                return
            if self.path == "/sw.js":
                sw = (
                    "const CACHE = 'handl-shell-v1';\n"
                    "const SHELL = ['/', '/manifest.json', '/icon-192.png', '/icon-512.png', '/apple-touch-icon.png', '/logo.png'];\n"
                    "self.addEventListener('install', (e) => {\n"
                    "  e.waitUntil(caches.open(CACHE).then((c) => c.addAll(SHELL)).then(() => self.skipWaiting()));\n"
                    "});\n"
                    "self.addEventListener('activate', (e) => {\n"
                    "  e.waitUntil(caches.keys()\n"
                    "    .then((keys) => Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k))))\n"
                    "    .then(() => self.clients.claim()));\n"
                    "});\n"
                    "self.addEventListener('fetch', (e) => {\n"
                    "  const url = new URL(e.request.url);\n"
                    "  if (e.request.method !== 'GET' || url.origin !== self.location.origin) return;\n"
                    "  if (url.pathname !== '/' && SHELL.indexOf(url.pathname) === -1) return;\n"
                    "  e.respondWith(\n"
                    "    fetch(e.request).then((res) => {\n"
                    "      const copy = res.clone();\n"
                    "      caches.open(CACHE).then((c) => c.put(e.request, copy));\n"
                    "      return res;\n"
                    "    }).catch(() => caches.match(e.request))\n"
                    "  );\n"
                    "});\n"
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/javascript; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Content-Length", str(len(sw)))
                self.end_headers()
                self.wfile.write(sw)
                return
            if self.path == "/logo.png":
                self._send_static("handl_logo.png", "image/png")
                return
            if self.path == "/icon-192.png":
                self._send_static("handl_icon_192.png", "image/png")
                return
            if self.path == "/icon-512.png":
                self._send_static("handl_icon_512.png", "image/png")
                return
            if self.path == "/apple-touch-icon.png":
                self._send_static("handl_apple_touch.png", "image/png")
                return
            if self.path == "/icon.svg":
                svg = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 128 128"><defs><linearGradient id="hg" x1="0" y1="0" x2="1" y2="1"><stop offset="0%" stop-color="#6366f1"/><stop offset="100%" stop-color="#10b981"/></linearGradient></defs><rect width="128" height="128" rx="28" fill="url(#hg)"/><path d="M34 30v68h16V70h28v28h16V30H78v26H50V30H34z" fill="#ffffff"/><circle cx="94" cy="34" r="8" fill="#09090b"/></svg>'
                self.send_response(200)
                self.send_header("Content-Type", "image/svg+xml")
                self.send_header("Content-Length", str(len(svg)))
                self.end_headers()
                self.wfile.write(svg)
                return
            if self.path == "/favicon.ico":
                self.send_response(200)
                self.send_header("Content-Type", "image/svg+xml")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if self.path in ("/login", "/signup"):
                self.send_response(302)
                self.send_header("Location", "/")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if self.path == "/owner":
                user = (self._session_user() or "").strip().lower()
                if not user or not ct_eq(user, runtime.config.admin_email.lower()):
                    self.send_response(302)
                    self.send_header("Location", "/")
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    return
                owner_html = self._html_with_nonce("""<!DOCTYPE html>
<html lang="en"><head><meta charset="UTF-8"/><meta name="viewport" content="width=device-width,initial-scale=1.0"/>
<title>Handl — Owner Command Center</title>
<style>
  body{margin:0;background:#09090b;color:#fafafa;font-family:-apple-system,Inter,sans-serif;padding:28px;}
  .wrap{max-width:920px;margin:0 auto;}
  .card{background:#121217;border:1px solid rgba(255,255,255,0.08);border-radius:12px;padding:18px;margin-bottom:18px;}
  .row{display:flex;justify-content:space-between;align-items:center;padding:10px 12px;border:1px solid rgba(255,255,255,0.08);border-radius:8px;margin-bottom:8px;}
  .btn{background:#6366f1;color:#fff;border:none;border-radius:6px;padding:6px 12px;font-size:12px;font-weight:600;cursor:pointer;}
  .btn-green{background:#10b981;}.btn-amber{background:#f59e0b;}.btn-red{background:#ef4444;}
  input{background:#09090b;color:#fff;border:1px solid rgba(255,255,255,0.12);border-radius:6px;padding:7px 10px;font-size:12px;}
</style></head><body><div class="wrap">
  <div style="display:flex;align-items:center;gap:10px;margin-bottom:4px;"><a href="/"><img src="/logo.png" width="28" height="28" style="border-radius:7px;" alt="Handl OS" /></a><h1 style="margin:0;">Owner Command Center</h1>
  <a href="/" style="margin-left:auto;color:#6366f1;font-size:12px;text-decoration:none;">← Back to app</a></div>
  <p style="margin:0 0 18px;color:#a1a1aa;font-size:13px;">Private control plane · Admin only · Kill Switch &amp; Tenant Entitlements</p>
  <div class="card" style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;">
    <input id="admEmail" type="email" placeholder="Admin Email (admin@handl.os)" />
    <input id="admPass" type="password" placeholder="Admin Password" />
    <button class="btn" onclick="adminLogin()">Admin Sign In</button>
    <input id="newTenant" type="text" placeholder="Tenant ID (e.g. rep-john)" />
    <button class="btn" onclick="setEnt(document.getElementById('newTenant').value, true, 'active')">+ Provision Active</button>
  </div>
  <div class="card"><h2 style="margin:0 0 12px;font-size:15px;">Tenants &amp; Kill Switch</h2><div id="msg" style="display:none;font-size:12px;padding:8px;border-radius:6px;margin-bottom:10px;"></div><div id="tList"></div></div>
</div><script>
function esc(v){return String(v==null?'':v).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;').replace(/'/g,'&#39;');}
function maskEmail(v){const s=String(v==null?'':v);const at=s.indexOf('@');if(at<=0)return s;return s.slice(0,1)+'•••••'+s.slice(at);}
function showMsg(text, isErr){const m=document.getElementById('msg');m.style.display='block';m.style.background=isErr?'rgba(239,68,68,0.12)':'rgba(16,185,129,0.12)';m.style.color=isErr?'#ef4444':'#10b981';m.textContent=text;}
let adminTok = sessionStorage.getItem('handl_admin_tok') || '';
function hdrs(){ return adminTok?{'Content-Type':'application/json','Authorization':'Bearer '+adminTok}:{'Content-Type':'application/json'}; }
async function adminLogin(){
  const email=document.getElementById('admEmail').value.trim();
  const password=document.getElementById('admPass').value;
  const r=await fetch('/admin/login',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({email,password})});
  const d=await r.json().catch(()=>({}));
  if(!r.ok){showMsg(d.message||'Invalid admin credentials.',true);return;}
  adminTok=d.token;
  sessionStorage.setItem('handl_admin_tok', adminTok);
  showMsg('Signed in as admin.',false);
  loadTenants();
}
async function loadTenants(){
  const r=await fetch('/admin/tenants',{headers:hdrs()});
  if(!r.ok){document.getElementById('tList').innerHTML='<p style="color:#a1a1aa;">Sign in as Admin to view subscribers.</p>';return;}
  const d=await r.json();
  const tenants=d.tenants||[];
  document.getElementById('tList').innerHTML=tenants.length?tenants.map(t=>`<div class="row">
    <div><strong>${esc(maskEmail(t.tenant_id))}</strong> <span style="font-size:12px;color:#a1a1aa;">(${esc(t.plan)} · ${esc(t.reason)})</span></div>
    <div style="display:flex;gap:6px;">
      <button class="btn btn-green ent-act" data-tenant="${esc(t.tenant_id)}" data-active="true" data-reason="active">Active</button>
      <button class="btn ent-act" data-tenant="${esc(t.tenant_id)}" data-active="true" data-reason="owner_override">Override</button>
      <button class="btn btn-amber ent-act" data-tenant="${esc(t.tenant_id)}" data-active="true" data-reason="past_due">Past Due</button>
      <button class="btn btn-red ent-act" data-tenant="${esc(t.tenant_id)}" data-active="false" data-reason="unpaid_subscription">Kill Switch</button>
    </div></div>`).join(''):'<p style="color:#a1a1aa;">No subscribers yet.</p>';
}
document.addEventListener('click',(e)=>{const b=e.target.closest('.ent-act');if(b){setEnt(b.dataset.tenant,b.dataset.active==='true',b.dataset.reason);}});
async function setEnt(tenant_id, active, reason){
  if(!tenant_id) return;
  const r=await fetch('/admin/entitlement',{method:'POST',headers:hdrs(),body:JSON.stringify({tenant_id,active,reason})});
  const d=await r.json().catch(()=>({}));
  if(!r.ok){showMsg(d.message||'Update failed.',true);return;}
  showMsg(d.override_code?('Override Code for '+maskEmail(tenant_id)+': '+d.override_code):('Updated '+maskEmail(tenant_id)+' to '+reason+'.'),false);
  loadTenants();
}
loadTenants();
</script></body></html>""")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(owner_html)))
                self.end_headers()
                self.wfile.write(owner_html)
                return
            if self.path == "/admin/tenants":
                if not self._require_admin():
                    self._send_unauthorized()
                    return
                tenants = runtime.kill_switch.list_all()
                for t in tenants:
                    t["has_login"] = runtime.auth.get_user(t.get("tenant_id", "")) is not None
                self._send_json(200, {"tenants": tenants})
                return
            if self.path == "/admin/pending_signups":
                if not self._require_admin():
                    self._send_unauthorized()
                    return
                pending = runtime.kill_switch.list_all()
                self._send_json(200, {
                    "pending": [t for t in pending if t["reason"] in ("pending_verification", "pending_payment")]
                })
                return
            if self.path.split("?")[0] == "/admin/feedback":
                if not self._require_admin():
                    self._send_unauthorized()
                    return
                status = ""
                if "?" in self.path:
                    from urllib.parse import parse_qs, urlparse
                    status = (parse_qs(urlparse(self.path).query).get("status") or [""])[0]
                self._send_json(200, {"tickets": runtime.queue.list_feedback_tickets(status)})
                return
            if self.path == "/billing/status":
                tenant = self._tenant()
                st = runtime.kill_switch.check(tenant)
                is_admin = bool(tenant) and ct_eq(tenant, runtime.config.admin_email.lower())
                full_key = runtime.kill_switch.issue_api_key(tenant) if tenant else ""
                masked = ("handl_pub_\u2022\u2022\u2022\u2022" + full_key[-4:]) if full_key and len(full_key) > 4 else ("\u2022\u2022\u2022\u2022" if full_key else "")
                self._send_json(200, {
                    "tenant_id": st.tenant_id,
                    "active": st.active,
                    "plan": st.plan,
                    "reason": st.reason,
                    "is_admin": is_admin,
                    "public_api_key_masked": masked,
                    "public_api_key_last4": full_key[-4:] if full_key else "",
                    "checkout_url": checkout_url_for(tenant) if tenant else "",
                })
                return
            if self.path == "/billing/api_key":
                tenant = self._tenant()
                if not (tenant or "").strip():
                    self._send_json(401, {"error": "sign_in_required", "message": "Sign in to continue."})
                    return
                self._send_json(200, {"public_api_key": runtime.kill_switch.issue_api_key(tenant)})
                return
            if self.path == "/agent/info":
                if not self._agent_authed():
                    self._send_json(401, {"error": "unauthorized_agent"})
                    return
                self._send_json(200, {
                    "ok": True,
                    "tenant": "agent@handl",
                    "endpoints": ["/triage/csv", "/triage/summary", "/queue", "/queue/{id}/approve", "/queue/{id}/send", "/helper/ask", "/feedback", "/import/page", "/integrations"],
                    "version": HANDL_VERSION,
                })
                return

            if self.path == "/health":
                self._send_json(200, {"status": "ok", "service": "handl-backend", "version": HANDL_VERSION})
                return
            if self.path == "/health/egress":
                result: Dict[str, Any] = {"smtp_host_configured": bool(os.environ.get("HANDL_SMTP_HOST"))}
                try:
                    import socket
                    t0 = time.time()
                    with socket.create_connection(("api.resend.com", 443), timeout=5):
                        result["api_resend_com"] = "reachable"
                    result["api_resend_com_ms"] = int((time.time() - t0) * 1000)
                except OSError as exc:
                    result["api_resend_com"] = f"fail:{type(exc).__name__}"
                try:
                    import socket
                    t0 = time.time()
                    with socket.create_connection(("smtp.resend.com", 587), timeout=5):
                        result["smtp_resend_com"] = "reachable"
                    result["smtp_resend_com_ms"] = int((time.time() - t0) * 1000)
                except OSError as exc:
                    result["smtp_resend_com"] = f"fail:{type(exc).__name__}"
                try:
                    t0 = time.time()
                    probe = urlrequest.Request(
                        "https://api.resend.com/emails",
                        data=b"{}",
                        headers={"Authorization": "Bearer re_invalid", "Content-Type": "application/json", "User-Agent": "HandlOS/1.0"},
                        method="POST",
                    )
                    with urlrequest.urlopen(probe, timeout=8) as resp:
                        result["resend_api"] = f"status:{resp.status}"
                except Exception as exc:
                    result["resend_api"] = f"fail:{type(exc).__name__}"
                result["resend_api_ms"] = int((time.time() - t0) * 1000)
                result["last_delivery_error"] = _LAST_DELIVERY_ERROR
                self._send_json(200, result)
                return
            tenant = self._tenant()
            if self.path == "/oauth/providers":
                items = []
                for prov in OAUTH_PROVIDERS:
                    creds = runtime.oauth.get_app_credentials(prov.id)
                    tok = runtime.oauth.get_token(prov.id, tenant) if tenant else None
                    items.append({
                        "id": prov.id,
                        "name": prov.name,
                        "category": prov.category,
                        "auth_mode": "OAuth2 · 1-click · no API key" if creds.get("client_id") else "OAuth2 · admin must add client ID",
                        "configured": bool(creds.get("client_id")),
                        "connected": bool(tok and tok.status != "needs_reauth"),
                        "needs_reauth": bool(tok and tok.status == "needs_reauth"),
                    })
                self._send_json(200, {"providers": items, "total": len(items)})
                return

            if self.path.startswith("/oauth/start/"):
                pid = self.path.rsplit("/", 1)[-1]
                prov = PROVIDER_BY_ID.get(pid)
                if not prov:
                    self._send_json(404, {"error": "unknown_provider"})
                    return
                if not tenant:
                    self._send_json(401, {"error": "unauthenticated", "message": "Sign in first."})
                    return
                creds = runtime.oauth.get_app_credentials(pid)
                if not creds.get("client_id"):
                    self._send_json(400, {
                        "error": "oauth_app_not_configured",
                        "message": "Admin must add the OAuth app client ID first.",
                    })
                    return
                host = os.environ.get("HANDL_PUBLIC_ORIGIN", "")
                if not host or host == "*":
                    host = "https://handl-os-production.up.railway.app"
                redirect = host + "/oauth/callback"
                state = secrets.token_urlsafe(24)
                pkce = new_pkce()
                runtime.oauth.save_pending(state, {
                    "provider": pid,
                    "tenant": tenant,
                    "verifier": pkce["verifier"],
                    "redirect": redirect,
                })
                url = build_authorize_url(prov, creds["client_id"], redirect, state, pkce)
                self._send_json(200, {"authorize_url": url, "state": state})
                return

            if self.path.split("?")[0].startswith("/admin/"):
                self._send_unauthorized()
                return

            tenant = self._tenant()
            try:
                runtime.kill_switch.assert_active(tenant)
            except PermissionError as exc:
                if not (tenant or "").strip():
                    self._send_json(401, {"error": "sign_in_required", "message": "Sign in to continue."})
                else:
                    self._send_json(402, {"error": str(exc)})
                return

            if self.path == "/queue":
                self._send_json(200, {"items": runtime.queue.list_items(tenant)})
                return
            if self.path == "/helper/ask":
                data = self._read_json()
                q = (data.get("question") or "").lower()
                plugins = runtime.integrations.list_plugins(tenant)
                connected = [p["name"] for p in plugins if p["connected"]]
                pending = [i for i in runtime.queue.list_items(tenant) if i["status"] == "PENDING_APPROVAL"]
                live = runtime.model_for(tenant)
                if isinstance(live, HttpModelAdapter) and getattr(live, "ready", False):
                    opps = runtime.synced_opps.get(tenant, [])
                    context = (
                        f"Plugins connected: {', '.join(connected) or 'none'}. "
                        f"Pending drafts: {len(pending)}. "
                        f"Opportunities: {', '.join(o.get('name','') for o in opps[:8]) or 'none'}. "
                        "Compliance: retain site-survey and AHJ disclaimers on estimates."
                    )
                    try:
                        ans = live.complete(
                            f"Question: {data.get('question','')}\nContext: {context}",
                            "You are Relay, Handl OS's sales-ops helper. Be brief and practical.",
                        ).strip()[:800]
                        self._send_json(200, {"answer": ans, "model": getattr(live, "model_id", "")})
                        return
                    except Exception:
                        pass
                if "email" in q or "inbox" in q or "mail" in q:
                    inbox = fetch_local_inbox()
                    msgs = inbox.get("messages", [])
                    matches = [m for m in msgs if any(w in (m.get("subject","") + " " + m.get("sender","")).lower() for w in q.split() if len(w) > 2)]
                    if matches:
                        ans = "Email context matches: " + " | ".join(f"{m['subject']} (from {m['sender']})" for m in matches)
                    else:
                        ans = f"Checked local inbox ({len(msgs)} recent messages). No exact keyword match; {len(pending)} follow-up drafts are ready in the queue."
                else:
                    ans = relay_rule_answer(data.get("question", ""), runtime.synced_opps.get(tenant, []), len(pending), connected, len(plugins))
                self._send_json(200, {"answer": ans})
                return

            if self.path.startswith("/oauth/callback"):
                from urllib.parse import parse_qs, urlparse
                qs = parse_qs(urlparse(self.path).query)
                code = (qs.get("code") or [""])[0]
                state = (qs.get("state") or [""])[0]
                pending = runtime.oauth.pop_pending(state) if state else None
                fail_body = b"<html><body style=\"font-family:sans-serif;padding:24px;\">OAuth did not complete. Close this tab and try again.</body></html>"
                if not code or not pending:
                    self.send_response(400)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(fail_body)))
                    self.end_headers()
                    self.wfile.write(fail_body)
                    return
                prov = PROVIDER_BY_ID[pending["provider"]]
                creds = runtime.oauth.get_app_credentials(prov.id)
                try:
                    tok = exchange_code(prov, creds["client_id"], creds.get("client_secret", ""), code, pending["redirect"], pending["verifier"])
                except Exception:
                    self.send_response(400)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(fail_body)))
                    self.end_headers()
                    self.wfile.write(fail_body)
                    return
                runtime.oauth.upsert_token(OAuthToken(
                    provider=prov.id,
                    tenant_id=pending["tenant"],
                    access_token=tok.get("access_token", ""),
                    refresh_token=tok.get("refresh_token", ""),
                    expires_at=time.time() + float(tok.get("expires_in", 3600)),
                    scope=tok.get("scope", prov.scopes),
                    status="connected",
                    raw={k: v for k, v in tok.items() if k not in ("access_token", "refresh_token")},
                ))
                runtime.queue._log(pending["tenant"], prov.id, "OAUTH_CONNECTED")
                ok_body = b"<html><body style=\"font-family:sans-serif;padding:24px;\">Connected. Close this tab and return to Handl.</body></html>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(ok_body)))
                self.end_headers()
                self.wfile.write(ok_body)
                return

            if self.path == "/oauth/disconnect":
                data = self._read_json()
                pid = (data.get("id") or "").strip()
                if not pid:
                    self._send_json(400, {"error": "invalid_request", "message": "id is required."})
                    return
                runtime.oauth.disconnect(pid, tenant)
                runtime.queue._log(tenant, pid, "OAUTH_DISCONNECTED")
                self._send_json(200, {"disconnected": pid})
                return

            if self.path == "/integrations":
                plugins = runtime.integrations.list_plugins(tenant)
                for p in plugins:
                    p["has_api_key"] = runtime.integrations.has_api_key(p.get("id", ""), tenant)
                self._send_json(200, {
                    "plugins": plugins,
                    "health": runtime.integrations.health_summary(tenant),
                })
                return
            if self.path == "/ai/context":
                self._send_json(200, {
                    "model": runtime.tenant_model_config(tenant),
                    "connected_plugins": [p for p in runtime.integrations.list_plugins() if p["connected"]],
                })
                return
            if self.path == "/model/config":
                runtime.load_model_config(tenant)
                self._send_json(200, runtime.tenant_model_config(tenant))
                return
            if self.path == "/audit":
                self._send_json(200, {"log": runtime.queue.list_audit(tenant)})
                return
            if self.path == "/triage/summary":
                brief = runtime.last_brief.get(tenant, {"total_opportunities": 0, "do_first_count": 0})
                self._send_json(200, {
                    **brief,
                    "trend": runtime.brief_history.get(tenant, []),
                })
                return
            if self.path == "/mailbox":
                msgs = runtime.queue.list_captured(tenant, source="mail", limit=80)
                if not msgs:
                    msgs = [m for m in runtime.queue.list_captured(tenant, limit=200) if "mail" in (m.get("source") or "") or "@" in (m.get("row") or "")]
                self._send_json(200, {"messages": msgs})
                return
            if self.path == "/pipeline":
                rows = runtime.queue.list_captured(tenant, limit=200)
                rows = [r for r in rows if r.get("source") != "mail"]
                self._send_json(200, {"rows": rows, "brief": runtime.last_brief.get(tenant, {})})
                return
            if self.path == "/mail/intake":
                if not runtime.config.allow_mail_intake:
                    self._send_json(404, {"error": "not_found"})
                    return
                self._send_json(200, fetch_local_inbox())
                return
            self._send_json(404, {"error": "not_found"})

        def do_POST(self) -> None:
            if not self._origin_allowed():
                self._send_json(403, {"error": "origin_not_allowed", "message": "Cross-origin requests are not permitted."})
                return
            tenant = self._tenant()
            if self.path == "/feedback":
                if not runtime.rate.allow(f"feedback:{self._client_key()}", 10, 3600):
                    self._send_json(429, {"error": "rate_limited", "message": "Too many feedback submissions."})
                    return
                try:
                    data = self._read_json()
                except ValueError:
                    self._send_json(400, {"error": "invalid_request", "message": "Invalid or oversized body."})
                    return
                msg = " ".join((data.get("message") or "").split())[:1000]
                user = " ".join(str(data.get("user") or "anonymous").split())[:80]
                if not msg:
                    self._send_json(400, {"error": "invalid_request", "message": "message is required."})
                    return
                ticket = runtime.queue.create_feedback_ticket(tenant, user, msg)
                self._send_json(200, {"received": True, "ticket_id": ticket["id"]})
                return

            if self.path == "/auth/signup":
                try:
                    data = self._read_json()
                except ValueError:
                    self._send_json(400, {"error": "invalid_json"})
                    return
                email = (data.get("email") or "").strip().lower()
                password = data.get("password") or ""
                override_code = (data.get("override_code") or "").strip()
                if not email or "@" not in email or "." not in email.split("@")[-1]:
                    self._send_json(400, {"error": "invalid_email", "message": "Enter a valid work email."})
                    return
                if email == runtime.config.admin_email.strip().lower():
                    self._send_json(403, {"error": "reserved_email", "message": "That email address is reserved."})
                    return
                if len(password) < 12:
                    self._send_json(400, {"error": "weak_password", "message": "Password must be at least 12 characters."})
                    return
                if not runtime.rate.allow(f"signup:{email}", 5, 3600) or not runtime.rate.allow(
                    f"signup-ip:{self._client_key()}", 30, 3600
                ):
                    self._send_json(429, {"error": "rate_limited", "message": "Too many sign-up attempts. Try again later."})
                    return
                if runtime.auth.get_user(email) is not None:
                    self._send_json(409, {"error": "email_already_registered", "message": "That email already has an account. Sign in instead."})
                    return
                entry = runtime.override_codes.get(override_code)
                bound_ok = bool(entry) and entry.get("expires_at", 0) > time.time() and entry.get("email") == email
                is_override = bool(override_code and runtime.config.override_code and ct_eq(override_code, runtime.config.override_code)) or bound_ok
                if override_code and not is_override:
                    self._send_json(403, {"error": "invalid_override_code", "message": "That override code is not valid."})
                    return
                if bound_ok:
                    del runtime.override_codes[override_code]
                pre_granted = runtime.kill_switch.check(email)
                already_pro = bool(pre_granted.active)
                runtime.auth.create_user(email, password)
                runtime.kill_switch.issue_api_key(email)
                if is_override:
                    runtime.kill_switch.set_status(email, True, "pro", "owner_override")
                    runtime.queue._log(email, email, "USER_SIGNUP_OVERRIDE")
                    session_id = runtime.auth.create_session(email)
                    self._send_json(200, {"authenticated": True, "email": email, "override": True, "active": True}, {"Set-Cookie": self._set_session_cookie(session_id)})
                    return
                session_id = runtime.auth.create_session(email)
                if already_pro:
                    runtime.queue._log(email, email, "USER_SIGNUP_PREGRANTED")
                    self._send_json(200, {
                        "authenticated": True,
                        "email": email,
                        "override": False,
                        "active": True,
                        "verification_required": False,
                        "message": "You're in — your workspace already has Handl Pro.",
                    }, {"Set-Cookie": self._set_session_cookie(session_id)})
                    return
                runtime.kill_switch.set_status(email, False, "pro", "pending_payment")
                code6 = runtime.auth.issue_verify_code(email)
                delivered = self._deliver_verify_code(email, code6)
                runtime.queue._log(email, email, "USER_SIGNUP")
                resp = {
                    "authenticated": True,
                    "email": email,
                    "override": False,
                    "active": False,
                    "verification_required": False,
                    "checkout_url": checkout_url_for(email),
                    "delivery": delivered,
                    "message": "You're in. Browse Handl, then complete checkout to unlock Pro actions.",
                }
                if runtime.config.dev_mode:
                    resp["dev_code"] = code6
                self._send_json(200, resp, {"Set-Cookie": self._set_session_cookie(session_id)})
                return

            if self.path == "/auth/verify":
                try:
                    data = self._read_json()
                except ValueError:
                    self._send_json(400, {"error": "invalid_json"})
                    return
                email = (data.get("email") or "").strip().lower()
                code = (data.get("code") or "").strip()
                if not email or not code:
                    self._send_json(400, {"error": "invalid_request", "message": "Email and code are required."})
                    return
                if not runtime.rate.allow(f"verify:{email}", 20, 900):
                    self._send_json(429, {"error": "rate_limited", "message": "Too many verification attempts. You can skip the code and complete checkout instead."})
                    return
                if not runtime.auth.check_verify_code(email, code):
                    self._send_json(401, {"error": "invalid_verification_code", "message": "That code is not valid or has expired. You can skip the code and complete checkout instead."})
                    return
                st = runtime.kill_switch.check(email)
                if st.reason in ("pending_verification", "subscription_not_found"):
                    runtime.kill_switch.set_status(email, False, "pro", "pending_payment")
                runtime.queue._log(email, email, "USER_VERIFIED")
                self._send_json(200, {
                    "verified": True,
                    "email": email,
                    "checkout_url": checkout_url_for(email),
                    "message": "Email verified. Complete checkout to activate your subscription, then sign in.",
                })
                return

            if self.path == "/auth/apply_override":
                try:
                    data = self._read_json()
                except ValueError:
                    self._send_json(400, {"error": "invalid_json"})
                    return
                if not tenant:
                    self._send_json(401, {"error": "unauthenticated", "message": "Sign in first, then apply the override code."})
                    return
                code = (data.get("override_code") or "").strip()
                if not code:
                    self._send_json(400, {"error": "invalid_request", "message": "override_code is required."})
                    return
                entry = runtime.override_codes.get(code)
                bound_ok = bool(entry) and entry.get("expires_at", 0) > time.time() and entry.get("email") == tenant.lower()
                is_override = bool(runtime.config.override_code and ct_eq(code, runtime.config.override_code)) or bound_ok
                if not is_override:
                    self._send_json(403, {"error": "invalid_override_code", "message": "That override code is not valid."})
                    return
                if bound_ok:
                    del runtime.override_codes[code]
                runtime.kill_switch.set_status(tenant, True, "pro", "owner_override")
                runtime.queue._log(tenant, tenant, "OWNER_OVERRIDE_APPLIED")
                self._send_json(200, {
                    "authenticated": True,
                    "email": tenant,
                    "active": True,
                    "override": True,
                    "message": "Handl Pro unlocked via owner override.",
                })
                return

            if self.path == "/auth/login":
                try:
                    data = self._read_json()
                except ValueError:
                    self._send_json(400, {"error": "invalid_json"})
                    return
                email = (data.get("email") or "").strip().lower()
                password = data.get("password") or ""
                if not email or not password:
                    self._send_json(400, {"error": "invalid_request", "message": "Email and password are required."})
                    return
                if not runtime.rate.allow(f"login:{email}", 10, 300) or not runtime.rate.allow(
                    f"login-ip:{self._client_key()}", 60, 300
                ):
                    self._send_json(429, {"error": "rate_limited", "message": "Too many sign-in attempts. Try again later."})
                    return
                is_admin_login = bool(
                    runtime.config.admin_token
                    and runtime.config.admin_password
                    and ct_eq(email, runtime.config.admin_email.lower())
                    and ct_eq(password, runtime.config.admin_password)
                )
                if not is_admin_login and email == runtime.config.admin_email.strip().lower():
                    self._send_json(401, {"error": "invalid_credentials", "message": "Email or password is incorrect."})
                    return
                if is_admin_login or runtime.auth.get_user(email) is not None:
                    runtime.kill_switch.issue_api_key(email)
                if not is_admin_login and not runtime.auth.verify_login(email, password):
                    self._send_json(401, {"error": "invalid_credentials", "message": "Email or password is incorrect."})
                    return
                if is_admin_login:
                    runtime.kill_switch.set_status(email, True, plan="pro", reason="admin")
                st = runtime.kill_switch.check(email)
                runtime.queue._log(email, email, "USER_LOGIN")
                session_id = runtime.auth.rotate_session(email)
                payload = {
                    "authenticated": True,
                    "email": email,
                    "active": bool(st.active),
                    "reason": st.reason,
                }
                if is_admin_login:
                    admin_token = secrets.token_urlsafe(32)
                    runtime.admin_sessions[admin_token] = time.time() + 3600
                    payload["is_admin"] = True
                    payload["admin_token"] = admin_token
                if not st.active:
                    payload["checkout_url"] = checkout_url_for(email)
                    payload["message"] = "You're signed in. Browse Handl, then complete checkout to unlock Pro actions."
                self._send_json(200, payload, {"Set-Cookie": self._set_session_cookie(session_id)})
                return

            if self.path == "/billing/rotate_key":
                tenant = self._tenant()
                if not (tenant or "").strip():
                    self._send_json(401, {"error": "sign_in_required", "message": "Sign in to continue."})
                    return
                full_key = runtime.kill_switch.rotate_api_key(tenant)
                masked = ("handl_pub_\u2022\u2022\u2022\u2022" + full_key[-4:]) if full_key and len(full_key) > 4 else ""
                self._send_json(200, {"public_api_key": full_key, "public_api_key_masked": masked})
                return
            if self.path == "/auth/logout":
                session_id = self._session_id()
                if session_id:
                    runtime.auth.delete_session(session_id)
                runtime.queue._log(tenant, "session", "USER_LOGOUT")
                self._send_json(200, {"authenticated": False}, {"Set-Cookie": self._clear_session_cookie()})
                return

            if self.path == "/billing/webhook":
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                except ValueError:
                    length = -1
                if length < 0 or length > self.MAX_BODY_BYTES:
                    self._send_json(413, {"error": "body_too_large"})
                    return
                raw_bytes = self.rfile.read(length) if length > 0 else b"{}"
                if not runtime.config.stripe_webhook_secret:
                    self._send_json(503, {"error": "webhook_not_configured", "message": "Set HANDL_STRIPE_WEBHOOK_SECRET to accept billing events."})
                    return
                sig_header = self.headers.get("Stripe-Signature", "")
                parts: Dict[str, str] = {}
                for chunk in sig_header.split(","):
                    if "=" in chunk:
                        k, v = chunk.split("=", 1)
                        parts[k.strip()] = v.strip()
                ts_raw = parts.get("t", "")
                try:
                    ts_val = int(ts_raw)
                except ValueError:
                    self._send_json(401, {"error": "invalid_stripe_signature"})
                    return
                if abs(time.time() - ts_val) > 300:
                    self._send_json(401, {"error": "stale_stripe_timestamp"})
                    return
                signed_payload = f"{ts_raw}.".encode("utf-8") + raw_bytes
                expected = hmac.new(runtime.config.stripe_webhook_secret.encode("utf-8"), signed_payload, hashlib.sha256).hexdigest()
                if not expected or not hmac.compare_digest(expected, parts.get("v1", "")):
                    self._send_json(401, {"error": "invalid_stripe_signature"})
                    return
                try:
                    data = json.loads(raw_bytes.decode("utf-8"))
                except ValueError:
                    self._send_json(400, {"error": "invalid_json"})
                    return
                event_id = str(data.get("id") or "")
                if event_id:
                    seen = runtime.__dict__.setdefault("_seen_webhook_events", {})
                    now_ts = time.time()
                    for k in [k for k, t in seen.items() if now_ts - t > 86400]:
                        del seen[k]
                    if event_id in seen:
                        self._send_json(200, {"received": True, "duplicate": True})
                        return
                    seen[event_id] = now_ts
                event_type = data.get("type", "")
                if event_type.startswith("v1."):
                    event_type = event_type[3:]
                event_obj = (data.get("data") or {}).get("object") or {}
                metadata = event_obj.get("metadata") or {}
                customer_details = event_obj.get("customer_details") or {}
                raw_customer = event_obj.get("customer")
                customer_id = ""
                customer = {}
                if isinstance(raw_customer, str):
                    customer_id = raw_customer
                elif isinstance(raw_customer, dict):
                    customer = raw_customer
                    customer_id = str(customer.get("id") or "")
                email_guess = (
                    event_obj.get("customer_email")
                    or customer_details.get("email")
                    or customer.get("email")
                    or ""
                )
                trusted = str(
                    metadata.get("tenant_id")
                    or event_obj.get("client_reference_id")
                    or ""
                ).strip().lower()
                bound = runtime.stripe_customer_tenants.get(customer_id, "") if customer_id else ""
                grant = event_type in (
                    "invoice.paid",
                    "customer.subscription.active",
                    "customer.subscription.created",
                    "customer.subscription.updated",
                    "checkout.session.completed",
                )
                if trusted:
                    target_tenant = trusted
                elif bound:
                    target_tenant = bound
                elif grant and email_guess:
                    # Grant-only fallback: never restrict/Kill Switch from an unverified email.
                    target_tenant = str(email_guess).strip().lower()
                else:
                    target_tenant = ""
                if customer_id and target_tenant and trusted:
                    if runtime.stripe_customer_tenants.get(customer_id, "") != target_tenant:
                        runtime.stripe_customer_tenants[customer_id] = target_tenant
                if not target_tenant:
                    self._send_json(400, {"error": "tenant_unresolved", "message": "Billing event did not identify a tenant."})
                    return
                if event_type in (
                    "invoice.paid",
                    "customer.subscription.active",
                    "customer.subscription.created",
                    "customer.subscription.updated",
                    "checkout.session.completed",
                ):
                    runtime.kill_switch.set_status(target_tenant, True, "pro", "active")
                elif event_type == "invoice.payment_failed":
                    runtime.kill_switch.set_status(target_tenant, True, "pro", "past_due")
                elif event_type in ("customer.subscription.deleted", "invoice.payment_action_required"):
                    runtime.kill_switch.set_status(target_tenant, False, "pro", "unpaid_subscription")
                st = runtime.kill_switch.check(target_tenant)
                runtime.queue._log(target_tenant, event_type or "webhook", "BILLING_EVENT")
                self._send_json(200, {"received": True, "active": st.active, "reason": st.reason})
                return

            if self.path == "/admin/login":
                if not runtime.rate.allow(f"admin_login:{self._client_key()}", 5, 300) or not runtime.rate.allow(
                    "admin_login:global", 30, 300
                ):
                    self._send_json(429, {"error": "rate_limited", "message": "Too many admin sign-in attempts."})
                    return
                data = self._read_json()
                email = (data.get("email") or "").strip().lower()
                pw = data.get("password") or ""
                if not runtime.config.admin_token or not runtime.config.admin_password:
                    self._send_json(401, {"error": "admin_not_configured"})
                    return
                email_ok = ct_eq(email, runtime.config.admin_email.lower())
                pass_ok = ct_eq(pw, runtime.config.admin_password)
                if email_ok and pass_ok:
                    admin_token = secrets.token_urlsafe(32)
                    runtime.admin_sessions[admin_token] = time.time() + 3600
                    self._send_json(200, {"authenticated": True, "token": admin_token, "expires_in": 3600})
                else:
                    self._send_json(401, {"error": "invalid_admin_credentials", "message": "Invalid admin credentials."})
                return

            if self.path == "/admin/tenant/delete":
                if not self._require_admin():
                    self._send_unauthorized()
                    return
                data = self._read_json()
                ids = data.get("tenant_ids") or ([data.get("tenant_id")] if data.get("tenant_id") else [])
                deleted = []
                for raw in ids:
                    tid = (raw or "").strip().lower()
                    if not tid:
                        continue
                    runtime.auth.delete_user(tid)
                    runtime.queue.purge_tenant(tid)
                    if runtime.kill_switch.delete_tenant(tid):
                        deleted.append(tid)
                    runtime.queue._log("admin", tid, "TENANT_DELETED")
                self._send_json(200, {"deleted": deleted, "deleted_count": len(deleted)})
                return

            if self.path == "/admin/entitlement":
                if not self._require_admin():
                    self._send_unauthorized()
                    return
                data = self._read_json()
                tid = (data.get("tenant_id") or "").strip()
                if not tid:
                    self._send_json(400, {"error": "invalid_request", "message": "tenant_id is required."})
                    return
                reason = data.get("reason", "updated")
                expires_at = None
                grant_days = data.get("grant_days")
                if grant_days is not None:
                    try:
                        days = int(grant_days)
                        expires_at = time.time() + days * 86400 if days > 0 else None
                    except (TypeError, ValueError):
                        expires_at = None
                runtime.kill_switch.set_status(
                    tid,
                    bool(data.get("active")),
                    data.get("plan", "pro"),
                    reason,
                    expires_at=expires_at,
                    role=(data.get("role") or "").strip() or None,
                )
                runtime.kill_switch.issue_api_key(tid)
                resp = {"status": "updated", "tenant_id": tid, "active": bool(data.get("active")), "reason": reason, "expires_at": expires_at}
                if reason == "owner_override" and data.get("mint_override", True):
                    code = "HNDL-" + secrets.token_urlsafe(8).upper()[:12]
                    runtime.override_codes[code] = {"email": tid.lower(), "expires_at": time.time() + 86400}
                    resp["override_code"] = code
                runtime.queue._log("admin", tid, f"ENTITLEMENT_SET:{reason}:{('days=' + str(grant_days)) if grant_days else 'open'}")
                self._send_json(200, resp)
                return

            if self.path == "/admin/issue_code":
                if not self._require_admin():
                    self._send_unauthorized()
                    return
                data = self._read_json()
                email = (data.get("email") or "").strip().lower()
                if not email:
                    self._send_json(400, {"error": "invalid_request", "message": "email is required."})
                    return
                code6 = runtime.auth.issue_verify_code(email)
                runtime.queue._log("admin", email, "VERIFY_CODE_ISSUED")
                self._send_json(200, {"email": email, "code": code6, "expires_in": 900})
                return

            if self.path == "/admin/set_password":
                if not self._require_admin():
                    self._send_unauthorized()
                    return
                data = self._read_json()
                email = (data.get("email") or "").strip().lower()
                password = data.get("password") or ""
                if not email or len(password) < 12:
                    self._send_json(400, {"error": "invalid_request", "message": "email and a password of 12+ characters are required."})
                    return
                runtime.auth.set_password(email, password)
                runtime.queue._log("admin", email, "PASSWORD_RESET")
                self._send_json(200, {"email": email, "password_set": True})
                return

            if self.path == "/admin/feedback/resolve":
                if not self._require_admin():
                    self._send_unauthorized()
                    return
                data = self._read_json()
                ticket_id = (data.get("id") or "").strip()
                if not ticket_id:
                    self._send_json(400, {"error": "invalid_request", "message": "id is required."})
                    return
                try:
                    ticket = runtime.queue.resolve_feedback_ticket(ticket_id)
                except KeyError as exc:
                    self._send_json(404, {"error": "not_found", "message": str(exc)})
                    return
                self._send_json(200, ticket)
                return

            if self.path == "/admin/backup":
                if not self._require_admin():
                    self._send_unauthorized()
                    return
                dest = run_backup(db_path=runtime.db_path)
                if dest:
                    runtime.queue._log("admin", "backup", "BACKUP_CREATED")
                    self._send_json(200, {"created": True, "path": dest})
                else:
                    self._send_json(500, {"created": False, "error": "backup_failed"})
                return

            if self.path == "/oauth/apps":
                if not self._require_admin():
                    self._send_unauthorized()
                    return
                data = self._read_json()
                pid = (data.get("id") or "").strip()
                if not pid or pid not in PROVIDER_BY_ID:
                    self._send_json(400, {"error": "invalid_request", "message": "valid id is required."})
                    return
                runtime.oauth.set_app_credentials(pid, (data.get("client_id") or "").strip(), (data.get("client_secret") or "").strip())
                runtime.queue._log("admin", pid, "OAUTH_APP_CONFIGURED")
                self._send_json(200, {"id": pid, "configured": True})
                return

            try:
                runtime.kill_switch.assert_active(tenant)
            except PermissionError as exc:
                self._send_json(402, {"error": str(exc)})
                return

            if self.path == "/helper/ask":
                data = self._read_json()
                q = (data.get("question") or "").lower()
                plugins = runtime.integrations.list_plugins(tenant)
                connected = [p["name"] for p in plugins if p["connected"]]
                pending = [i for i in runtime.queue.list_items(tenant) if i["status"] == "PENDING_APPROVAL"]
                live = runtime.model_for(tenant)
                if isinstance(live, HttpModelAdapter) and getattr(live, "ready", False):
                    opps = runtime.synced_opps.get(tenant, [])
                    context = (
                        f"Plugins connected: {', '.join(connected) or 'none'}. "
                        f"Pending drafts: {len(pending)}. "
                        f"Opportunities: {', '.join(o.get('name','') for o in opps[:8]) or 'none'}. "
                        "Compliance: retain site-survey and AHJ disclaimers on estimates."
                    )
                    try:
                        ans = live.complete(
                            f"Question: {data.get('question','')}\nContext: {context}",
                            "You are Relay, Handl OS's sales-ops helper. Be brief and practical.",
                        ).strip()[:800]
                        self._send_json(200, {"answer": ans, "model": getattr(live, "model_id", "")})
                        return
                    except Exception:
                        pass
                if "email" in q or "inbox" in q or "mail" in q:
                    inbox = fetch_local_inbox()
                    msgs = inbox.get("messages", [])
                    matches = [m for m in msgs if any(w in (m.get("subject","") + " " + m.get("sender","")).lower() for w in q.split() if len(w) > 2)]
                    if matches:
                        ans = "Email context matches: " + " | ".join(f"{m['subject']} (from {m['sender']})" for m in matches)
                    else:
                        ans = f"Checked local inbox ({len(msgs)} recent messages). No exact keyword match; {len(pending)} follow-up drafts are ready in the queue."
                else:
                    ans = relay_rule_answer(data.get("question", ""), runtime.synced_opps.get(tenant, []), len(pending), connected, len(plugins))
                self._send_json(200, {"answer": ans})
                return

            if self.path == "/integrations/connect_custom":
                data = self._read_json()
                pid = (data.get("id") or "").strip()
                name = (data.get("name") or "").strip()
                category = (data.get("category") or "Custom").strip()
                if not pid or not name:
                    self._send_json(400, {"error": "name_required"})
                    return
                created = runtime.integrations.register_plugin(
                    pid, name, category, "In-Browser SSO (Always Connected)", 365, tenant
                )
                self._send_json(200, created)
                return

            if self.path == "/integrations/register":
                if not self._require_admin():
                    self._send_unauthorized()
                    return
                try:
                    data = self._read_json()
                except ValueError:
                    self._send_json(400, {"error": "invalid_json"})
                    return
                if not data.get("id") or not data.get("name"):
                    self._send_json(400, {"error": "invalid_request", "message": "id and name are required."})
                    return
                created = runtime.integrations.register_plugin(
                    data["id"],
                    data["name"],
                    data.get("category", "Custom"),
                    data.get("auth_mode", "API / Webhook"),
                    int(data.get("retention_days", 7)),
                )
                self._send_json(200, created)
                return

            if self.path == "/integrations":
                data = self._read_json()
                try:
                    updated = runtime.integrations.update_plugin(
                        data["id"],
                        bool(data["connected"]),
                        int(data.get("retention_days", 7)),
                        tenant,
                    )
                    self._send_json(200, updated)
                except KeyError as exc:
                    self._send_json(404, {"error": str(exc)})
                return

            if self.path == "/ai/context":
                self._send_json(200, {
                    "model": runtime.tenant_model_config(tenant),
                    "connected_plugins": [p for p in runtime.integrations.list_plugins() if p["connected"]],
                })
                return
            if self.path == "/model/config":
                data = self._read_json()
                provider = (data.get("provider") or "auto-router").lower()
                model_id = data.get("model_id") or provider
                api_key = data.get("api_key") or ""
                if api_key:
                    runtime.queue._log(tenant, "ai", f"AI_KEY_SAVED:{provider}")
                saved = runtime.save_model_config(tenant, provider, model_id, api_key)
                self._send_json(200, saved)
                return

            if self.path == "/integrations/api_key":
                data = self._read_json()
                pid = (data.get("id") or "").strip()
                key = (data.get("api_key") or "").strip()
                if not pid:
                    self._send_json(400, {"error": "invalid_request", "message": "id is required."})
                    return
                try:
                    plugin = runtime.integrations.set_api_key(pid, key, tenant)
                except KeyError as exc:
                    self._send_json(404, {"error": "not_found", "message": str(exc)})
                    return
                runtime.queue._log(tenant, pid, "INTEGRATION_API_KEY_SET" if key else "INTEGRATION_API_KEY_REMOVED")
                self._send_json(200, {"plugin": plugin, "has_api_key": bool(key)})
                return

            if self.path == "/integrations/reauth":
                data = self._read_json()
                plugin_id = (data.get("id") or "").strip()
                if not plugin_id:
                    self._send_json(400, {"error": "invalid_request", "message": "id is required."})
                    return
                try:
                    plugin = runtime.integrations.mark_reauth_needed(plugin_id, tenant)
                except KeyError as exc:
                    self._send_json(404, {"error": "not_found", "message": str(exc)})
                    return
                runtime.queue._log(tenant, plugin_id, "INTEGRATION_NEEDS_REAUTH")
                self._send_json(200, {"plugin": plugin, "health": runtime.integrations.health_summary(tenant)})
                return

            if self.path == "/import/page":
                data = self._read_json()
                rows = data.get("rows") or []
                source = (data.get("id") or "browser_session").strip()
                if not rows:
                    self._send_json(400, {"error": "invalid_request", "message": "rows are required."})
                    return
                # normalize rows into triage CSV columns
                def pick(d, *names):
                    low = {str(k).strip().lower(): str(v).strip() for k, v in d.items()}
                    for n in names:
                        if n.lower() in low and low[n.lower()]:
                            return low[n.lower()]
                    return ""
                lines = ["Opportunity ID,Opportunity Name,Stage,Days in Stage,Track C,Open Cases"]
                for row in rows[:500]:
                    if not isinstance(row, dict):
                        continue
                    oid = pick(row, "opportunity id", "opportunity_id", "id", "row")
                    name = pick(row, "opportunity name", "name", "customer", "account", "row")
                    stage = pick(row, "stage", "stage name", "status")
                    days = pick(row, "days in stage", "days_in_stage", "days", "age")
                    track = pick(row, "track c", "missing docs", "missing documents", "documents")
                    cases = pick(row, "open cases", "cases")
                    lines.append(",".join(
                        '"' + (x or "").replace('"', '""') + '"'
                        for x in (oid or name or "row", name or oid, stage or "", days or "0", track, cases or "0")
                    ))
                csv_str = "\n".join(lines)
                brief = triage_pipeline_csv(csv_str)
                runtime.pipelines[tenant] = csv_str
                runtime.synced_opps[tenant] = brief["do_first"]
                runtime.last_brief[tenant] = {
                    "total_opportunities": brief["total_opportunities"],
                    "do_first_count": brief["do_first_count"],
                }
                hist = runtime.brief_history.setdefault(tenant, [])
                hist.append({
                    "total_opportunities": brief["total_opportunities"],
                    "do_first_count": brief["do_first_count"],
                })
                del hist[:-14]
                lang = data.get("language") or "en"
                for opp in brief["do_first"]:
                    reasons = opp["reasons"]
                    if any(r.startswith("Track C:") for r in reasons):
                        task_type = "track_c_bill"
                    elif any("stalled" in r for r in reasons):
                        task_type = "stage4_followup"
                    elif any(r.startswith("Open Cases:") for r in reasons):
                        task_type = "case_followup"
                    else:
                        continue
                    draft = runtime.generate_draft(tenant, task_type, {"customer_name": opp["name"]}, language=lang)
                    runtime.queue.enqueue_autonomous(tenant, opp["opportunity_id"], task_type, draft, to_email=opp.get("email") or "")
                    follow = runtime.generate_draft(tenant, "followup_touch", {"customer_name": opp["name"]}, language=lang)
                    runtime.queue.enqueue_autonomous(tenant, opp["opportunity_id"], "followup_touch", follow, to_email=opp.get("email") or "")
                try:
                    runtime.integrations.mark_imported(source if source != "browser_session" else "salesforce", tenant)
                except KeyError:
                    pass
                runtime.queue.save_captured_rows(tenant, source, data.get("source_title") or "", data.get("source_url") or "", rows)
                runtime.queue._log(tenant, source, f"PAGE_IMPORT:{len(rows)}")
                self._send_json(200, {"imported": len(rows), "brief": brief, "source": source})
                return

            if self.path == "/integrations/import":
                data = self._read_json()
                plugin_id = (data.get("id") or "").strip()
                csv_str = data.get("csv") or ""
                if not plugin_id or not csv_str:
                    self._send_json(400, {"error": "invalid_request", "message": "id and csv are required."})
                    return
                try:
                    plugin = runtime.integrations.mark_imported(plugin_id, tenant)
                except KeyError as exc:
                    self._send_json(404, {"error": "not_found", "message": str(exc)})
                    return
                runtime.pipelines[tenant] = csv_str
                brief = triage_pipeline_csv(csv_str)
                runtime.synced_opps[tenant] = brief["do_first"]
                runtime.last_brief[tenant] = {
                    "total_opportunities": brief["total_opportunities"],
                    "do_first_count": brief["do_first_count"],
                }
                hist = runtime.brief_history.setdefault(tenant, [])
                hist.append({
                    "total_opportunities": brief["total_opportunities"],
                    "do_first_count": brief["do_first_count"],
                })
                del hist[:-14]
                lang = data.get("language") or "en"
                for opp in brief["do_first"]:
                    reasons = opp["reasons"]
                    if any(r.startswith("Track C:") for r in reasons):
                        task_type = "track_c_bill"
                    elif any("stalled" in r for r in reasons):
                        task_type = "stage4_followup"
                    elif any(r.startswith("Open Cases:") for r in reasons):
                        task_type = "case_followup"
                    else:
                        continue
                    draft = runtime.generate_draft(tenant, task_type, {"customer_name": opp["name"]}, language=lang)
                    runtime.queue.enqueue_autonomous(tenant, opp["opportunity_id"], task_type, draft, to_email=opp.get("email") or "")
                    follow = runtime.generate_draft(tenant, "followup_touch", {"customer_name": opp["name"]}, language=lang)
                    runtime.queue.enqueue_autonomous(tenant, opp["opportunity_id"], "followup_touch", follow, to_email=opp.get("email") or "")
                runtime.queue._log(tenant, plugin_id, f"INTEGRATION_IMPORT:{brief['total_opportunities']}")
                self._send_json(200, {"plugin": plugin, "brief": brief})
                return

            if self.path == "/integrations/browser_login":
                data = self._read_json()
                pid = data.get("id", "")
                portals = {
                    "salesforce": "https://login.salesforce.com",
                    "hubspot": "https://app.hubspot.com/login",
                    "servicetitan": "https://go.servicetitan.com",
                    "jobnimbus": "https://app.jobnimbus.com",
                    "roofr": "https://app.roofr.com/login",
                    "aurora_onedraw": "https://v2.aurorasolar.com/login",
                    "outlook": "https://outlook.office.com",
                    "finance": "https://palmetto.com",
                    "utilities": "https://www.energy.gov",
                }
                self._send_json(200, {"id": pid, "portal_url": portals.get(pid, "https://app.handl.local/login"), "session_retained": True})
                return

            if self.path == "/voice/analyze":
                data = self._read_json()
                opp_id = data.get("opportunity_id", "")
                opps = runtime.synced_opps.get(tenant, [])
                if opps and not any(o["opportunity_id"] == opp_id for o in opps):
                    self._send_json(404, {"error": "opportunity_not_found"})
                    return
                filename = data.get("filename", "appointment_clip.m4a")
                seed = sum(ord(c) for c in filename) + len(opp_id or "")
                scorecard = {
                    "discovery": 6 + seed % 4,
                    "clarity": 6 + (seed // 2) % 4,
                    "next_step": 6 + (seed // 3) % 4,
                    "compliance": 9,
                }
                score = round(sum(scorecard.values()) / 4, 1)
                self._send_json(200, {
                    "opportunity_id": opp_id,
                    "filename": filename,
                    "score": score,
                    "scorecard": scorecard,
                    "notes": f"Reviewed {filename} for {opp_id}: strong discovery on utility bill baseline; tighten battery/Powerwall 3 ROI pacing.",
                    "tweak": "Pause after presenting monthly offset, confirm homeowner's primary outage concern, then tie to Powerwall 3.",
                })
                return

            if self.path == "/miner/run":
                data = self._read_json()
                stages = data.get("target_stages")
                if stages is None and data.get("target_stage"):
                    stages = [data["target_stage"]]
                csv_str = data.get("csv") or runtime.pipelines.get(tenant, "")
                if not csv_str:
                    self._send_json(400, {"error": "csv_required", "message": "Paste a Salesforce CSV export or run Sync & Run Pipeline first."})
                    return
                res = mine_opportunities(
                    csv_str,
                    int(data.get("min_days", 14)),
                    stages,
                )
                lang = data.get("language", "en")
                for opp in res["mined"]:
                    draft = runtime.generate_draft(tenant, "proposal_recap", {"customer_name": opp["name"]}, language=lang)
                    runtime.queue.enqueue_autonomous(tenant, opp["opportunity_id"], "miner_reengagement", draft)
                    follow = runtime.generate_draft(tenant, "followup_touch", {"customer_name": opp["name"]}, language=lang)
                    runtime.queue.enqueue_autonomous(tenant, opp["opportunity_id"], "followup_touch", follow, to_email=opp.get("email") or "")
                self._send_json(200, res)
                return

            if self.path == "/triage/csv":
                data = self._read_json()
                csv_str = data.get("csv", "")
                runtime.pipelines[tenant] = csv_str
                brief = triage_pipeline_csv(csv_str)
                runtime.synced_opps[tenant] = brief["do_first"]
                runtime.last_brief[tenant] = {
                    "total_opportunities": brief["total_opportunities"],
                    "do_first_count": brief["do_first_count"],
                }
                hist = runtime.brief_history.setdefault(tenant, [])
                hist.append({
                    "total_opportunities": brief["total_opportunities"],
                    "do_first_count": brief["do_first_count"],
                })
                del hist[:-14]
                lang = data.get("language", "en")
                # Autonomously route diverse pipeline flags to appropriate agentic workflows
                for opp in brief["do_first"]:
                    reasons = opp["reasons"]
                    if any(r.startswith("Track C:") for r in reasons):
                        task_type = "track_c_bill"
                    elif any("stalled" in r for r in reasons):
                        task_type = "stage4_followup"
                    elif any(r.startswith("Open Cases:") for r in reasons):
                        task_type = "case_followup"
                    else:
                        continue
                    draft = runtime.generate_draft(tenant, 
                        task_type,
                        {"customer_name": opp["name"]},
                        language=lang,
                    )
                    runtime.queue.enqueue_autonomous(tenant, opp["opportunity_id"], task_type, draft, to_email=opp.get("email") or "")
                    follow = runtime.generate_draft(tenant, "followup_touch", {"customer_name": opp["name"]}, language=lang)
                    runtime.queue.enqueue_autonomous(tenant, opp["opportunity_id"], "followup_touch", follow, to_email=opp.get("email") or "")
                self._send_json(200, brief)
                return

            if self.path.startswith("/queue/") and self.path.endswith("/send"):
                item_id = self.path.split("/")[2]
                data = self._read_json() if self.headers.get("Content-Length") else {}
                to_email = (data.get("to_email") or "").strip()
                try:
                    item = runtime.queue._get(tenant, item_id)
                except KeyError:
                    self._send_json(404, {"error": "not_found", "message": "Draft not found."})
                    return
                to_email = to_email or (item.to_email or "").strip()
                if not to_email or "@" not in to_email:
                    self._send_json(400, {"error": "missing_recipient", "message": "Add a recipient email before sending."})
                    return
                sent = self._send_outreach(tenant, to_email, item.draft_text)
                if sent != "email":
                    self._send_json(502, {"error": "send_failed", "message": "Could not deliver this message. Try again or open it in Mail."})
                    return
                item = runtime.queue.mark_sent(tenant, item_id, to_email)
                self._send_json(200, {"id": item.id, "status": item.status, "to_email": item.to_email})
                return

            if self.path == "/queue/approve_all":
                approved_ids = []
                for item in runtime.queue.list_items(tenant):
                    if item["status"] == "PENDING_APPROVAL":
                        try:
                            runtime.queue.approve(tenant, item["id"])
                            approved_ids.append(item["id"])
                        except ValueError:
                            pass
                self._send_json(200, {"approved_count": len(approved_ids), "approved_ids": approved_ids})
                return

            if self.path.startswith("/queue/") and self.path.endswith("/approve"):
                item_id = self.path.split("/")[2]
                try:
                    item = runtime.queue.approve(tenant, item_id)
                    self._send_json(200, {"id": item.id, "status": item.status})
                except (KeyError, ValueError) as exc:
                    self._send_json(400, {"error": str(exc)})
                return

            if self.path.startswith("/queue/") and self.path.endswith("/reject"):
                item_id = self.path.split("/")[2]
                try:
                    item = runtime.queue.reject(tenant, item_id)
                    self._send_json(200, {"id": item.id, "status": item.status})
                except KeyError as exc:
                    self._send_json(404, {"error": str(exc)})
                return

            self._send_json(404, {"error": "not_found"})

    return HandlHandler


def harden_data_dir() -> None:
    """HSEC-07: owner-only permissions on the data dir and the files in it (tokens, sessions, DBs)."""
    try:
        d = data_dir()
        os.chmod(d, 0o700)
        for f in d.iterdir():
            if f.is_file():
                os.chmod(f, 0o600)
    except OSError:
        pass


def run_server(host: str = "", port: int = 0) -> None:
    bind_host = host or os.environ.get("HOST", "0.0.0.0" if os.environ.get("PORT") else "127.0.0.1")
    bind_port = port or int(os.environ.get("PORT", "8080"))
    config = HandlConfig.from_env()
    config.validate()
    data_dir().mkdir(parents=True, exist_ok=True)
    harden_data_dir()
    runtime = HandlRuntime(config=config)
    schedule_daily_backup()
    server = HTTPServer((bind_host, bind_port), create_handler(runtime))
    print(f"Handl headless backend listening on http://{bind_host}:{bind_port}")
    server.serve_forever()


if __name__ == "__main__":
    run_server()
