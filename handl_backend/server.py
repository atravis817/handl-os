"""Minimalist headless REST API for Handl (decoupled for custom frontend masking)."""

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import smtplib
import ssl
import sys
import time
from email.message import EmailMessage
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, quote, urlencode, urlparse
from urllib import request as urlrequest
from urllib.error import URLError

from approval_queue import ApprovalQueue
import crm_sync
import db as dbmod
from authority import (
    AUTH_AUTO,
    AUTH_GATED,
    AUTH_NEEDS_YOU,
    CAP_ENROLL_SEQUENCE,
    CAP_READ_PII,
    COMPLAINT_SIGNALS,
    DEFAULT_POLICY,
    GRANTABLE_CAPABILITIES,
    SEND_AUTHORITY_ENABLED,
    VALID_CAPABILITIES,
    template_hash,
)
from agents import AgentRegistry
from adoption import AdoptionCoach, signals_from_runtime, SETUP_STEPS
from auth_store import AuthStore, MIN_PASSWORD_LENGTH, data_dir
from backup import run_backup, schedule_daily_backup, warn_if_no_s3
from delivery import DeliveryChecklist, is_won_stage
from entitlement import (
    EntitlementKillSwitch,
    VALID_AGENT_SCOPES,
    DEFAULT_AGENT_SCOPE,
    VALID_ROLES,
    ROLE_RANK,
    normalize_role,
    role_allows,
    filter_visible,
    parse_flags,
    format_flags,
    KNOWN_FLAGS,
    TRIAL_DAYS,
    FREE_MAX_SEATS,
    FREE_TRIAGE_DAILY_LIMIT,
    platform_ai_enabled,
)
from integrations import IntegrationManager
from intake_agent import VirtualIntakeAgent
from mail_intake import fetch_local_inbox
from ai_client import HttpModelAdapter, adapter_for
from oauth_client import (
    LOGIN_PROVIDER_IDS,
    OAUTH_PROVIDERS,
    PROVIDER_BY_ID,
    OAuthStore,
    OAuthToken,
    build_authorize_url,
    build_login_authorize_url,
    exchange_code,
    fetch_identity,
    new_pkce,
)
from model_adapter import DefaultTemplateAdapter
from orgs import OrgStore, looks_like_email, personal_org_id
from sequences import SequenceEngine
from stale_pipeline import (
    DEFAULT_STALE_DAYS,
    StalePipelineStore,
    apply_voice_changes,
    build_stale_report,
    default_filters,
    relay_stale_answer,
    report_rows_for_rep,
    report_to_pdf,
    report_to_xlsx,
)
from triage import (
    deal_brief,
    mine_opportunities,
    second_chance_flag,
    triage_pipeline_csv,
)
from autopilot import (
    assert_guardrails,
    set_tenant_blocked_provider,
    auto_enroll_stale_report,
    enroll_stale_report_draft_only,
    one_line_recommendation,
    split_stale_report_rows,
    stale_row_opportunity,
)
from movement import (
    AUTH_NEEDS_YOU as MOVEMENT_NEEDS_YOU,
    build_movement,
)
from intake_media import (
    MediaIntakeStore,
    context_to_draft_fields,
    extract_deal_context,
    schedule_media_purge,
    KIND_AUDIO,
    KIND_PHOTO,
    KIND_TEMPLATE,
)
from style_profile import StyleProfileStore, apply_style, style_summary
from template_fill import (
    builtin_proposal,
    fill_and_guard,
    fill_template,
    is_proposal_task,
)
from outbound import (
    HumanSendError,
    MockSmsProvider,
    MOCK_SMS,
    clean_phone,
    draft_sms,
    one_push_approve_send_sms,
)
from proposal_followup import (
    MOCK_EMAIL,
    ProposalFollowupError,
    ProposalFollowupStore,
    one_push_approve_send_email,
    proposal_screen,
)
from digest import (
    DEFAULT_SNOOZE_HOURS,
    VALID_VETO_ACTIONS,
    VETO_DISMISS,
    VETO_SNOOZE,
    DigestVetoStore,
    build_digest,
)

HANDL_VERSION = "2.2.7"
CHECKOUT_URL = os.environ.get("HANDL_CHECKOUT_URL", "").strip()
_LAST_DELIVERY_ERROR = ""


def _ai_models_json() -> str:
    """Current model ids (env-overridable) for the AI settings picker."""
    from ai_client import default_model

    return json.dumps({
        provider: default_model(provider)
        for provider in ("openai", "anthropic", "gemini", "grok")
    })


def ct_eq(a: str, b: str) -> bool:
    """Constant-time string compare that does not crash on non-ASCII input."""
    return hmac.compare_digest(a.encode("utf-8", "replace"), b.encode("utf-8", "replace"))


def email_verify_required() -> bool:
    """Default 1: trial starts only after email verification. 0 = local dev shortcut."""
    raw = (os.environ.get("HANDL_REQUIRE_EMAIL_VERIFY") or "1").strip()
    return raw not in ("0", "false", "False", "no", "off")


def checkout_url_for(email: str) -> str:
    """Payment Link with the payer's email prefilled so the webhook can resolve the tenant."""
    if not CHECKOUT_URL:
        return ""
    sep = "&" if "?" in CHECKOUT_URL else "?"
    return f"{CHECKOUT_URL}{sep}prefilled_email={quote(email)}&client_reference_id={quote(email)}"


_FLAG_BLOCK_RE = re.compile(r"<!--IF:([a-z0-9_]+)-->(.*?)<!--/IF:\1-->", re.S)


def apply_feature_flags(html: str, enabled: List[str]) -> str:
    """Drop <!--IF:flag--> blocks whose flag is off; markers never reach the browser."""
    enabled_set = set(enabled or [])

    def _sub(match: "re.Match") -> str:
        return match.group(2) if match.group(1) in enabled_set else ""

    return _FLAG_BLOCK_RE.sub(_sub, html)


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
        set_tenant_blocked_provider(self.kill_switch.tenant_blocked_domains)
        self.auth = AuthStore(db_path=db_path)
        # Phase 4: multi-seat orgs — session resolves to (user_email, org_id, role).
        self.orgs = OrgStore(db_path=db_path)
        # HSEC-01: the admin identity is config-only; remove any self-registered account squatting on it.
        _adm = (self.config.admin_email or "").strip().lower()
        if _adm and self.auth.get_user(_adm) is not None:
            self.auth.delete_user(_adm)
        self.model = DefaultTemplateAdapter()
        self.model_config: Dict[str, Dict[str, str]] = {}
        self.queue = ApprovalQueue(db_path=db_path)
        self.agents = AgentRegistry(db_path=db_path)
        self.sequences = SequenceEngine(db_path=db_path)
        # Read-only Salesforce stale-pipeline reports + saved filter presets.
        self.stale = StalePipelineStore(db_path=db_path)
        self.stale_reports: Dict[str, Dict[str, Any]] = {}
        self.stale_csvs: Dict[str, str] = {}
        self.stale_contacts: Dict[str, str] = {}
        self.delivery = DeliveryChecklist(db_path=db_path)
        # Authority layer (Step 1): scopes/caps/policy/audit. Send authority remains OFF.
        from authority import AuthorityStore
        self.authority = AuthorityStore(db_path=db_path)
        # Vision end-scope: sealed media intake + per-tenant style learning.
        if self.config.session_secret and not os.environ.get("HANDL_TOKEN_KEY") and not os.environ.get("HANDL_SESSION_SECRET"):
            os.environ["HANDL_SESSION_SECRET"] = self.config.session_secret
        self.media_intake = MediaIntakeStore(
            db_path=db_path,
            audit=lambda **kw: self.authority.append_audit(
                tenant_id=kw.get("tenant_id", ""),
                agent_id=kw.get("agent_id", "system"),
                action=kw.get("action", "media_purge"),
                authority_state=kw.get("authority_state", AUTH_GATED),
                policy_clause=kw.get("policy_clause", "intake_retention"),
                before=kw.get("before"),
                after=kw.get("after"),
                reversibility=kw.get("reversibility", "irreversible"),
                reversible=kw.get("reversible", False),
                actor=kw.get("actor", "system"),
                detail=kw.get("detail", ""),
            ),
        )
        self.style_profiles = StyleProfileStore(db_path=db_path)
        self.sms_provider = MOCK_SMS
        self.email_provider = MOCK_EMAIL
        self.proposal_followups = ProposalFollowupStore(
            db_path=db_path,
            audit=lambda t, i, a: self.queue._log(t, i, a),
        )
        # Digest vetoes (dismiss/snooze): prompt-lane only, never a send path.
        self.digest_vetoes = DigestVetoStore(db_path=db_path)
        self.intake_agent = VirtualIntakeAgent(queue=self.queue, agents=self.agents)
        self.integrations = IntegrationManager(db_path=db_path)
        self.adoption = AdoptionCoach(store=self.kill_switch)
        self.override_codes: Dict[str, str] = {}
        # Live pipeline state. Sandbox tenants write to the shadow buckets instead so
        # live Mission/Pipeline counts and billing never mix in sandbox rows.
        self.pipelines: Dict[str, str] = {}
        self.last_brief: Dict[str, Dict[str, int]] = {}
        self.brief_history: Dict[str, List[Dict[str, int]]] = {}
        self.synced_opps: Dict[str, List[Dict[str, Any]]] = {}
        self.pipelines_sbx: Dict[str, str] = {}
        self.last_brief_sbx: Dict[str, Dict[str, int]] = {}
        self.synced_opps_sbx: Dict[str, List[Dict[str, Any]]] = {}
        self.admin_sessions: Dict[str, float] = {}
        self.stripe_customer_tenants: Dict[str, str] = {}
        self.agent_key = getattr(self.config, "agent_key", "") or os.environ.get("HANDL_AGENT_API_KEY", "")
        self.rate = RateLimiter()
        if self.agent_key:
            self.kill_switch.set_status("agent@handl", True, "pro", "active")

        self._conn = dbmod.connection(str(db_path) if db_path else str(data_dir() / "handl.db"))
        self.oauth = OAuthStore(str(db_path) if db_path else "")
        # Phase 6: read-only CRM sync cursors (per org + provider).
        self.crm_cursors = crm_sync.SyncCursorStore(str(db_path) if db_path else "")
        # HSEC: seal any legacy plaintext AI credentials at rest.
        self.migrate_ai_credentials()

    def active_email_provider(self) -> Any:
        """Return custom injected provider, live Resend when configured, or default mock."""
        if self.email_provider is not None and self.email_provider is not MOCK_EMAIL:
            return self.email_provider
        from delivery_providers import ResendEmailProvider
        live = ResendEmailProvider()
        if live.configured():
            return live
        return self.email_provider

    def active_sms_provider(self) -> Any:
        """Return custom injected provider, live Twilio when configured, or default mock."""
        if self.sms_provider is not None and self.sms_provider is not MOCK_SMS:
            return self.sms_provider
        from delivery_providers import TwilioSmsProvider
        live = TwilioSmsProvider()
        if live.configured():
            return live
        return self.sms_provider

    def ingest_pipeline_csv(self, tenant: str, csv_str: str, source: str = "crm_sync") -> Dict[str, Any]:
        """Feed synced CSV into the live pipeline state Mission/Pipeline read (and persist)."""
        brief = triage_pipeline_csv(csv_str)
        sbx = self.sandbox_on(tenant)
        if sbx:
            self.pipelines_sbx[tenant] = csv_str
            self.synced_opps_sbx[tenant] = brief["do_first"]
            self.last_brief_sbx[tenant] = {
                "total_opportunities": brief["total_opportunities"],
                "do_first_count": brief["do_first_count"],
            }
            try:
                dbmod.save_pipeline_snapshot(
                    self.db_path,
                    tenant,
                    csv_str,
                    self.synced_opps_sbx[tenant],
                    self.last_brief_sbx[tenant],
                    [],
                    sandbox=True,
                )
            except Exception:
                pass
        else:
            self.pipelines[tenant] = csv_str
            self.synced_opps[tenant] = brief["do_first"]
            self.last_brief[tenant] = {
                "total_opportunities": brief["total_opportunities"],
                "do_first_count": brief["do_first_count"],
            }
            hist = self.brief_history.setdefault(tenant, [])
            hist.append({
                "total_opportunities": brief["total_opportunities"],
                "do_first_count": brief["do_first_count"],
            })
            del hist[:-14]
            try:
                dbmod.save_pipeline_snapshot(
                    self.db_path,
                    tenant,
                    csv_str,
                    self.synced_opps[tenant],
                    self.last_brief[tenant],
                    hist,
                    sandbox=False,
                )
            except Exception:
                pass
        try:
            self.integrations.mark_imported(source, tenant)
        except Exception:
            pass
        return brief

    def run_crm_sync(self, tenant: str, provider: str = "") -> List[Dict[str, Any]]:
        """Sync one (or every connected) CRM provider for an org; read-only."""
        wanted = [provider.strip().lower()] if provider else ["salesforce", "hubspot"]
        results: List[Dict[str, Any]] = []
        for prov in wanted:
            if prov not in ("salesforce", "hubspot"):
                out = crm_sync.SyncOutcome(False, prov, error="unsupported_provider", message="Only Salesforce and HubSpot sync today.")
                results.append(out.to_dict())
                continue
            out = crm_sync.sync_provider(
                prov, tenant,
                token_store=self.oauth,
                cursor_store=self.crm_cursors,
            )
            if out.ok and out.csv_text:
                self.ingest_pipeline_csv(tenant, out.csv_text)
            results.append(out.to_dict())
        return results

    def default_model_config(self) -> Dict[str, str]:
        return {"provider": "any-agentic-model", "model_id": "auto-router", "ai_connected": False}

    def tenant_model_config(self, tenant: str) -> Dict[str, str]:
        cfg = dict(self.model_config.get(tenant, self.default_model_config()))
        cfg["ai_connected"] = bool(cfg.get("api_key"))
        cfg.pop("api_key", None)
        return cfg

    def stale_answer(self, tenant: str, data: Optional[Dict[str, Any]] = None) -> str:
        """Relay's "what is stuck/stale" answer, optionally driving a report from CSV."""
        data = data or {}
        if not self.stale_csvs.get(tenant):
            self.stale_csvs[tenant] = dbmod.load_stale_payload(self.db_path, tenant, "csv")
        if not self.stale_reports.get(tenant):
            raw = dbmod.load_stale_payload(self.db_path, tenant, "report")
            if raw:
                try:
                    self.stale_reports[tenant] = json.loads(raw)
                except (ValueError, TypeError):
                    pass
        csv_str = (data.get("csv") or self.stale_csvs.get(tenant, "") or "").strip()
        if csv_str and (data.get("csv") or not self.stale_reports.get(tenant)):
            try:
                report = build_stale_report(
                    csv_str,
                    filters=data.get("filters") or {},
                    contacts_csv=data.get("contacts_csv") or "",
                    as_of=data.get("as_of") or None,
                )
                self.stale_reports[tenant] = report
                self.stale_csvs[tenant] = csv_str
                try:
                    dbmod.save_stale_payload(self.db_path, tenant, "report", json.dumps(report))
                    dbmod.save_stale_payload(self.db_path, tenant, "csv", csv_str)
                except Exception:
                    pass
            except Exception:
                pass
        return relay_stale_answer(self.stale_reports.get(tenant))

    def _ensure_ai_credentials_table(self) -> None:
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS ai_credentials (tenant_id TEXT PRIMARY KEY, provider TEXT, model_id TEXT, api_key TEXT)"
        )

    def _seal_ai_key(self, key: str) -> str:
        from token_seal import seal
        return seal(key or "")

    def _unseal_ai_key(self, stored: str) -> str:
        from token_seal import unseal
        return unseal(stored or "")

    def migrate_ai_credentials(self) -> int:
        """Seal any legacy plaintext api_key rows. Returns count migrated."""
        try:
            self._ensure_ai_credentials_table()
            rows = self._conn.execute(
                "SELECT tenant_id, api_key FROM ai_credentials"
            ).fetchall()
            migrated = 0
            for tid, stored in rows:
                if not stored or stored.startswith("seal1:"):
                    continue
                self._conn.execute(
                    "UPDATE ai_credentials SET api_key = ? WHERE tenant_id = ?",
                    (self._seal_ai_key(stored), tid),
                )
                migrated += 1
            if migrated:
                self._conn.commit()
            return migrated
        except Exception:
            return 0

    def save_model_config(self, tenant: str, provider: str, model_id: str, api_key: str = "") -> Dict[str, str]:
        existing = self.model_config.get(tenant, {})
        key = api_key.strip() if api_key else existing.get("api_key", "")
        self.model_config[tenant] = {
            "provider": provider,
            "model_id": model_id,
            "api_key": key,
        }
        try:
            self._ensure_ai_credentials_table()
            self._conn.execute(
                "INSERT OR REPLACE INTO ai_credentials (tenant_id, provider, model_id, api_key) VALUES (?, ?, ?, ?)",
                (tenant, provider, model_id, self._seal_ai_key(key)),
            )
            self._conn.commit()
        except Exception:
            pass
        return self.tenant_model_config(tenant)

    def load_model_config(self, tenant: str) -> None:
        if tenant in self.model_config:
            return
        try:
            self._ensure_ai_credentials_table()
            row = self._conn.execute(
                "SELECT provider, model_id, api_key FROM ai_credentials WHERE tenant_id = ?", (tenant,)
            ).fetchone()
            if row:
                self.model_config[tenant] = {
                    "provider": row[0],
                    "model_id": row[1],
                    "api_key": self._unseal_ai_key(row[2] or ""),
                }
        except Exception:
            pass

    def model_for(self, tenant: str):
        self.load_model_config(tenant)
        cfg = self.model_config.get(tenant) or {}
        if cfg.get("api_key") and cfg.get("provider"):
            return adapter_for(cfg.get("provider", ""), cfg.get("api_key", ""), cfg.get("model_id", ""))
        from ai_client import CreditBoundedAdapter
        from entitlement import platform_ai_key

        key = platform_ai_key()
        if key:
            # Platform-key LLM calls: one credit each, hard-blocked at zero.
            inner = adapter_for("openai", key, cfg.get("model_id") or "")
            return CreditBoundedAdapter(
                inner, charge=lambda: self.kill_switch.try_spend_ai_credit(tenant)
            )
        return self.model

    def generate_draft(self, tenant: str, task_type: str, context: Dict[str, Any], language: str = "en") -> str:
        return self.model_for(tenant).generate_draft(task_type, context, language)

    def sandbox_on(self, tenant: str) -> bool:
        return self.kill_switch.is_sandbox(tenant)

    def queue_mode(self, tenant: str) -> str:
        return "sandbox" if self.sandbox_on(tenant) else "live"

    def store_pipeline(
        self,
        tenant: str,
        csv_str: str,
        do_first: List[Dict[str, Any]],
        brief_summary: Dict[str, int],
    ) -> None:
        """Persist a triage result into the live or sandbox bucket — never both."""
        sandbox = self.sandbox_on(tenant)
        if sandbox:
            self.pipelines_sbx[tenant] = csv_str
            self.synced_opps_sbx[tenant] = do_first
            self.last_brief_sbx[tenant] = brief_summary
        else:
            self.pipelines[tenant] = csv_str
            self.synced_opps[tenant] = do_first
            self.last_brief[tenant] = brief_summary
            hist = self.brief_history.setdefault(tenant, [])
            hist.append(dict(brief_summary))
            del hist[:-14]
        try:
            dbmod.save_pipeline_snapshot(
                self.db_path,
                tenant,
                csv_str,
                do_first,
                brief_summary,
                self.brief_history.get(tenant, []),
                sandbox=sandbox,
            )
        except Exception:
            pass

    def pipeline_state(self, tenant: str) -> Dict[str, Any]:
        """Current-mode pipeline view: sandbox bucket when sandbox is on, else live."""
        sandbox = self.sandbox_on(tenant)
        if sandbox:
            csv = self.pipelines_sbx.get(tenant, "")
            opps = self.synced_opps_sbx.get(tenant, [])
            brief = self.last_brief_sbx.get(tenant, {})
        else:
            csv = self.pipelines.get(tenant, "")
            opps = self.synced_opps.get(tenant, [])
            brief = self.last_brief.get(tenant, {})
        if not csv and not opps:
            snap = dbmod.load_pipeline_snapshot(self.db_path, tenant, sandbox=sandbox)
            csv = snap.get("csv") or ""
            opps = snap.get("synced_opps") or []
            brief = snap.get("last_brief") or {}
            hist = snap.get("brief_history") or []
            if sandbox:
                self.pipelines_sbx[tenant] = csv
                self.synced_opps_sbx[tenant] = opps
                self.last_brief_sbx[tenant] = brief
            else:
                self.pipelines[tenant] = csv
                self.synced_opps[tenant] = opps
                self.last_brief[tenant] = brief
                self.brief_history[tenant] = hist
        return {
            "csv": csv,
            "synced_opps": opps,
            "last_brief": brief,
        }

    def add_lead(self, tenant: str, name: str, email: str, phone: str = "", notes: str = "", source: str = "intake") -> Dict[str, Any]:
        """Form -> lead: durable captured row + a visible lead card in the current-mode pipeline."""
        import uuid as _uuid
        opp_id = "LEAD-" + str(_uuid.uuid4())[:8].upper()
        sandbox = self.sandbox_on(tenant)
        row = {
            "opportunity_id": opp_id,
            "name": name or email or "New lead",
            "email": email or "",
            "phone": phone or "",
            "stage": "Lead",
            "notes": notes or "",
            "source": source or "intake",
        }
        self.queue.save_captured_rows(tenant, "intake", title=row["name"], url="", rows=[row], sandbox=sandbox)
        lead = {
            "opportunity_id": opp_id,
            "name": row["name"],
            "stage": "Lead",
            "days_in_stage": 0,
            "email": row["email"],
            "reasons": ["New lead from intake"],
            "health_score": 100,
            "health_band": "healthy",
            "health_factors": [{"label": "New lead", "delta": 0, "detail": f"Source: {row['source']}"}],
            "health_trend": "new",
            "cues": [],
            "next_action": {"action": "Reach out to new lead", "agent": "closer", "why": "Form intake"},
            "is_cold_or_stalled": False,
            "source": row["source"],
            "sandbox": sandbox,
        }
        bucket = self.synced_opps_sbx if sandbox else self.synced_opps
        bucket.setdefault(tenant, []).append(lead)
        self.queue._log(tenant, opp_id, "LEAD_CREATED" + (":SANDBOX" if sandbox else ""))
        return lead

    def movement_payload(self, tenant: str) -> Dict[str, Any]:
        """Itemized process streams for the Movement screen (transparency, not prompts)."""
        mode = self.queue_mode(tenant)
        queue_items = self.queue.list_items(tenant, mode=mode)
        state = self.pipeline_state(tenant)
        deals = list(state.get("synced_opps") or [])
        # Intake leads surface in their own stream.
        leads = [d for d in deals if str(d.get("source") or "").lower() in ("intake", "form", "intake form")]
        enrollments = []
        try:
            enrollments = self.sequences.list_enrollments(tenant) or []
        except Exception:
            enrollments = []
        steps = []
        try:
            steps = self.sequences.list_steps(tenant) or []
        except Exception:
            steps = []
        agent_actions = self.agents.list_actions(tenant, limit=40) or []
        agent_list = self.agents.list_agents(tenant) or []
        authority_rows = self.authority.list_audit(tenant, limit=80) or []
        stale_report = self.stale_reports.get(tenant) or {}
        proposal_followups = self.proposal_followups.list(tenant, mode=mode)
        # Exception-only Movement surface (tenant setting via policy config).
        policy_cfg = self.authority.get_policy_config(tenant)
        exception_only = bool(int(policy_cfg.get("exception_only_mode") or 0))
        vetoes = self.digest_vetoes.active_vetoes(tenant) or {}
        payload = build_movement(
            queue_items=queue_items,
            deals=deals,
            enrollments=enrollments,
            sequence_steps=steps,
            agent_actions=agent_actions,
            agent_list=agent_list,
            authority_rows=authority_rows,
            leads=leads,
            stale_report=stale_report,
            proposal_followups=proposal_followups,
            send_authority_enabled=SEND_AUTHORITY_ENABLED,
            exception_only=exception_only,
            vetoes=vetoes,
        )
        payload["sandbox"] = self.sandbox_on(tenant)
        payload["mode"] = mode
        return payload

    def digest_payload(self, tenant: str) -> Dict[str, Any]:
        """On-demand daily digest. Counts match live needs-you + active vetoes."""
        mv = self.movement_payload(tenant)
        digest = mv.get("digest") or build_digest(mv, exception_only=bool(mv.get("exception_only")))
        return {
            "digest": digest,
            "exception_only": bool(mv.get("exception_only")),
            "movement_summary": mv.get("summary") or {},
            "vetoes": list(self.digest_vetoes.list_vetoes(tenant, limit=50)),
        }



def purge_tenant_everywhere(runtime: "HandlRuntime", tenant_id: str) -> int:
    """Delete every row/sidecar for a tenant across the shared SQLite DB and JSON files.

    Covers every table with a tenant_id/org_id column, organizations, and auth rows
    for member emails belonging exclusively to the purged org.
    """
    tid = (tenant_id or "").strip().lower()
    if not tid:
        return 0
    removed = 0
    db_path = getattr(runtime, "db_path", "") or str(data_dir() / "handl.db")
    member_emails: List[str] = []
    if "@" in tid:
        member_emails.append(tid)
    with dbmod.write(str(db_path)) as conn:
        tables = [
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        ]
        if "org_members" in tables:
            for (em,) in conn.execute(
                "SELECT user_email FROM org_members WHERE lower(trim(org_id)) = ?", (tid,)
            ).fetchall():
                em_clean = (em or "").strip().lower()
                if em_clean and em_clean not in member_emails:
                    member_emails.append(em_clean)
        for table in tables:
            cols = [c[1] for c in conn.execute(f"PRAGMA table_info({table})").fetchall()]
            if "tenant_id" in cols:
                cur = conn.execute(
                    f"DELETE FROM {table} WHERE lower(trim(tenant_id)) = ?", (tid,)
                )
                removed += cur.rowcount or 0
        if "org_invites" in tables:
            removed += conn.execute("DELETE FROM org_invites WHERE lower(trim(org_id)) = ?", (tid,)).rowcount or 0
        if "org_members" in tables:
            removed += conn.execute("DELETE FROM org_members WHERE lower(trim(org_id)) = ?", (tid,)).rowcount or 0
        if "organizations" in tables:
            removed += conn.execute("DELETE FROM organizations WHERE lower(trim(id)) = ?", (tid,)).rowcount or 0
        # Purge auth/identity rows for members who have no remaining org memberships.
        orphan_emails: List[str] = []
        for em in member_emails:
            still_member = False
            if "org_members" in tables:
                still_member = bool(
                    conn.execute(
                        "SELECT 1 FROM org_members WHERE lower(trim(user_email)) = ? LIMIT 1",
                        (em,),
                    ).fetchone()
                )
            if not still_member:
                orphan_emails.append(em)
        for em in orphan_emails:
            if "users" in tables:
                removed += conn.execute("DELETE FROM users WHERE lower(trim(email)) = ?", (em,)).rowcount or 0
            if "sessions" in tables:
                removed += conn.execute("DELETE FROM sessions WHERE lower(trim(email)) = ?", (em,)).rowcount or 0
            if "verify_codes" in tables:
                removed += conn.execute("DELETE FROM verify_codes WHERE lower(trim(email)) = ?", (em,)).rowcount or 0
            if "login_attempts" in tables:
                removed += conn.execute("DELETE FROM login_attempts WHERE lower(trim(email)) = ?", (em,)).rowcount or 0
            if "login_methods" in tables:
                removed += conn.execute("DELETE FROM login_methods WHERE lower(trim(email)) = ?", (em,)).rowcount or 0
    # Auth store in-memory + dedicated tables.
    for target in [tid] + orphan_emails:
        try:
            runtime.auth.delete_user(target)
        except Exception:
            pass
    try:
        runtime.queue.purge_tenant(tid)
    except Exception:
        pass
    try:
        runtime.kill_switch.delete_tenant(tid)
    except Exception:
        pass
    # Drop in-memory runtime caches.
    for attr in (
        "model_config", "pipelines", "last_brief", "brief_history", "synced_opps",
        "pipelines_sbx", "last_brief_sbx", "synced_opps_sbx", "stale_reports",
        "stale_csvs", "stale_contacts",
    ):
        bag = getattr(runtime, attr, None)
        if isinstance(bag, dict):
            bag.pop(tid, None)
    # Integration keys / state in SQLite.
    try:
        import db as _dbmod
        with _dbmod.write(runtime.db_path) as _conn:
            _conn.execute("DELETE FROM integration_keys WHERE tenant_id=?", (tid,))
            _conn.execute("DELETE FROM integration_state WHERE tenant_id=?", (tid,))
    except Exception:
        pass
    # JSON sidecars under the data dir that mention this tenant.
    try:
        ddir = data_dir()
        for sidecar in ddir.glob("*.json"):
            try:
                import json as _json
                raw = _json.loads(sidecar.read_text(encoding="utf-8"))
            except Exception:
                continue
            changed = False
            if isinstance(raw, dict) and tid in raw:
                del raw[tid]
                changed = True
            if isinstance(raw, dict):
                for k, v in list(raw.items()):
                    if isinstance(v, dict) and tid in v:
                        del v[tid]
                        changed = True
            if changed:
                sidecar.write_text(_json.dumps(raw), encoding="utf-8")
                removed += 1
    except Exception:
        pass
    return removed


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
  /* Movement screen — compact process-stream cards, 390px-friendly */
  .mv-wrap { display:flex; flex-direction:column; gap:12px; max-width:100%; overflow-x:hidden; }
  .mv-hero { display:flex; flex-wrap:wrap; gap:8px; align-items:center; }
  .mv-chip { display:inline-flex; align-items:center; gap:6px; padding:6px 10px; border-radius:999px; font-size:11px; font-weight:600; border:1px solid var(--border); background:rgba(255,255,255,0.03); color:var(--muted); transition: background .18s ease, border-color .18s ease, color .18s ease; }
  .mv-chip strong { color:var(--text); font-size:12px; font-variant-numeric:tabular-nums; }
  .mv-chip.needs { background:rgba(245,158,11,0.12); border-color:rgba(245,158,11,0.28); color:var(--amber); }
  .mv-chip.moving { background:rgba(16,185,129,0.10); border-color:rgba(16,185,129,0.24); color:var(--green); }
  .mv-chip.gated { background:rgba(99,102,241,0.10); border-color:rgba(99,102,241,0.22); color:var(--accent); }
  .mv-chip.auto { background:rgba(16,185,129,0.08); border-color:rgba(16,185,129,0.20); color:var(--green); }
  .mv-chip.human { background:rgba(16,185,129,0.06); border-color:rgba(16,185,129,0.16); color:var(--green); }
  .mv-lane { border:1px solid var(--border); border-radius:var(--r-md); padding:12px; background:var(--card); max-width:100%; }
  .mv-lane.needs { border-color:rgba(245,158,11,0.38); background:rgba(245,158,11,0.05); }
  .mv-lane-head { display:flex; justify-content:space-between; align-items:baseline; gap:8px; margin-bottom:8px; }
  .mv-lane-head h3 { margin:0; font-size:13px; font-weight:650; letter-spacing:-0.01em; color:var(--text); }
  .mv-lane-head span { font-size:11px; color:var(--muted); text-align:right; }
  .mv-card { display:flex; flex-direction:column; gap:4px; padding:10px 12px; border:1px solid var(--border); border-radius:var(--r-sm); margin-bottom:8px; background:transparent; transition: border-color .16s ease, background .16s ease, opacity .2s ease; min-width:0; }
  .mv-card:last-child { margin-bottom:0; }
  .mv-card:hover { border-color:rgba(99,102,241,0.32); }
  .mv-card--needs { border-color:rgba(245,158,11,0.32); background:rgba(245,158,11,0.04); }
  .mv-card--needs:hover { border-color:rgba(245,158,11,0.5); }
  .mv-card-top { display:flex; justify-content:space-between; gap:8px; align-items:flex-start; }
  .mv-title { font-size:12.5px; font-weight:600; line-height:1.35; color:var(--text); min-width:0; overflow-wrap:anywhere; }
  .mv-sub { font-size:11px; color:var(--muted); line-height:1.35; overflow-wrap:anywhere; }
  .mv-meta { display:flex; flex-wrap:wrap; gap:4px 8px; align-items:center; font-size:10.5px; color:var(--muted); min-width:0; }
  .mv-meta .mv-dot { opacity:0.45; }
  .mv-tag { display:inline-flex; align-items:center; padding:2px 7px; border-radius:999px; font-size:10px; font-weight:650; letter-spacing:0.01em; border:1px solid var(--border); color:var(--muted); white-space:nowrap; }
  .mv-tag.auto { color:var(--green); border-color:rgba(16,185,129,0.3); background:rgba(16,185,129,0.1); }
  .mv-tag.human { color:var(--green); border-color:rgba(16,185,129,0.3); background:rgba(16,185,129,0.1); }
  .mv-tag.needs-you { color:var(--amber); border-color:rgba(245,158,11,0.3); background:rgba(245,158,11,0.1); }
  .mv-tag.gated { color:var(--accent); border-color:rgba(99,102,241,0.28); background:rgba(99,102,241,0.1); }
  .mv-rev-line { font-size:10.5px; color:var(--muted); letter-spacing:0.01em; }
  .mv-rev-line.is-rev { color:var(--amber); }
  .mv-rev-line.is-handed { color:var(--muted); opacity:0.85; }
  .mv-rec { display:flex; flex-wrap:wrap; gap:8px; align-items:center; padding-top:8px; border-top:1px dashed var(--border); margin-top:2px; }
  .mv-rec-text { flex:1; min-width:120px; font-size:11.5px; color:var(--text); line-height:1.35; }
  .mv-stream { margin-top:2px; min-width:0; }
  .mv-empty { font-size:12px; color:var(--muted); padding:8px 4px; }
  .mv-stream-grid { display:grid; grid-template-columns:repeat(auto-fill,minmax(min(280px,100%),1fr)); gap:10px; max-width:100%; }
  .mv-act, .mv-open-full { min-height:44px; min-width:44px; }
  .mv-act { padding:10px 14px; font-size:12px; }
  .mv-act:focus-visible, .mv-open-full:focus-visible, .mv-chip:focus-visible, .btn:focus-visible, .nav-btn:focus-visible {
    outline:2px solid var(--accent); outline-offset:2px;
  }
  html[data-theme="light"] .mv-chip { background:rgba(15,17,23,0.03); }
  html[data-theme="light"] .mv-chip.needs { background:rgba(217,119,6,0.10); }
  html[data-theme="light"] .mv-chip.moving,
  html[data-theme="light"] .mv-chip.auto { background:rgba(5,150,105,0.10); }
  html[data-theme="light"] .mv-chip.gated { background:rgba(79,70,229,0.10); }
  html[data-theme="light"] .mv-chip.human { background:rgba(5,150,105,0.07); }
  html[data-theme="light"] .mv-card { background:rgba(15,17,23,0.015); }
  html[data-theme="light"] .mv-card--needs { background:rgba(217,119,6,0.05); border-color:rgba(217,119,6,0.28); }
  html[data-theme="light"] .mv-lane.needs { background:rgba(217,119,6,0.04); border-color:rgba(217,119,6,0.28); }
  html[data-theme="light"] .mv-tag.auto,
  html[data-theme="light"] .mv-tag.human { color:#047857; border-color:rgba(5,150,105,0.28); background:rgba(5,150,105,0.10); }
  html[data-theme="light"] .mv-tag.needs-you { color:#b45309; border-color:rgba(217,119,6,0.28); background:rgba(217,119,6,0.10); }
  html[data-theme="light"] .mv-tag.gated { color:#4338ca; border-color:rgba(79,70,229,0.28); background:rgba(79,70,229,0.08); }
  html[data-theme="light"] .mv-rev-line.is-rev { color:#b45309; }
  @media (prefers-reduced-motion: reduce) {
    .mv-card, .mv-chip, .mv-act, .mv-open-full, .btn { transition:none !important; }
  }
  .health-chip { display:inline-flex; align-items:center; gap:6px; padding:4px 8px; border-radius:999px; font-size:11px; font-weight:600; border:1px solid var(--border); cursor:help; }
  .health-chip.healthy { background:rgba(16,185,129,0.14); color:var(--green); border-color:rgba(16,185,129,0.28); }
  .health-chip.at_risk { background:rgba(245,158,11,0.14); color:var(--amber); border-color:rgba(245,158,11,0.28); }
  .health-chip.critical { background:rgba(239,68,68,0.14); color:var(--red); border-color:rgba(239,68,68,0.28); }
  .health-factors { margin:6px 0 0; padding:8px 10px; border:1px solid var(--border); border-radius:8px; background:rgba(255,255,255,0.03); font-size:11px; color:var(--muted); }
  .health-factors li { margin:2px 0; }
  .cue-tag { display:inline-flex; align-items:center; padding:2px 7px; border-radius:999px; font-size:10.5px; font-weight:600; margin-right:4px; }
  .cue-tag.stalled, .cue-tag.cold { background:rgba(239,68,68,0.15); color:var(--red); }
  .cue-tag.cooling { background:rgba(245,158,11,0.15); color:var(--amber); }
  .cue-tag.missing_docs { background:rgba(99,102,241,0.15); color:var(--accent); }
  .cue-tag.open_cases { background:rgba(245,158,11,0.15); color:var(--amber); }
  .agent-card { border:1px solid var(--border); border-radius:var(--r-md); padding:12px 14px; margin-bottom:8px; background:transparent; }
  .agent-card.paused { opacity:0.55; }
  .agent-log { max-height:110px; overflow:auto; font-size:11px; color:var(--muted); margin-top:8px; border-top:1px solid var(--border); padding-top:6px; }
  .checklist-step { display:flex; gap:10px; align-items:flex-start; padding:8px 0; border-bottom:1px solid var(--border); }
  .checklist-step:last-child { border-bottom:none; }
  .checklist-num { width:22px; height:22px; border-radius:50%; display:flex; align-items:center; justify-content:center; font-size:11px; font-weight:700; flex-shrink:0; background:rgba(255,255,255,0.06); color:var(--muted); }
  .checklist-step.done .checklist-num { background:rgba(16,185,129,0.2); color:var(--green); }
  .intent-empty { text-align:left; padding:18px 12px; }
  .intent-empty h3 { margin:0 0 6px; font-size:14px; color:var(--text); }
  .intent-actions { display:flex; flex-wrap:wrap; gap:8px; margin-top:12px; }
  .credit-meter { height:8px; border-radius:999px; background:rgba(255,255,255,0.08); overflow:hidden; margin:8px 0 4px; }
  .credit-meter > span { display:block; height:100%; background:linear-gradient(90deg,var(--accent),var(--green)); }
  /* Mission calm surface — collapsed drawers keep admin features reachable */
  .mission-drawers { display:flex; flex-direction:column; gap:8px; margin-top:14px; max-width:100%; overflow-x:hidden; }
  .mission-drawer { border:1px solid var(--border); border-radius:var(--r-md); background:var(--card); padding:0 12px; max-width:100%; }
  .mission-drawer > summary { cursor:pointer; list-style:none; display:flex; align-items:center; justify-content:space-between; gap:8px; min-height:44px; padding:10px 2px; font-size:12px; font-weight:600; color:var(--text); }
  .mission-drawer > summary::-webkit-details-marker { display:none; }
  .mission-drawer > summary::after { content:'▸'; color:var(--muted); font-size:12px; flex-shrink:0; }
  .mission-drawer[open] > summary::after { content:'▾'; }
  .mission-drawer > summary:focus-visible { outline:2px solid var(--accent); outline-offset:2px; }
  .mission-drawer-body { padding:0 2px 12px; border-top:1px solid var(--border); }
  .mission-primary { border-color:rgba(99,102,241,0.35); }
  .mission-primary .btn { min-height:44px; min-width:44px; font-size:13px; padding:12px 18px; }
  .mission-quiet-tools { display:flex; flex-wrap:wrap; gap:8px; align-items:center; margin-top:10px; padding-top:10px; border-top:1px solid var(--border); }
  .mission-whats-new { margin-top:14px; }
  html[data-theme="light"] .mission-drawer { background: var(--card); }
  @media (max-width: 768px) {
    .mission-drawer > summary { min-height:44px; }
    .mission-primary .btn { min-height:44px; width:100%; }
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
    <button class="nav-btn active" id="navMovementBtn" data-tab="movement" data-action="show-tab">◎ Movement</button>
    <button class="nav-btn" data-tab="mission" data-action="show-tab">⚡ Mission Control</button>
    <button class="nav-btn" data-tab="queue" data-action="show-tab">✅ Sign-Off Queue</button>
    <button class="nav-btn" data-tab="inbox" data-action="show-tab">📬 Inbox</button>
    <button class="nav-btn" data-tab="relay" data-action="show-tab">🤖 Relay Helper</button>
    <button class="nav-btn" data-tab="pipeline" data-action="show-tab">📊 Pipeline & Stages</button>
    <button class="nav-btn" data-tab="miner" data-action="show-tab">⛏️ Opportunity Miner</button>
    <!--IF:voice_coach--><button class="nav-btn" data-tab="voice" data-action="show-tab">🎙️ Voice Coaching</button><!--/IF:voice_coach-->
    <button class="nav-btn" id="navIntakeBtn" data-tab="intake" data-action="show-tab">📥 Intake · Style</button>
    <button class="nav-btn" data-tab="plugins" id="navPluginsBtn" data-action="show-tab">🔌 Tech Stack & Vault</button>
    <button class="nav-btn" data-tab="audit" data-action="show-tab">📜 Audit & Autonomy Log</button>
    <button class="nav-btn" data-tab="account" data-action="show-tab">👤 Account & Billing</button>
    <button class="nav-btn hidden" data-tab="owner" id="navOwnerBtn" data-action="show-tab">🛡️ Command Center</button>

  </div>
  <button id="installBtn" class="nav-btn hidden" data-action="install-pwa" style="margin-bottom:8px;">⬇️ Install App</button>
  <div id="subPill" class="kill-box muted" title="Subscription status" style="display:flex;flex-direction:column;align-items:stretch;padding:8px 10px;font-size:12px;color:var(--muted);gap:4px;">
    <div style="display:flex;align-items:center;justify-content:space-between;gap:4px;">
      <span data-action="open-auth-modal" title="Click to Sign In / Sign Up" style="display:flex;align-items:center;gap:6px;cursor:pointer;min-width:0;"><span id="killDot" style="width:10px;height:10px;border-radius:50%;background:var(--green);box-shadow:0 0 8px var(--green);display:inline-block;flex-shrink:0;"></span><span id="subPillText">Not signed in</span></span>
      <div class="subPillActions">
        <button class="btn btn-ghost btn-sm" title="Setup Tour" data-action="start-tour">❓</button>
        <button class="btn btn-ghost btn-sm" title="Send QA feedback to Handl" data-action="send-feedback">💬</button>
        <button class="btn btn-ghost btn-sm" id="mobileThemeBtn" title="Switch light / dark" data-action="toggle-theme">Theme</button>
      </div>
    </div>
    <button id="signOutBtn" class="btn btn-ghost btn-sm hidden signOutRow" data-action="sign-out">Sign Out</button>
  </div>
  <div id="versionBar" title="Handl OS build" style="margin-top:8px;padding:0 12px;font-size:11px;color:var(--muted);opacity:0.55;letter-spacing:0.3px;">v__HANDL_VERSION__</div>
</aside>

<main>
  <div id="sandboxBanner" class="hidden" role="status" style="display:none;align-items:center;gap:10px;margin:0 0 14px;padding:10px 14px;border-radius:12px;background:rgba(16,185,129,0.14);border:1px solid rgba(16,185,129,0.45);color:var(--green);font-size:12px;font-weight:600;letter-spacing:0.3px;">
    <span style="width:10px;height:10px;border-radius:50%;background:var(--green);box-shadow:0 0 10px var(--green);display:inline-block;flex-shrink:0;"></span>
    <span>Sandbox — writes are isolated from live pipeline, mail, and billing</span>
  </div>
  <div id="trialBanner" class="hidden" role="status" style="display:none;align-items:center;gap:10px;margin:0 0 14px;padding:10px 14px;border-radius:12px;background:rgba(245,158,11,0.12);border:1px solid rgba(245,158,11,0.4);color:var(--amber);font-size:12px;font-weight:600;letter-spacing:0.3px;">
    <span style="width:10px;height:10px;border-radius:50%;background:var(--amber);box-shadow:0 0 10px var(--amber);display:inline-block;flex-shrink:0;"></span>
    <span id="trialBannerText">Trial ends soon</span>
    <button class="btn btn-sm" style="margin-left:auto;" data-action="open-checkout">Subscribe</button>
  </div>
  <div id="tab-movement">
    <div class="top">
      <div>
        <h1>Movement</h1>
        <p>Every process stream, itemized — transparency replaces prompts</p>
      </div>
      <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;">
        <span class="mv-chip" id="mvSendAuth" title="Send policy for this build">__SEND_AUTH_CHIP__</span>
        <button type="button" class="btn btn-sm btn-ghost" id="mvExceptionToggle" aria-pressed="false" aria-label="Toggle exception-only digest" data-action="toggle-exception-only">Exception-only: off</button>
        <button class="btn btn-sm btn-ghost" id="mvRefreshBtn" aria-label="Refresh movement streams" data-action="load-movement">Refresh</button>
      </div>
    </div>
    <div class="mv-wrap">
      <div class="mv-hero" id="mvHero" role="status" aria-live="polite" aria-label="Movement summary">
        <span class="mv-chip moving" title="Items visibly moving without asking you"><strong id="mvMoving">0</strong> moving</span>
        <span class="mv-chip needs" title="The only prompt surface — one-push actions"><strong id="mvNeeds">0</strong> needs you</span>
        <span class="mv-chip auto" title="Policy auto · templates-only where allowed"><strong id="mvAuto">0</strong> auto</span>
        <span class="mv-chip gated" title="Held behind a gate or draft-only"><strong id="mvGated">0</strong> gated</span>
        <span class="mv-chip human" title="You approved — human_approved, not auto"><strong id="mvHuman">0</strong> human</span>
      </div>
      <div class="mv-lane needs" id="mvNeedsLane">
        <div class="mv-lane-head">
          <h3 id="mvNeedsLaneTitle">Needs you</h3>
          <span id="mvNeedsLaneNote">the only prompt surface · one-push actions</span>
        </div>
        <div id="mvDigestPanel" class="hidden" style="display:none;"></div>
        <div id="mvNeedsList"><p class="mv-empty">Nothing waiting on you. Streams below keep moving.</p></div>
      </div>
      <div class="mv-lane">
        <div class="mv-lane-head">
          <h3>Streams</h3>
          <span>moving without asking · open a card only when you want detail</span>
        </div>
        <div class="mv-stream-grid" id="mvStreams"><p class="mv-empty">Loading movement…</p></div>
      </div>
    </div>
  </div>

  <div id="tab-mission" class="hidden">
    <div class="top">
      <div>
        <h1>Mission Control</h1>
        <p>Daily calm surface · needs-you is the only prompt · full stream lives in Movement</p>
      </div>
      <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;">
        <span class="mv-chip" id="missionSendAuth" title="Send policy for this build">__SEND_AUTH_CHIP__</span>
      </div>
    </div>

    <!-- 1. KPI strip: compact counts -->
    <div class="mv-hero" id="missionKpi" role="status" aria-live="polite" aria-label="Mission summary" style="margin-bottom:14px;">
      <span class="mv-chip moving" title="Items visibly moving without asking you"><strong id="missionKpiMoving">0</strong> moving</span>
      <span class="mv-chip needs" title="The only prompt surface — one-push actions"><strong id="missionKpiNeeds">0</strong> needs you</span>
      <span class="mv-chip auto" title="Policy auto · templates-only where allowed"><strong id="missionKpiAuto">0</strong> auto</span>
      <span class="mv-chip gated" title="Held behind a gate or draft-only"><strong id="missionKpiGated">0</strong> gated</span>
    </div>

    <!-- 4. ONE primary CTA -->
    <div class="card mission-primary" id="missionPrimary" style="margin-bottom:14px;">
      <div class="card-head">
        <div>
          <h2>Next best action</h2>
          <span style="font-size:11px;color:var(--muted);">The single move that unlocks the most today</span>
        </div>
      </div>
      <div id="missionPrimaryBody">
        <button type="button" class="btn" data-action="run-triage">⚡ Sync & Run Pipeline</button>
      </div>
      <div class="mission-quiet-tools">
        <select id="modelSelect" aria-label="AI model provider" data-action="set-model" class="field" style="padding:7px 10px;font-size:12px;">
          <option value="auto-router">Model: Any (Auto-Router)</option>
          <option value="openai">Model: OpenAI</option>
          <option value="anthropic">Model: Anthropic</option>
          <option value="gemini">Model: Gemini</option>
          <option value="grok">Model: Grok</option>
          <option value="local">Model: Local / Custom</option>
        </select>
        <button type="button" class="btn btn-ghost" id="langBtn" data-action="toggle-lang">Language: EN</button>
      </div>
    </div>
    <div id="csvInput" class="hidden">
      <textarea id="csvInputBox" placeholder="Paste your Salesforce CSV export here (Opportunity ID, Opportunity Name, Stage, Days in Stage, Track C, Open Cases), then click Sync & Run Pipeline again." data-action="mark-csv-filled"></textarea>
      <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-top:8px;">
        <label class="file-label">📄 Choose CSV<input type="file" accept=".csv,text/csv" data-action="read-csv-file" /></label>
        <button type="button" class="btn btn-sm btn-ghost" data-action="export-pipeline-csv">Export pipeline CSV</button>
        <button type="button" class="btn btn-sm btn-ghost" data-action="export-queue-csv">Export queue CSV</button>
      </div>
    </div>

    <!-- 2. Needs-you / do-first lane — the only prompt surface -->
    <div class="mv-lane needs" id="missionNeedsLane" style="margin-bottom:14px;">
      <div class="mv-lane-head">
        <h3>Needs you · do-first</h3>
        <span>the only prompt surface · one-push actions</span>
      </div>
      <div id="oppList"><p class="empty-state">Run Sync & Run Pipeline to surface Stage-4 stalls, Track C gaps, and open cases.</p></div>
      <div class="mv-hero" id="missionCounts" style="margin-top:10px;">
        <span class="mv-chip"><strong id="kTotal">0</strong> deals</span>
        <span class="mv-chip needs"><strong id="kDoFirst" style="color:var(--amber)">0</strong> do-first</span>
        <span class="mv-chip gated"><strong id="kPending" style="color:var(--accent)">0</strong> drafts</span>
        <span class="mv-chip auto"><strong id="kApproved" style="color:var(--green)">0</strong> approved</span>
      </div>
      <div id="kTrend" style="font-size:10px;color:var(--muted);margin-top:6px;"></div>
      <div id="trendChart" style="margin-top:6px;"></div>
    </div>

    <!-- 3. Movement mini-strip -->
    <div class="card" id="missionMovement" style="margin-bottom:14px;">
      <div class="card-head">
        <div>
          <h2>Movement now</h2>
          <span style="font-size:11px;color:var(--muted);">Tiny stream chips · open Movement for the full picture</span>
        </div>
        <button type="button" class="btn btn-sm btn-ghost" data-action="show-tab" data-tab="movement">Open Movement</button>
      </div>
      <div id="movementStrip" class="mv-hero" style="margin-top:4px;"><span class="mv-chip">Loading movement…</span></div>
    </div>

    <div class="card" id="missionSyncBanner" style="margin-bottom:14px;border-color:rgba(99,102,241,0.35);cursor:pointer;padding-top:12px;padding-bottom:12px;" data-action="show-tab" data-tab="plugins">
      <div style="display:flex;align-items:center;gap:10px;">
        <span style="font-size:18px;">🔄</span>
        <div style="flex:1;">
          <strong style="font-size:13px;">Connect live sync — Handl reads your open CRM / mail windows</strong>
          <div style="font-size:11px;color:var(--muted);">Click here → Tech Stack & Vault · No CSV required</div>
        </div>
        <span class="tag ok">Recommended</span>
      </div>
    </div>

    <!-- Collapsed admin / secondary surfaces (features preserved, not deleted) -->
    <div class="mission-drawers">
      <details class="mission-drawer" id="missionChecklist">
        <summary>Guided setup checklist</summary>
        <div class="mission-drawer-body">
          <div style="display:flex;justify-content:space-between;align-items:center;margin:8px 0;">
            <span style="font-size:11px;color:var(--muted);">Five steps to a working sales OS</span>
            <span class="tag" id="checklistProgress">0 / 5</span>
          </div>
          <div id="checklistBody"><p class="empty-state">Loading checklist…</p></div>
        </div>
      </details>

      <details class="mission-drawer" id="missionAdoption">
        <summary>Adoption coach</summary>
        <div class="mission-drawer-body">
          <div style="display:flex;justify-content:space-between;align-items:center;margin:8px 0;">
            <span style="font-size:11px;color:var(--muted);">Setup completeness · next best action</span>
            <span class="tag" id="adoptionScoreTag">—</span>
          </div>
          <div class="credit-meter" style="height:10px;"><span id="adoptionScoreBar" style="width:0%"></span></div>
          <div id="adoptionNext" style="margin-top:10px;font-size:12px;color:var(--muted);">Loading…</div>
          <div id="adoptionSteps" style="margin-top:10px;"></div>
        </div>
      </details>

      <details class="mission-drawer" id="missionSequences">
        <summary>Sequences & cadences</summary>
        <div class="mission-drawer-body">
          <div style="display:flex;justify-content:space-between;align-items:center;margin:8px 0;flex-wrap:wrap;gap:6px;">
            <span style="font-size:11px;color:var(--muted);">Multi-step follow-up: draft + task + delay · stop on reply</span>
            <div style="display:flex;gap:6px;">
              <button type="button" class="btn btn-sm btn-ghost" data-action="load-sequences">Refresh</button>
              <button type="button" class="btn btn-sm" data-action="advance-sequences">Run due steps</button>
            </div>
          </div>
          <div id="sequencesList"><p class="empty-state">No sequences yet. Create one below or use the Welcome cadence.</p></div>
          <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-top:12px;padding-top:12px;border-top:1px solid var(--border);">
            <select id="seqPick" class="field" style="min-width:170px;" aria-label="Sequence"><option value="">Welcome cadence</option></select>
            <input id="seqOpp" class="field" placeholder="Opportunity ID (e.g. OPP-001)" style="flex:1;min-width:150px;" />
            <input id="seqEmail" class="field" placeholder="Contact email (optional)" style="flex:1;min-width:150px;" />
            <button type="button" class="btn btn-sm" data-action="enroll-sequence">Enroll</button>
            <button type="button" class="btn btn-sm btn-ghost" data-action="open-intake-form">Open intake form</button>
          </div>
        </div>
      </details>

      <details class="mission-drawer" id="missionAgents">
        <summary>Named agents</summary>
        <div class="mission-drawer-body">
          <div style="display:flex;justify-content:space-between;align-items:center;margin:8px 0;flex-wrap:wrap;gap:6px;">
            <span style="font-size:11px;color:var(--muted);">Miner · Triage · Relay · Closer · Hygiene — every write goes through the Sign-Off Queue</span>
            <button type="button" class="btn btn-sm btn-ghost" data-action="load-agents">Refresh</button>
          </div>
          <div id="agentsList"><p class="empty-state">Loading agents…</p></div>
        </div>
      </details>

      <details class="mission-drawer" id="missionStalePipeline">
        <summary>Stale pipeline report</summary>
        <div class="mission-drawer-body">
          <div style="display:flex;justify-content:space-between;align-items:center;margin:8px 0;flex-wrap:wrap;gap:6px;">
            <span style="font-size:11px;color:var(--muted);">Read-only · stale by Last Activity (not Last Modified) · blank-activity list · per-rep .xlsx/PDF</span>
            <span class="tag" id="staleStateTag">Idle</span>
          </div>
          <div id="staleLocked" class="hidden"></div>
          <div id="staleControls">
            <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-bottom:8px;">
              <select id="stalePreset" class="field" style="flex:1;min-width:180px;" aria-label="Stale report filter preset"></select>
              <button type="button" class="btn btn-sm btn-ghost" data-action="load-stale-presets">Refresh presets</button>
            </div>
            <textarea id="staleCsv" placeholder="Paste a Salesforce Opportunity export with Last Activity, Owner, Stage, Created Date, Billing State and optional primary-contact columns. Read-only; nothing is written back." style="height:74px;"></textarea>
            <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-top:8px;">
              <label class="file-label">📄 Opportunity CSV<input type="file" accept=".csv,text/csv" data-action="read-stale-csv" /></label>
              <label class="file-label">👤 Contact Roles CSV (optional)<input type="file" accept=".csv,text/csv" data-action="read-stale-contacts-csv" /></label>
              <span style="font-size:11px;color:var(--muted);">Primary contact joins fill name, phone, mobile, email, mailing address.</span>
            </div>
            <textarea id="staleContactsCsv" placeholder="Optional second CSV: Contact Roles / primary contacts keyed by Opportunity ID. Primary = True wins." style="height:54px;margin-top:8px;"></textarea>
            <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:8px;margin-top:10px;">
              <label style="font-size:11px;color:var(--muted);">Stages (comma separated)<input id="staleStages" class="field" style="width:100%;margin-top:4px;" value="1 Appointment Set, 2 Quote Preparation, 3 Contract Preparation" /></label>
              <label style="font-size:11px;color:var(--muted);">Stale threshold (days)<input id="staleDays" class="field" type="number" min="1" max="3650" style="width:100%;margin-top:4px;" value="90" /></label>
              <label style="font-size:11px;color:var(--muted);">Created on or after<input id="staleAfter" class="field" type="date" style="width:100%;margin-top:4px;" value="2026-01-01" /></label>
              <label style="font-size:11px;color:var(--muted);">States<input id="staleStates" class="field" style="width:100%;margin-top:4px;" value="NY, NJ" /></label>
              <label style="font-size:11px;color:var(--muted);">As of date (optional)<input id="staleAsOf" class="field" type="date" style="width:100%;margin-top:4px;" /></label>
            </div>
            <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:8px;margin-top:10px;">
              <label style="font-size:11px;color:var(--muted);">Team roster — rep names (paste one per line or comma separated)<textarea id="staleOwners" placeholder="Alice Rep&#10;Bob Rep" style="height:58px;margin-top:4px;"></textarea></label>
              <label style="font-size:11px;color:var(--muted);">Exclude managers / VPs<textarea id="staleExclude" placeholder="Dana Manager&#10;Vic VP" style="height:58px;margin-top:4px;"></textarea></label>
            </div>
            <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-top:10px;">
              <input id="staleVoice" class="field" style="flex:1;min-width:200px;" placeholder="Relay / voice command: add stage 3 · exclude Dana Manager · 60 days · NY only" />
              <button type="button" class="btn btn-sm btn-ghost stale-pro-action" data-action="apply-stale-voice">Apply & re-run</button>
            </div>
            <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-top:10px;padding-top:10px;border-top:1px solid var(--border);">
              <button type="button" class="btn btn-sm stale-pro-action" data-action="generate-stale-report">Generate report</button>
              <select id="staleExportRep" class="field" style="min-width:140px;" aria-label="Export one rep"></select>
              <button type="button" class="btn btn-sm btn-ghost stale-export stale-pro-action" data-format="xlsx">Export .xlsx</button>
              <button type="button" class="btn btn-sm btn-ghost stale-export stale-pro-action" data-format="pdf">Export PDF</button>
              <button type="button" class="btn btn-sm btn-ghost stale-pro-action" data-action="handoff-stale-report">Draft-only handoff</button>
              <input id="stalePresetName" class="field" style="flex:1;min-width:130px;" placeholder="Save current filters as preset" />
              <button type="button" class="btn btn-sm btn-ghost stale-pro-action" data-action="save-stale-preset">Save preset</button>
              <button type="button" class="btn btn-sm btn-ghost stale-pro-action" data-action="delete-stale-preset">Delete preset</button>
            </div>
            <div id="staleSummary" style="margin-top:12px;"><p class="empty-state">Upload a Salesforce opportunity CSV to build a read-only stale list. Last Activity decides stale; Last Modified only changes on system updates.</p></div>
            <div id="staleReps" style="margin-top:8px;"></div>
            <div id="staleRows" style="margin-top:8px;overflow-x:auto;"></div>
            <div id="staleBlank" style="margin-top:10px;"></div>
          </div>
        </div>
      </details>

      <details class="mission-drawer" id="missionSecondChance">
        <summary>Second chance</summary>
        <div class="mission-drawer-body">
          <div style="font-size:11px;color:var(--muted);margin:8px 0;">Dormant · unbooked</div>
          <div id="secondChanceList"><p class="empty-state">No second-chance leads right now. Dormant and unbooked intake leads show up here.</p></div>
        </div>
      </details>

      <details class="mission-drawer" id="missionDelivery">
        <summary>Delivery handoff</summary>
        <div class="mission-drawer-body">
          <div style="font-size:11px;color:var(--muted);margin:8px 0;">Permit · survey · install · PTO</div>
          <div id="deliveryBoard"><p class="empty-state">Won deals open a delivery checklist here.</p></div>
        </div>
      </details>

      <details class="mission-drawer" id="missionMoreLists">
        <summary>Cold deals · next actions · recent approvals</summary>
        <div class="mission-drawer-body">
          <h2 style="font-size:13px;margin:10px 0 6px;">Cold & stalled deals</h2>
          <div id="coldStalledList"><p class="empty-state">No cold or stalled deals yet. Run a pipeline sync to see heat cues.</p></div>
          <h2 style="font-size:13px;margin:10px 0 6px;">Next actions</h2>
          <div id="nextActionsList"><p class="empty-state">Actions appear after triage scores your pipeline.</p></div>
          <h2 style="font-size:13px;margin:10px 0 6px;">Recent approvals</h2>
          <div id="recentApprovals"><p class="empty-state">No approvals yet. Review drafts in the Sign-Off Queue.</p></div>
        </div>
      </details>
    </div>

    <!-- What's New: footer, dismissible -->
    <div class="card mission-whats-new" id="missionWhatsNew">
      <div class="card-head">
        <div>
          <h2>What's New</h2>
          <span style="font-size:11px;color:var(--muted);" id="whatsNewVersion">v__HANDL_VERSION__</span>
        </div>
        <button type="button" class="btn btn-sm btn-ghost" data-action="dismiss-whats-new">Dismiss</button>
      </div>
      <div id="whatsNewBody"><p class="empty-state">Loading release notes…</p></div>
    </div>
  </div>

  <div id="tab-queue" class="hidden">
    <div class="top">
      <div><h1>Sign-Off Queue</h1><p>Agent drafts land here. Open in Mail or ask Relay to refine.</p></div>
      <div style="display:flex;gap:8px;">
        <button class="btn btn-ghost" data-action="approve-selected">Approve Selected</button>
        <button id="approveAllBtn" class="btn btn-green" data-action="approve-all">Select All · Approve</button>
      </div>
    </div>
    <div class="card">
      <div class="card-head"><h2>Pending &amp; Approved Drafts</h2><span style="font-size:11px;color:var(--muted);">Agent-autonomous · Disclaimer Lock ON</span></div>
      <div id="queueBox"></div>
    </div>
  </div>

  <div id="tab-intake" class="hidden">
    <div class="top">
      <div><h1>Intake · Style</h1><p>Paste notes or transcripts and proposal templates. PII sealed at rest. Style learned from your approvals.</p></div>
    </div>
    <div class="card" style="margin-bottom:14px;">
      <div class="card-head"><h2>Paste notes or transcript</h2><span style="font-size:11px;color:var(--muted);">text · template</span></div>
      <div style="display:flex;flex-direction:column;gap:8px;">
        <select id="intakeKind" class="field">
          <option value="audio">Note (transcript)</option>
          <option value="photo">Photo text (OCR)</option>
          <option value="template">Proposal template</option>
        </select>
        <input id="intakeFilename" class="field" placeholder="filename (e.g. site-bill.jpg)" />
        <textarea id="intakeText" class="field" rows="5" placeholder="Paste transcript, OCR text, or template body. Use double-brace placeholders in templates."></textarea>
        <input id="intakeOpp" class="field" placeholder="Opportunity ID (optional)" />
        <button class="btn btn-green" id="intakeSubmitBtn" data-action="submit-intake">Submit intake to draft</button>
      </div>
      <div id="intakeResult" style="margin-top:12px;font-size:12px;color:var(--muted);"></div>
    </div>
    <div class="card" style="margin-bottom:14px;">
      <div class="card-head"><h2>Style profile</h2><button class="btn btn-sm btn-ghost" data-action="load-style">Refresh</button></div>
      <div id="styleProfile"><p class="empty-state">Approve a draft and Handl learns how you speak.</p></div>
    </div>
    <div class="card">
      <div class="card-head"><h2>Recent sealed intake</h2><button class="btn btn-sm btn-ghost" data-action="load-intake">Refresh</button></div>
      <div id="intakeList"><p class="empty-state">No intake yet.</p></div>
    </div>
  </div>

  <div id="tab-inbox" class="hidden">
    <div class="top"><div><h1>Inbox</h1><p>Mail captured from your desktop — live, no API keys</p></div></div>
    <div class="card">
      <div class="card-head"><h2>Messages</h2><button class="btn btn-sm btn-ghost" data-action="load-mailbox">Refresh</button></div>
      <div id="mailboxList"><p class="empty-state">Open Handl.app on your Mac with Mail running — messages appear here.</p></div>
    </div>
  </div>

  <div id="tab-relay" class="hidden">
    <div class="top"><div><h1>Relay · Authoritative Helper</h1><p>Grounded in live pipeline, compliance rules &amp; local email context</p></div></div>
    <div class="card">
      <div style="display:flex;gap:8px;">
        <input id="helperInput" type="text" placeholder="Ask Relay or search email context (e.g. 'email: Alex Rivera', 'What is stuck in Stage 4?')" class="field" style="flex:1;padding:9px 12px;font-size:13px;" />
        <button class="btn" data-action="ask-helper">Ask Relay</button>
      </div>
      <div id="helperReply" style="margin-top:14px;font-size:13px;color:var(--muted);"></div>
    </div>
  </div>

  <div id="tab-plugins" class="hidden">
    <div class="top">
      <div><h1>Tech Stack &amp; Retention Vault</h1><p>Handl reads whatever is open in your OS browser and keeps it in sync. No CSV required.</p></div>
      <button class="btn btn-green" data-action="crm-sync-now" title="Sync Salesforce / HubSpot now (read-only)">⟳ Sync now</button>
    </div>
    <div class="card" style="margin-bottom:14px;display:flex;gap:10px;align-items:center;flex-wrap:wrap;">
      <input id="pluginSearch" type="text" placeholder="Search apps (e.g. Roofr, Salesforce, HubSpot)..." data-action="render-plugins" style="flex:1;min-width:200px;background:#09090b;color:#fff;border:1px solid var(--border);border-radius:8px;padding:8px 12px;font-size:12px;" />
      <select id="pluginCatFilter" aria-label="Plugin category filter" data-action="render-plugins" style="background:#09090b;color:#fff;border:1px solid var(--border);border-radius:8px;padding:8px 10px;font-size:12px;">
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
      <select id="pluginStatusFilter" aria-label="Plugin status filter" data-action="render-plugins" style="background:#09090b;color:#fff;border:1px solid var(--border);border-radius:8px;padding:8px 10px;font-size:12px;">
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
      <button class="btn btn-sm" data-action="add-custom-plugin">+ Add &amp; Connect</button>
    </div>
    <div class="card" id="phoneSync" style="margin-bottom:14px;">
      <div class="card-head"><h2>Phone (PWA)</h2><span style="font-size:11px;color:var(--muted);">Same Inbox & Pipeline as desktop</span></div>
      <p style="font-size:12px;color:var(--muted);margin:0 0 10px;">Your Mac's Handl.app feeds the cloud. This phone sees the same <strong>Inbox</strong> and <strong>Pipeline</strong> live. To capture from the phone itself, use iOS Shortcuts: run <em>Get Contents of URL</em> on <code>POST /import/page</code> with your Agent API key from Account &amp; Billing.</p>
      <button class="btn btn-sm btn-ghost" data-action="show-tab" data-tab="inbox">Open Inbox</button>
    </div>
    <div class="card" id="syncHero" style="margin-bottom:18px;border:1px solid rgba(99,102,241,0.45);background:linear-gradient(135deg,rgba(99,102,241,0.16),rgba(16,185,129,0.08));">
      <div style="display:flex;gap:16px;align-items:center;flex-wrap:wrap;">
        <div style="width:52px;height:52px;border-radius:14px;background:rgba(99,102,241,0.25);display:flex;align-items:center;justify-content:center;font-size:26px;">🔄</div>
        <div style="flex:1;min-width:220px;">
          <h2 style="margin:0 0 4px;font-size:18px;">Handl Sync — live from your desktop</h2>
          <p style="margin:0;font-size:13px;color:var(--muted);">Mac, Windows, iPhone, Android — keep Mail/Outlook/CRM open and Handl reads it. The Chrome extension posts with your per-tenant API key (Account &amp; Billing), never cookies. The old cookie bookmarklet is retired.</p>
        </div>
        <div style="display:flex;gap:8px;flex-wrap:wrap;">
          <button class="btn" id="startSyncBtn" data-action="start-desktop-sync">Start desktop sync</button>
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
        <button class="btn" data-action="run-miner">⛏️ Mine &amp; Prompt Outreach</button>
      </div>
      <div style="margin-bottom:12px;">
        <textarea id="minerCsvInput" placeholder="Paste a Salesforce CSV export to mine (optional if you already ran Sync &amp; Run Pipeline)." style="height:60px;"></textarea>
      </div>
      <div style="display:flex;gap:8px;padding-top:10px;border-top:1px solid var(--border);">
        <input id="minerRelayInput" type="text" placeholder="Relay Customer &amp; Email Search (e.g. 'Alex Rivera', 'electric bill')" style="flex:1;background:#09090b;color:#fff;border:1px solid var(--border);border-radius:8px;padding:8px 12px;font-size:12px;" />
        <button class="btn btn-ghost" data-action="ask-miner-relay">Ask Relay</button>
      </div>
      <div id="minerRelayReply" style="margin-top:8px;font-size:12px;color:var(--muted);"></div>
    </div>
    <div class="card"><div id="minerResults"><div class="empty-state intent-empty" style="text-align:left;padding:14px 8px;">
      <h3 style="margin:0 0 6px;">What are you here to do?</h3>
      <p style="margin:0;">Mine dormant leads by age and stage, or load the sample pipeline first.</p>
      <div class="intent-actions">
        <button type="button" class="btn btn-sm" data-action="sample-then-miner">Load sample pipeline</button>
        <button type="button" class="btn btn-sm btn-ghost" data-action="run-miner">Run miner now</button>
        <button type="button" class="btn btn-sm btn-ghost" data-action="show-tab" data-tab="mission">Back to Mission</button>
      </div>
    </div></div></div>
  </div>

  <!--IF:voice_coach-->
  <div id="tab-voice" class="hidden">
    <div class="top"><div><h1>Voice Coaching &amp; Appointment Review</h1><p>Upload sales appointment audio, tie it to an opportunity, and get AI tactic ratings</p></div></div>
    <div class="card" style="margin-bottom:18px;">
      <div style="display:flex;gap:12px;align-items:center;flex-wrap:wrap;">
        <select id="voiceOpp" aria-label="Opportunity for voice coaching" data-action="update-voice-cta" style="background:#09090b;color:#fff;border:1px solid var(--border);border-radius:6px;padding:8px;font-size:12px;">
          <option value="">Connect CRM &amp; Sync Pipeline to load appointments</option>
        </select>
        <label class="file-label">🎙️ Choose audio<input id="voiceFile" type="file" accept="audio/*" data-action="voice-file-label" /></label>
        <button class="btn" id="voiceUploadBtn" data-action="analyze-voice" disabled>🎙️ Upload &amp; Rate Appointment</button>
        <p id="voiceHelper" style="flex-basis:100%;margin:6px 0 0;font-size:11px;color:var(--muted);">Pick an opportunity and an audio file to enable rating.</p>
      </div>
    </div>
    <div class="card" id="voiceResults"><p style="color:var(--muted);font-size:13px;">Upload an appointment clip to generate skill ratings and tactical tweaks.</p></div>
  </div>
  <!--/IF:voice_coach-->

  <div id="tab-audit" class="hidden">
    <div class="top"><div><h1>Audit &amp; Autonomy Log</h1><p>Immutable record of autonomous actions, approvals, and compliance blocks</p></div>
      <div style="display:flex;gap:8px;align-items:center;">
        <span style="font-size:11px;color:var(--muted);">Retention: local SQLite + daily backup (14) · S3 off-box when HANDL_BACKUP_S3_* set</span>
        <button class="btn btn-sm btn-ghost" data-action="export-audit-csv">CSV</button>
        <button class="btn btn-sm btn-ghost" data-action="export-audit-json">JSON</button>
      </div>
    </div>
    <div class="card" id="movementCard" style="margin-bottom:12px;">
      <div class="card-head"><h2>Movement</h2><span style="font-size:11px;color:var(--muted);">Authority state · reversible until handoff</span></div>
      <div id="movementSummary" style="font-size:12px;color:var(--muted);margin-bottom:8px;">Loading movement…</div>
      <div class="table-wrap">
        <table>
          <thead><tr><th>Time</th><th>Agent</th><th>Action</th><th>State</th><th>Reversibility</th></tr></thead>
          <tbody id="movementTable"></tbody>
        </table>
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
        <div><strong>Handl Pro — Single Paid Plan</strong><br><span style="font-size:12px;color:var(--muted);">$49/month · Full Autonomous Pipeline, Relay &amp; Vault</span></div>
        <span class="tag" id="planStatusTag">Checking…</span>
      </div>
      <div class="row" id="trialRow" style="display:none;">
        <div><strong id="trialTitle">Pro preview</strong><br><span style="font-size:12px;color:var(--muted);" id="trialDetail">Your 14-day trial is running.</span></div>
        <span class="tag" id="trialDaysTag">Trial</span>
      </div>
      <div class="row" id="freeTierRow" style="display:none;">
        <div><strong>Free for few</strong><br><span style="font-size:12px;color:var(--muted);" id="freeTierDetail">1–3 seats · read + limited triage</span></div>
        <span class="tag" id="freeSeatsTag">Free</span>
      </div>
      <div class="row">
        <div><strong>Backend Kill Switch</strong><br><span style="font-size:12px;color:var(--muted);">Suspends all autonomous execution if subscription is unpaid</span></div>
        <span class="tag" id="killSwitchTag">Checking…</span>
      </div>
      <div style="margin-top:14px;display:flex;gap:8px;flex-wrap:wrap;">
        <button class="btn" id="subscribeBtn" data-action="open-checkout">Subscribe ($49/mo · Stripe)</button>
        <button class="btn btn-ghost hidden" id="manageBillingBtn" data-action="billing-info">Manage billing</button>
        <button class="btn btn-ghost hidden" id="acctOwnerBtn" data-action="show-tab" data-tab="owner">Manage Subscription (Command Center)</button>
      </div>
    </div>
    <div class="card" style="margin-top:18px;">
      <div class="card-head"><h2>Roles & visibility</h2><span style="font-size:11px;color:var(--muted);">owner · manager · rep · field-tech</span></div>
      <p style="font-size:12px;color:var(--muted);margin:0 0 10px;">Reps and field-techs see their own (or unassigned) deals. Managers and owners see all. Sensitive routes — billing keys, agent live mode, scope changes — require owner or manager.</p>
      <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;">
        <select id="roleSelect" class="field" style="min-width:180px;" data-action="save-role">
          <option value="owner">Owner — full control</option>
          <option value="manager">Manager — see all deals</option>
          <option value="rep">Rep — see own deals</option>
          <option value="field-tech">Field-tech — see own deals</option>
        </select>
        <span class="tag" id="roleTag">…</span>
      </div>
    </div>
    <div class="card" style="margin-top:18px;">
      <div class="card-head"><h2>Security & sessions</h2><span style="font-size:11px;color:var(--muted);">SSO · 2FA · session controls</span></div>
      <div id="securityPanel" style="font-size:12px;color:var(--muted);">Loading security posture…</div>
      <div style="margin-top:12px;display:flex;gap:8px;flex-wrap:wrap;">
        <button class="btn btn-ghost btn-sm" data-action="logout-all-sessions">Sign out all sessions</button>
        <button class="btn btn-ghost btn-sm" data-action="load-security">Refresh</button>
      </div>
    </div>
    <div class="card" style="margin-top:18px;">
      <div class="card-head"><h2>Feature flags</h2><span style="font-size:11px;color:var(--muted);">Staged rollout · HANDL_FLAGS</span></div>
      <p style="font-size:12px;color:var(--muted);margin:0 0 10px;">Global flags come from <code>HANDL_FLAGS</code>; per-tenant flags stack on top. What's New lists what's on.</p>
      <div id="flagsPanel" style="font-size:12px;color:var(--muted);">Loading flags…</div>
      <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-top:10px;">
        <input id="flagsInput" class="field" placeholder="e.g. adoption_coach, whats_new" style="flex:1;min-width:180px;" />
        <button class="btn btn-sm" data-action="save-flags">Save flags</button>
      </div>
    </div>
    <div class="card" style="margin-top:18px;">
      <div class="card-head"><h2>Agent permissions</h2><span style="font-size:11px;color:var(--muted);">Per-tenant scope for named agents</span></div>
      <p style="font-size:12px;color:var(--muted);margin:0 0 10px;">Control how far Miner, Triage, Relay, Closer, and Hygiene can go. Every write still lands in the Sign-Off Queue unless you choose live writes.</p>
      <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;">
        <select id="agentScopeSelect" class="field" style="min-width:220px;" data-action="save-agent-scope">
          <option value="read-only">Read-only — agents observe only</option>
          <option value="draft">Draft — agents draft, you approve</option>
          <option value="write-with-approve">Write with approve — auto-queue + disclaimer lock</option>
          <option value="write-live">Write live — agents may act autonomously</option>
        </select>
        <span class="tag" id="agentScopeTag">…</span>
      </div>
    </div>
    <div class="card" style="margin-top:18px;">
      <div class="card-head"><h2>AI credits</h2><span style="font-size:11px;color:var(--muted);" id="aiCreditsLabel">__AI_CREDITS_LABEL__</span></div>
      <div style="font-size:12px;color:var(--muted);" id="aiCreditsBlurb">Drafts and agent runs draw from this workspace pool.</div>
      <div class="credit-meter"><span id="creditMeterBar" style="width:100%"></span></div>
      <div style="display:flex;justify-content:space-between;font-size:12px;color:var(--muted);">
        <span id="creditMeterText">Sign in to see credits</span>
        <button class="btn btn-sm btn-ghost" data-action="load-credits">Refresh</button>
      </div>
    </div>
    <div class="card" style="margin-top:18px;">
      <div class="card-head"><h2>Trust center</h2><span style="font-size:11px;color:var(--muted);">Security posture & AI privacy</span></div>
      <p style="font-size:12px;color:var(--muted);margin:0 0 10px;">Encryption, tenant isolation, audit trail, subprocessors, and our never-train-on-your-data pledge.</p>
      <button class="btn btn-ghost" data-action="show-trust">View trust posture</button>
      <div id="trustPanel" class="hidden" style="margin-top:12px;font-size:12px;color:var(--muted);"></div>
    </div>
    <div class="card" style="margin-top:18px;">
      <div class="card-head"><h2>Agent API key</h2><span style="font-size:11px;color:var(--muted);">Connect your own AI agent</span></div>
      <p style="font-size:12px;color:var(--muted);margin:0 0 10px;">Give this to Zapier, n8n, Claude, GPT, or any agent. It can run triage, queue, and send as you.</p>
      <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;">
        <code id="publicApiKey" style="flex:1;min-width:200px;background:#09090b;border:1px solid var(--border);border-radius:8px;padding:9px 12px;font-size:11px;word-break:break-all;color:var(--muted);">Sign in to see your key</code>
        <button class="btn" data-action="copy-agent-key">Copy</button>
        <button class="btn btn-ghost" id="revealKeyBtn" type="button" data-action="toggle-reveal-key">Reveal</button>
        <button class="btn btn-ghost" type="button" data-action="rotate-agent-key">Rotate key</button>
      </div>
    </div>
    <div class="card" style="margin-top:18px;">
      <div class="card-head"><h2>Website intake token</h2><span style="font-size:11px;color:var(--muted);">Form embed · create-lead only</span></div>
      <p style="font-size:12px;color:var(--muted);margin:0 0 10px;">Put this in your form’s POST body as <code>site_token</code> (never in the URL). It can only create leads via /intake and /intake/agent — it cannot read your queue or call the API.</p>
      <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;">
        <code id="siteToken" style="flex:1;min-width:200px;background:#09090b;border:1px solid var(--border);border-radius:8px;padding:9px 12px;font-size:11px;word-break:break-all;color:var(--muted);">Sign in to see your site token</code>
        <button class="btn" data-action="copy-site-token">Copy</button>
        <button class="btn btn-ghost" id="revealSiteTokenBtn" type="button" data-action="toggle-reveal-site-token">Reveal</button>
        <button class="btn btn-ghost" type="button" data-action="rotate-site-token">Rotate token</button>
      </div>
    </div>
    <div class="card admin-only hidden" style="margin-top:18px;">
      <div class="card-head"><h2>Owner Override</h2><span style="font-size:11px;color:var(--muted);">Optional · skip checkout</span></div>
      <p style="font-size:12px;color:var(--muted);margin:0 0 12px;">Have an owner-issued code? Enter it here to unlock Handl Pro without Stripe.</p>
      <div style="display:flex;gap:8px;flex-wrap:wrap;">
        <input id="accountOverrideCode" type="password" placeholder="Override code (e.g. HNDL-…)" style="flex:1;min-width:180px;background:#09090b;color:#fff;border:1px solid var(--border);border-radius:8px;padding:9px 12px;font-size:13px;" />
        <button class="btn" data-action="apply-override-code">Apply Override</button>
      </div>
      <p id="overrideSectionMsg" class="empty-state" style="display:none;padding:10px 0 0;"></p>
    </div>
  </div>

  <div id="tab-owner" class="hidden">
    <div class="top"><div><h1>Owner Command Center</h1><p>Admin only · subscribers, live status, Kill Switch</p></div>
      <button class="btn btn-ghost" data-action="show-tab" data-tab="mission">← Back to app</button>
    </div>
    <div class="card admin-gate" style="margin-bottom:18px;display:flex;gap:8px;align-items:center;flex-wrap:wrap;">
      <input id="inAppAdmEmail" type="email" placeholder="Admin Email" style="background:#09090b;color:#fff;border:1px solid var(--border);border-radius:6px;padding:7px 10px;font-size:12px;" />
      <input id="inAppAdmPass" type="password" placeholder="Admin Password" style="background:#09090b;color:#fff;border:1px solid var(--border);border-radius:6px;padding:7px 10px;font-size:12px;" />
      <button class="btn btn-sm" data-action="in-app-admin-login">Admin Sign In</button>
    </div>
    <div class="card admin-only hidden" style="margin-bottom:18px;display:flex;gap:8px;align-items:center;flex-wrap:wrap;">
      <input id="inAppNewTenant" type="email" placeholder="Subscriber Email (e.g. user@company.com)" style="min-width:240px;background:#09090b;color:#fff;border:1px solid var(--border);border-radius:6px;padding:7px 10px;font-size:12px;" />
      <button class="btn btn-sm" data-action="in-app-add-subscriber">+ Add Subscriber</button>
    </div>
    <div class="card"><div class="card-head"><h2>Subscribers &amp; Status</h2>
      <div id="tenantBulkBar" style="display:flex;gap:6px;align-items:center;flex-wrap:wrap;">
        <button class="btn btn-sm btn-ghost" data-action="tenant-bulk" data-op="info">View info</button>
        <button class="btn btn-sm btn-green" data-action="tenant-bulk" data-op="grant">Grant Pro</button>
        <button class="btn btn-sm btn-ghost" data-action="tenant-bulk" data-op="suspend">Suspend</button>
        <button class="btn btn-sm btn-red" data-action="tenant-bulk" data-op="delete">Delete</button>
        <select id="grantDays" style="background:#09090b;color:#fff;border:1px solid var(--border);border-radius:6px;padding:5px 8px;font-size:11px;">
          <option value="0">Open-ended</option>
          <option value="30">30 days</option>
          <option value="90" selected>90 days</option>
          <option value="365">365 days</option>
        </select>
        <label style="font-size:11px;color:var(--muted);display:flex;align-items:center;gap:4px;cursor:pointer;"><input type="checkbox" id="showTenantEmails" data-action="load-in-app-tenants" /> Show emails</label>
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
    <div id="oauthLoginBtns" style="display:flex;flex-direction:column;gap:8px;margin:0 0 12px;">
      <button type="button" class="btn btn-ghost" id="googleLoginBtn" data-action="oauth-login" data-provider="google" disabled style="width:100%;" title="Not configured yet">Coming soon</button>
      <button type="button" class="btn btn-ghost" id="microsoftLoginBtn" data-action="oauth-login" data-provider="microsoft" disabled style="width:100%;" title="Not configured yet">Coming soon</button>
    </div>
    <div style="display:flex;align-items:center;gap:8px;margin:0 0 12px;">
      <span style="flex:1;height:1px;background:var(--border);"></span>
      <span style="font-size:11px;color:var(--muted);">or use email</span>
      <span style="flex:1;height:1px;background:var(--border);"></span>
    </div>
    <form id="authForm" autocomplete="on" data-action="sign-in">
      <input id="loginEmail" type="email" name="email" autocomplete="username" placeholder="Work email (e.g. alex@company.com)" style="width:100%;background:#09090b;color:#fff;border:1px solid var(--border);border-radius:8px;padding:9px 12px;font-size:13px;margin-bottom:10px;" />
      <input id="loginPass" type="password" name="password" autocomplete="current-password" placeholder="Password" style="width:100%;background:#09090b;color:#fff;border:1px solid var(--border);border-radius:8px;padding:9px 12px;font-size:13px;margin-bottom:10px;" />
      <input id="verifyCode" type="text" maxlength="6" placeholder="Optional code (only if we emailed you)" class="hidden" style="width:100%;background:#09090b;color:#fff;border:1px solid var(--accent);border-radius:8px;padding:9px 12px;font-size:13px;margin-bottom:12px;" />
      <div style="display:flex;gap:8px;">
        <button type="submit" class="btn" style="flex:1;">Sign In</button>
        <button type="button" class="btn btn-ghost" style="flex:1;" id="signUpBtn" data-action="sign-up">Sign Up ($49/mo)</button>
        <button type="button" class="btn btn-green hidden" style="flex:1;" id="verifyBtn" data-action="verify-email">Verify 6-Digit Code</button>
      </div>
    </form>
  </div>
</div>

<div id="aiKeyModal" class="hidden" style="position:fixed;inset:0;background:rgba(9,9,11,0.55);backdrop-filter:blur(16px) saturate(120%);-webkit-backdrop-filter:blur(16px) saturate(120%);display:flex;align-items:center;justify-content:center;z-index:215;">
  <div class="card" style="width:380px;box-shadow:0 24px 60px rgba(0,0,0,0.5);border-radius:20px;">
    <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px;">
      <strong id="aiKeyTitle" style="font-size:15px;">Connect your AI</strong>
      <button class="btn btn-ghost btn-sm" data-action="close-ai-key-modal">✕</button>
    </div>
    <p id="aiKeyHelp" style="font-size:12px;color:var(--muted);margin:0 0 12px;">Paste your API key. It stays on your workspace and powers Relay + drafts.</p>
    <input id="aiApiKey" type="password" placeholder="API key" style="width:100%;background:#09090b;color:#fff;border:1px solid var(--border);border-radius:8px;padding:9px 12px;font-size:13px;margin-bottom:12px;" />
    <div style="display:flex;gap:8px;">
      <button class="btn" style="flex:1;" data-action="save-ai-key">Connect</button>
      <button class="btn btn-ghost" style="flex:1;" data-action="skip-ai-key">Use templates for now</button>
    </div>
    <p id="aiKeyStatus" style="font-size:11px;color:var(--muted);margin:10px 0 0;"></p>
  </div>
</div>
<div id="apiKeyModal" class="hidden" style="position:fixed;inset:0;background:rgba(9,9,11,0.55);backdrop-filter:blur(16px) saturate(120%);-webkit-backdrop-filter:blur(16px) saturate(120%);display:flex;align-items:center;justify-content:center;z-index:216;">
  <div class="card" style="width:380px;box-shadow:0 24px 60px rgba(0,0,0,0.5);border-radius:20px;">
    <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px;">
      <strong id="apiKeyTitle" style="font-size:15px;">Integration API key</strong>
      <button class="btn btn-ghost btn-sm" data-action="close-api-key-modal">✕</button>
    </div>
    <p style="font-size:12px;color:var(--muted);margin:0 0 12px;">Optional. If this system gives you an API key, paste it here. Portal + CSV still work without one.</p>
    <input id="integrationApiKey" type="password" placeholder="API key" style="width:100%;background:#09090b;color:#fff;border:1px solid var(--border);border-radius:8px;padding:9px 12px;font-size:13px;margin-bottom:12px;" />
    <div style="display:flex;gap:8px;">
      <button class="btn" style="flex:1;" data-action="save-integration-api-key">Save key</button>
      <button class="btn btn-ghost" style="flex:1;" data-action="remove-integration-api-key">Remove</button>
    </div>
  </div>
</div>
<div id="subBrowserModal" class="hidden" style="position:fixed;inset:0;background:rgba(9,9,11,0.55);backdrop-filter:blur(16px) saturate(120%);-webkit-backdrop-filter:blur(16px) saturate(120%);display:flex;align-items:center;justify-content:center;z-index:210;">
  <div class="card" style="width:460px;max-width:92vw;">
    <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:12px;">
      <strong id="subBrowserTitle" style="font-size:15px;">Open portal</strong>
      <button class="btn btn-ghost btn-sm" data-action="close-sub-browser-modal">✕</button>
    </div>
    <p style="font-size:12px;color:var(--muted);margin:0 0 12px;">Opens the portal in a new window. Handl does not sync data from this session.</p>
    <input id="subBrowserUrl" type="text" readonly style="width:100%;background:#09090b;color:var(--muted);border:1px solid var(--border);border-radius:6px;padding:8px 10px;font-size:12px;margin-bottom:12px;" />
    <div style="display:flex;gap:8px;flex-wrap:wrap;">
      <a id="subBrowserLink" href="#" target="_blank" rel="noopener noreferrer" class="btn" style="flex:1;text-align:center;text-decoration:none;" data-action="open-portal-window">Open portal ↗</a>
      <button class="btn btn-green" style="flex:1;" data-action="confirm-sub-browser">Mark session kept</button>
    </div>
  </div>
</div>

<div id="tourModal" class="hidden" style="position:fixed;bottom:16px;left:16px;right:16px;max-width:380px;background:rgba(18,18,23,0.86);backdrop-filter:blur(20px) saturate(140%);-webkit-backdrop-filter:blur(20px) saturate(140%);border:1px solid var(--accent);border-radius:16px;padding:14px;box-shadow:0 16px 40px rgba(0,0,0,0.45);z-index:220;">
  <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px;">
    <span id="tourStepLabel" style="font-size:11px;font-weight:700;color:var(--accent);text-transform:uppercase;">Step 1 of 5</span>
    <button class="btn btn-ghost btn-sm" data-action="end-tour">Skip</button>
  </div>
  <h3 id="tourTitle" style="margin:0 0 6px;font-size:15px;"></h3>
  <p id="tourBody" style="margin:0 0 12px;font-size:12px;color:var(--muted);line-height:1.45;"></p>
  <div style="display:flex;justify-content:flex-end;gap:8px;">
    <button class="btn btn-sm" id="tourNextBtn" data-action="next-tour-step">Next →</button>
  </div>
</div>

<div id="relayBar" title="Click to expand Relay" style="position:fixed;left:10px;bottom:10px;height:34px;padding:0 18px;background:rgba(99,102,241,0.9);backdrop-filter:blur(12px);-webkit-backdrop-filter:blur(12px);border:1px solid rgba(255,255,255,0.2);border-radius:17px;cursor:pointer;z-index:120;display:flex;align-items:center;justify-content:center;color:#fff;font-size:11px;font-weight:700;letter-spacing:0.8px;user-select:none;box-shadow:0 12px 32px rgba(0,0,0,0.42);" data-action="expand-relay">⚡ RELAY</div>
<div id="relayDock" class="relay-dock" style="position:fixed;bottom:16px;right:20px;width:340px;border-radius:16px;padding:10px 12px;z-index:99;">
  <div id="relayDrag" style="display:flex;align-items:center;justify-content:space-between;gap:6px;margin-bottom:6px;cursor:move;user-select:none;">
    <div class="dock-title" style="font-size:11px;font-weight:700;color:var(--accent);">⚡ RELAY · QUICK ASK</div>
    <div style="display:flex;gap:4px;align-items:center;">
      <span class="dock-label" style="font-size:10px;color:var(--muted);">Theme</span>
      <button id="themeToggle" class="btn btn-sm btn-ghost" aria-label="Switch light or dark theme" data-action="toggle-theme-stop" title="Switch light / dark">☾</button>
      <button class="btn btn-sm btn-ghost" data-action="collapse-relay" title="Collapse">—</button>
    </div>
  </div>
  <div style="display:flex;gap:6px;">
    <input id="dockInput" class="field" type="text" placeholder="Ask Relay on any page..." style="flex:1;padding:6px 8px;font-size:12px;" />
    <button id="micBtn" class="btn btn-sm btn-ghost" data-action="toggle-relay-mic" title="Talk to Relay" aria-label="Talk to Relay">🎤</button>
    <button class="btn btn-sm" data-action="ask-dock-relay">Ask</button>
  </div>
  <div id="dockReply" class="dock-label" style="font-size:11px;color:var(--muted);margin-top:6px;"></div>
</div>
<div id="feedbackModal" class="hidden" style="position:fixed;inset:0;background:rgba(0,0,0,0.45);z-index:200;display:flex;align-items:center;justify-content:center;padding:16px;">
  <div class="card" style="width:min(420px,100%);padding:16px;">
    <div class="card-head"><h2>Send feedback</h2><button class="btn btn-ghost btn-sm" data-action="close-feedback">✕</button></div>
    <p style="font-size:12px;color:var(--muted);margin:0 0 10px;">Blockers, nits, or delight — it lands in Handl triage.</p>
    <textarea id="feedbackText" class="field" style="width:100%;min-height:110px;resize:vertical;"></textarea>
    <div style="display:flex;gap:8px;justify-content:flex-end;margin-top:12px;">
      <button class="btn btn-ghost" data-action="close-feedback">Cancel</button>
      <button class="btn" data-action="submit-feedback">Send</button>
    </div>
  </div>
</div>
<div id="pfModal" class="hidden" style="position:fixed;inset:0;background:rgba(0,0,0,0.45);z-index:200;display:flex;align-items:center;justify-content:center;padding:16px;">
  <div class="card" style="width:min(620px,100%);max-height:88vh;overflow:auto;padding:16px;">
    <div class="card-head"><h2>Proposal follow-up</h2><button class="btn btn-ghost btn-sm" data-action="pf-close">✕</button></div>
    <div id="pfScreenBody"><p class="empty-state">Loading…</p></div>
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
function sendToast(data, successMsg) {
  // Gate 7 honesty: a mock send is never real delivery. Say so in the UI.
  if (data && data.test_mode) {
    toast('Test mode — not delivered. ' + (data.provider ? '(provider: ' + data.provider + ')' : ''), false);
    return;
  }
  toast(successMsg, false);
}

function dispatchHandlAction(el, e) {
  if (!el) return false;
  const name = el.getAttribute('data-action') || '';
  const fn = HANDL_ACTIONS[name];
  if (typeof fn !== 'function') return false;
  fn(el, e);
  return true;
}
const HANDL_ACTIONS = {
  'show-tab': (el) => {
    const tab = el.dataset.tab || '';
    const btn = el.classList.contains('nav-btn') ? el : navBtn(tab);
    showTab(tab, btn);
  },
  'show-plugins': () => showTab('plugins', navBtn('plugins')),
  'show-queue': () => showTab('queue', navBtn('queue')),
  'show-account': () => showTab('account', navBtn('account')),
  'show-mission-sequences': () => {
    showTab('mission', navBtn('mission'));
    const s = document.getElementById('missionSequences');
    if (s) {
      if (typeof s.open !== 'undefined') s.open = true;
      s.scrollIntoView();
    }
  },
  'dismiss-whats-new': () => {
    const w = document.getElementById('missionWhatsNew');
    if (w) w.classList.add('hidden');
  },
  'open-csv-input': () => {
    showTab('mission', navBtn('mission'));
    const box = document.getElementById('csvInput');
    const ta = document.getElementById('csvInputBox');
    if (box) box.classList.remove('hidden');
    if (ta) ta.focus();
  },
  'mark-csv-filled': () => {
    const box = document.getElementById('csvInput');
    if (box) box.dataset.filled = '1';
  },
  'read-csv-file': (el) => readCsvFile(el.files && el.files[0]),
  'read-stale-csv': (el) => readStaleCsv(el),
  'read-stale-contacts-csv': (el) => readStaleContactsCsv(el),
  'install-pwa': () => installPwa(),
  'open-auth-modal': () => {
    const m = document.getElementById('authModal');
    if (m) m.classList.remove('hidden');
    loadOAuthLoginButtons();
  },
  'start-tour': () => startTour(),
  'end-tour': () => endTour(),
  'next-tour-step': () => nextTourStep(),
  'send-feedback': () => sendFeedback(),
  'close-feedback': () => closeFeedback(),
  'submit-feedback': () => submitFeedback(),
  'toggle-theme': () => toggleTheme(),
  'toggle-theme-stop': (el, e) => { if (e) e.stopPropagation(); toggleTheme(); },
  'sign-out': () => signOut(),
  'sign-up': () => signUp(),
  'sign-in': (el, e) => { if (e) e.preventDefault(); signIn(); },
  'verify-email': () => verifyEmail(),
  'oauth-login': (el) => startOAuthLogin(el),
  'disconnect-login': (el) => disconnectLoginMethod(el.dataset.provider || ''),
  'set-login-password': () => setLoginPassword(),
  'open-checkout': () => openCheckout(),
  'billing-info': () => openBillingPortal(),
  'crm-sync-now': () => crmSyncNow(),
  'toggle-exception-only': () => toggleExceptionOnly(),
  'load-movement': () => loadMovement(),
  'set-model': () => setModel(),
  'toggle-lang': () => toggleLang(),
  'run-triage': () => runTriage(),
  'export-pipeline-csv': () => exportPipelineCsv(),
  'export-queue-csv': () => exportQueueCsv(),
  'load-agents': () => loadAgents(true),
  'load-sequences': () => loadSequences(),
  'advance-sequences': () => advanceSequences(),
  'enroll-sequence': () => enrollSequence(),
  'open-intake-form': () => openIntakeForm(),
  'submit-intake': () => submitIntake(),
  'load-stale-presets': () => loadStalePresets(),
  'apply-stale-voice': () => applyStaleVoice(),
  'generate-stale-report': () => generateStaleReport(),
  'handoff-stale-report': () => handoffStaleReport(),
  'save-stale-preset': () => saveStalePreset(),
  'delete-stale-preset': () => deleteStalePreset(),
  'approve-selected': () => approveSelected(),
  'approve-all': () => approveAll(),
  'load-style': () => loadStyle(),
  'load-intake': () => loadIntake(),
  'load-mailbox': () => loadMailbox(),
  'ask-helper': () => askHelper(),
  'render-plugins': () => renderPlugins(),
  'add-custom-plugin': () => addCustomPlugin(),
  'start-desktop-sync': () => startDesktopSync(),
  'run-miner': () => runMiner(),
  'ask-miner-relay': () => askMinerRelay(),
  'analyze-voice': () => analyzeVoice(),
  'update-voice-cta': () => updateVoiceCta(),
  'voice-file-label': (el) => {
    const name = el.files && el.files[0] ? el.files[0].name : '';
    const label = el.parentNode && el.parentNode.childNodes[0];
    if (label) label.textContent = name ? ('🎙️ ' + name) : '🎙️ Choose audio';
    updateVoiceCta();
  },
  'export-audit-csv': () => exportAuditCsv(),
  'export-audit-json': () => exportAuditJson(),
  'save-role': () => saveRole(),
  'logout-all-sessions': () => logoutAllSessions(),
  'load-security': () => loadSecurity(),
  'save-flags': () => saveFlags(),
  'save-agent-scope': () => saveAgentScope(),
  'load-credits': () => loadCredits(),
  'show-trust': () => showTrust(),
  'copy-agent-key': () => copyAgentKey(),
  'toggle-reveal-key': () => toggleRevealKey(),
  'rotate-agent-key': () => rotateAgentKey(),
  'copy-site-token': () => copySiteToken(),
  'toggle-reveal-site-token': () => toggleRevealSiteToken(),
  'rotate-site-token': () => rotateSiteToken(),
  'apply-override-code': () => applyOverrideCode(),
  'in-app-admin-login': () => inAppAdminLogin(),
  'in-app-add-subscriber': () => {
    const input = document.getElementById('inAppNewTenant');
    const v = (input && input.value || '').trim().toLowerCase();
    if (!v || !v.includes('@')) { toast('Enter a valid email address.', true); return; }
    inAppSetEnt(v, true, 'active');
    if (input) input.value = '';
  },
  'tenant-bulk': (el) => tenantBulk(el.dataset.op || ''),
  'load-in-app-tenants': () => loadInAppTenants(),
  'update-tenant-sel-count': () => updateTenantSelCount(),
  'close-ai-key-modal': () => {
    const m = document.getElementById('aiKeyModal');
    if (m) m.classList.add('hidden');
  },
  'save-ai-key': () => saveAiKey(),
  'skip-ai-key': () => skipAiKey(),
  'close-api-key-modal': () => {
    const m = document.getElementById('apiKeyModal');
    if (m) m.classList.add('hidden');
  },
  'save-integration-api-key': () => saveIntegrationApiKey(),
  'remove-integration-api-key': () => removeIntegrationApiKey(),
  'close-sub-browser-modal': () => {
    const m = document.getElementById('subBrowserModal');
    if (m) m.classList.add('hidden');
  },
  'open-portal-window': (el) => {
    try { window.__portalWin = window.open(el.href, 'handl-portal'); } catch (err) {}
  },
  'confirm-sub-browser': () => confirmSubBrowser(),
  'expand-relay': () => expandRelay(),
  'collapse-relay': (el, e) => { if (e) e.stopPropagation(); collapseRelay(); },
  'toggle-relay-mic': () => toggleRelayMic(),
  'ask-dock-relay': () => askDockRelay(),
  'pf-close': () => pfClose(),
  'pf-edit-toggle': () => pfEditToggle(),
  'pf-approve-send': () => pfApproveSend(),
  'pf-save-edit': () => pfSaveEdit(),
  'noop': (el, e) => { if (e) e.preventDefault(); },
  'sample-pipeline': () => startSamplePipeline(),
  'sample-then-miner': () => {
    startSamplePipeline();
    showTab('miner', navBtn('miner'));
  },
  'agent-dry-run': (el) => setAgentDryRun(el.dataset.id || '', el.dataset.dry === 'true'),
  'toggle-agent': (el) => toggleAgent(el.dataset.id || '', el.dataset.pause === 'true'),
  'enroll-second-chance': (el) => enrollSecondChance(el.dataset.id || ''),
  'prep-me': (el) => prepMe(el.dataset.id || ''),
  'enroll-from-pipeline': (el) => enrollFromPipeline(el.dataset.id || ''),
  'one-push-sms': (el) => onePushSms(el.dataset.id || ''),
  'start-edit-draft': (el) => startEditDraft(el.dataset.id || ''),
  'save-draft-edit': (el) => saveDraftEdit(el.dataset.id || ''),
  'send-draft': (el) => sendDraft(el.dataset.id || '', el.dataset.email || ''),
  'start-oauth': (el) => startOAuth(el.dataset.id || ''),
  'mark-reauth': (el) => markReauth(el.dataset.id || ''),
  'import-plugin-csv': (el) => importPluginCsv(el.dataset.id || ''),
  'open-api-key-modal': (el) => openApiKeyModal(el.dataset.id || ''),
};
document.addEventListener('click', (e) => {
  const el = e.target.closest('[data-action]');
  if (!el) return;
  if (el.matches('select, textarea, input, form')) return;
  dispatchHandlAction(el, e);
});
document.addEventListener('change', (e) => {
  const el = e.target.closest('[data-action]');
  if (!el || !el.matches('select, input, textarea')) return;
  dispatchHandlAction(el, e);
});
document.addEventListener('input', (e) => {
  const el = e.target.closest('[data-action]');
  if (!el || !el.matches('input, textarea')) return;
  dispatchHandlAction(el, e);
});
document.addEventListener('submit', (e) => {
  const form = e.target.closest('form[data-action]');
  if (!form) return;
  e.preventDefault();
  dispatchHandlAction(form, e);
});
function lockedEmpty(feature) {
  return '<div class="empty-state" style="text-align:left;padding:14px 8px;"><p style="margin:0 0 8px;"><strong>Handl Pro locks ' + esc(feature) + '.</strong></p><p style="margin:0 0 10px;">You are in Browse mode. Complete checkout on Account & Billing to unlock Sync & Run Pipeline, queues, Relay automation, and audit exports.</p><button type="button" class="btn btn-sm locked-account-btn">Open Account & Billing</button></div>';
}
document.addEventListener('click', (e) => {
  const b = e.target.closest('.locked-account-btn');
  if (b) showTab('account', navBtn('account'));
});
function lockedMsg(feature) {
  return 'Handl Pro locks ' + feature + '. You are in Browse mode — complete checkout on Account & Billing to unlock it.';
}
function intentEmpty(title, blurb, actions) {
  const btns = (actions || []).map(a =>
    `<button type="button" class="btn btn-sm ${a.primary ? '' : 'btn-ghost'}" data-action="${esc(a.action || '')}"${a.tab ? ' data-tab="' + esc(a.tab) + '"' : ''}>${esc(a.label)}</button>`
  ).join(' ');
  return `<div class="intent-empty empty-state">
    <h3>${esc(title)}</h3>
    <p style="margin:0;">${esc(blurb)}</p>
    <div class="intent-actions">${btns}</div>
  </div>`;
}
function healthChip(o) {
  const band = o.health_band || 'healthy';
  const score = (o.health_score == null ? '—' : o.health_score);
  const trend = o.health_trend || 'new';
  const arrow = trend === 'up' ? '↑' : trend === 'down' ? '↓' : trend === 'flat' ? '→' : '•';
  const factors = (o.health_factors || []).map(f =>
    `<li><strong>${esc(f.label)}</strong> ${f.delta ? (f.delta > 0 ? '+' : '') + esc(String(f.delta)) : ''} — ${esc(f.detail)}</li>`
  ).join('');
  return `<span class="health-chip ${esc(band)}" title="Health ${esc(String(score))} · ${esc(band)} · trend ${esc(trend)}">
    <span>Health ${esc(String(score))}</span><span>${arrow}</span>
  </span>${factors ? `<ul class="health-factors">${factors}</ul>` : ''}`;
}
function cueTags(cues) {
  return (cues || []).map(c =>
    `<span class="cue-tag ${esc(c.code)}" title="${esc(c.detail)}">${esc(c.label)}</span>`
  ).join(' ');
}
function renderChecklist(list) {
  const el = document.getElementById('checklistBody');
  const prog = document.getElementById('checklistProgress');
  if (!el) return;
  const steps = (list && list.steps) || [];
  const done = steps.filter(s => s.done).length;
  if (prog) prog.textContent = done + ' / ' + steps.length;
  el.innerHTML = steps.map((s, i) => `
    <div class="checklist-step ${s.done ? 'done' : ''}">
      <div class="checklist-num">${s.done ? '✓' : (i + 1)}</div>
      <div style="flex:1;">
        <strong style="font-size:13px;">${esc(s.title)}</strong>
        <div style="font-size:11px;color:var(--muted);">${esc(s.detail)}</div>
      </div>
      ${s.done ? '<span class="tag ok">Done</span>' : `<button class="btn btn-sm btn-ghost" data-action="${esc(s.cta_action || '')}">${esc(s.cta || 'Start')}</button>`}
    </div>`).join('') || '<p class="empty-state">Checklist unavailable.</p>';
}
function renderAgents(agents, actions) {
  const el = document.getElementById('agentsList');
  if (!el) return;
  const acts = actions || [];
  const scope = (window.__mission && window.__mission.scope) || 'write-with-approve';
  const liveAllowed = scope !== 'read-only';
  el.innerHTML = (agents || []).map(a => {
    const log = acts.filter(x => x.agent_id === a.id).slice(0, 5)
      .map(x => `<div>${esc((x.timestamp || '').slice(0, 16))} · <strong>${esc(x.action)}</strong>${x.detail ? ' · ' + esc(x.detail) : ''}</div>`).join('');
    const sim = !!a.dry_run;
    return `<div class="agent-card ${a.paused ? 'paused' : ''}">
      <div style="display:flex;justify-content:space-between;gap:8px;align-items:flex-start;flex-wrap:wrap;">
        <div style="min-width:180px;">
          <strong>${esc(a.name)}</strong>
          <span class="tag ${a.paused ? 'stall' : (sim ? '' : 'ok')}" style="margin-left:6px;">${esc(a.status)}</span>
          ${sim ? '<span class="tag" style="background:rgba(99,102,241,0.15);color:var(--accent);margin-left:4px;">Simulate</span>' : ''}
          <div style="font-size:11px;color:var(--muted);margin-top:2px;">${esc(a.job)} · writes via ${esc(a.writes_via)}</div>
          <div style="font-size:11px;color:var(--muted);">Last run: ${esc(a.last_run || 'never')}${a.last_summary ? ' · ' + esc(a.last_summary) : ''}</div>
        </div>
        <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;">
          <div style="display:flex;border:1px solid var(--border);border-radius:8px;overflow:hidden;">
            <button class="btn btn-sm ${sim ? '' : 'btn-ghost'}" style="border-radius:0;" title="Compute and log proposals without enqueueing or writing" data-action="agent-dry-run" data-id="${esc(a.id)}" data-dry="true">Simulate</button>
            <button class="btn btn-sm ${sim ? 'btn-ghost' : ''}" style="border-radius:0;" ${liveAllowed ? '' : 'disabled title="Raise agent scope from read-only to enable Live"'} data-action="agent-dry-run" data-id="${esc(a.id)}" data-dry="false">Live</button>
          </div>
          <button class="btn btn-sm btn-ghost" data-action="toggle-agent" data-id="${esc(a.id)}" data-pause="${a.paused ? 'false' : 'true'}">${a.paused ? 'Resume' : 'Pause'}</button>
        </div>
      </div>
      <div class="agent-log">${log || '<div>No actions yet.</div>'}</div>
    </div>`;
  }).join('');
}
async function setAgentDryRun(id, dryRun) {
  const res = await fetch('/agents/' + encodeURIComponent(id) + '/dry_run', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({dry_run: !!dryRun}),
  });
  const d = await readJson(res);
  if (!res.ok) { toast(friendlyError(d, 'Could not update agent mode.'), true); return; }
  toast(id + (dryRun ? ' is now Simulate (dry-run).' : ' is now Live.'), false);
  loadAgents(true);
}
function enrollFromPipeline(oppId) {
  const field = document.getElementById('seqOpp');
  if (field) field.value = oppId || '';
  showTab('mission', navBtn('mission'));
  const card = document.getElementById('missionSequences');
  if (card) card.scrollIntoView({behavior: 'smooth', block: 'center'});
  toast('Opportunity ' + (oppId || '') + ' ready to enroll — pick a cadence and press Enroll.', false);
}
async function enrollSecondChance(oppId) {
  if (!oppId) return;
  const res = await fetch('/second-chance/enroll', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({opportunity_id: oppId}),
  });
  const d = await readJson(res);
  if (!res.ok) { toast(friendlyError(d, 'Could not enroll in re-engage.'), true); return; }
  toast('Enrolled ' + oppId + ' in the second-chance re-engage cadence.', false);
  loadMission();
  loadQueue();
}
async function prepMe(oppId) {
  if (!oppId) return;
  const res = await fetch('/deals/' + encodeURIComponent(oppId) + '/brief');
  const d = await readJson(res);
  if (!res.ok) { toast(friendlyError(d, 'Could not build the brief.'), true); return; }
  const b = d.brief || {};
  const items = (b.open_items || []).map(i => '• ' + i.label + (i.detail ? ' — ' + i.detail : '')).join('\\n');
  const factors = ((b.health && b.health.factors) || []).map(f => '• ' + f.label + ' ' + (f.delta || 0) + ' — ' + f.detail).join('\\n');
  const text = [
    'Prep me — ' + (b.name || oppId),
    b.summary || '',
    '',
    'Health: ' + (b.health && b.health.score) + ' (' + (b.health && b.health.band) + ', trend ' + (b.health && b.health.trend) + ')',
    factors,
    '',
    'Next action: ' + ((b.next_action && b.next_action.action) || 'Review'),
    'Open items:',
    items || '• none',
    b.delivery ? ('\\n' + b.delivery) : '',
  ].join('\\n');
  toast('Brief ready for ' + (b.name || oppId) + '.', false);
  if (window.console) console.log(text);
  window.alert(text);
}
async function toggleDeliveryStep(oppId, step) {
  const res = await fetch('/delivery/step', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({opportunity_id: oppId, step: step}),
  });
  const d = await readJson(res);
  if (!res.ok) { toast(friendlyError(d, 'Could not update delivery step.'), true); return; }
  toast((d.progress && d.progress.label) || ('Updated ' + step + '.'), false);
  loadMission();
}
function openIntakeForm() {
  // Credentials never ride in the URL; the form posts with the app session
  // (or an embedded site token in the request body).
  window.open('/intake', '_blank', 'noopener');
}
async function loadSequences() {
  const res = await fetch('/sequences');
  const data = await readJson(res);
  if (!res.ok) return;
  const seqs = data.sequences || [];
  const enrs = data.enrollments || [];
  const steps = data.steps || [];
  const pick = document.getElementById('seqPick');
  if (pick) {
    pick.innerHTML = seqs.map(sq => `<option value="${esc(sq.id)}">${esc(sq.name)}${sq.stop_on_reply ? ' · stop-on-reply' : ''}</option>`).join('') || '<option value="">Welcome cadence</option>';
  }
  const el = document.getElementById('sequencesList');
  if (!el) return;
  el.innerHTML = seqs.length ? seqs.map(sq => {
    const enrolled = enrs.filter(e => e.sequence_id === sq.id);
    const stepSummary = (sq.steps || []).map(st => `${esc(st.kind)}+${esc(String(st.delay_days))}d`).join(' → ');
    return `<div class="row" style="align-items:flex-start;flex-direction:column;gap:6px;">
      <div style="display:flex;justify-content:space-between;width:100%;gap:8px;flex-wrap:wrap;">
        <strong style="font-size:13px;">${esc(sq.name)}</strong>
        <span class="tag ${sq.stop_on_reply ? 'ok' : ''}">${sq.stop_on_reply ? 'Stops on reply' : 'Runs to completion'}</span>
      </div>
      <div style="font-size:11px;color:var(--muted);">Steps: ${stepSummary || '—'}${sq.trigger_stage ? ' · triggers on stage ' + esc(sq.trigger_stage) : ''}</div>
      <div style="font-size:11px;color:var(--muted);">Enrolled: ${enrolled.length ? enrolled.map(e => esc(e.opportunity_id) + ' (' + esc(e.status) + ')').join(', ') : 'none yet'}</div>
    </div>`;
  }).join('') : '<p class="empty-state">No sequences yet. Enroll below to create the Welcome cadence automatically.</p>';
}
async function enrollSequence() {
  const opp = (document.getElementById('seqOpp') || {}).value || '';
  const email = (document.getElementById('seqEmail') || {}).value || '';
  const seqId = (document.getElementById('seqPick') || {}).value || '';
  if (!opp.trim()) { toast('Enter an Opportunity ID to enroll.', true); return; }
  let url, body;
  if (seqId) {
    url = '/sequences/' + encodeURIComponent(seqId) + '/enroll';
    body = {opportunity_id: opp.trim(), contact_email: email.trim(), trigger: 'manual'};
  } else {
    // no explicit sequence: create/ensure Welcome cadence via a default enroll on first use
    const listRes = await fetch('/sequences');
    const listData = await readJson(listRes);
    const welcome = (listData.sequences || []).find(x => x.name === 'Welcome cadence');
    if (!welcome) { toast('Create a sequence first.', true); return; }
    url = '/sequences/' + encodeURIComponent(welcome.id) + '/enroll';
    body = {opportunity_id: opp.trim(), contact_email: email.trim(), trigger: 'manual'};
  }
  const res = await fetch(url, {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(body),
  });
  const d = await readJson(res);
  if (!res.ok) { toast(friendlyError(d, 'Could not enroll.'), true); return; }
  const created = (d.created || []).length;
  toast('Enrolled ' + opp.trim() + (created ? ' — ' + created + ' step(s) queued.' : '.'), false);
  loadSequences();
  loadQueue();
}
async function advanceSequences() {
  const res = await fetch('/sequences/advance', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{}'});
  const d = await readJson(res);
  if (!res.ok) { toast(friendlyError(d, 'Could not run sequence steps.'), true); return; }
  toast((d.count || 0) + ' sequence step(s) sent to the Sign-Off Queue.', false);
  loadSequences();
  loadQueue();
}
async function loadChecklist() {
  const res = await fetch('/mission');
  const data = await readJson(res);
  if (!res.ok) return;
  renderChecklist(data.checklist);
}
async function loadAgents(withLog) {
  const res = await fetch('/agents');
  const data = await readJson(res);
  if (!res.ok) return;
  let actions = data.recent_actions || [];
  if (withLog) {
    const ares = await fetch('/agents/actions');
    const ad = await readJson(ares);
    if (ares.ok) actions = ad.actions || actions;
  }
  window.__agents = data.agents || [];
  renderAgents(data.agents || [], actions);
}
async function toggleAgent(id, pause) {
  const res = await fetch('/agents/' + encodeURIComponent(id) + '/pause', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({paused: !!pause}),
  });
  const d = await readJson(res);
  if (!res.ok) { toast(friendlyError(d, 'Could not update agent.'), true); return; }
  toast((pause ? 'Paused ' : 'Resumed ') + id + '.', false);
  loadAgents(true);
}
async function loadMission() {
  const res = await fetch('/mission');
  const data = await readJson(res);
  if (!res.ok) return;
  window.__mission = data;
  renderChecklist(data.checklist);
  const cold = data.cold_stalled || [];
  const coldEl = document.getElementById('coldStalledList');
  if (coldEl) {
    coldEl.innerHTML = cold.length ? cold.map(o => `
      <div class="row" style="flex-direction:column;align-items:stretch;gap:4px;">
        <div style="display:flex;justify-content:space-between;gap:8px;">
          <strong>${esc(o.name)}</strong>${healthChip(o)}
        </div>
        <div>${cueTags(o.cues)}${o.is_second_chance ? ' <span class="tag stall">Second chance</span>' : ''}${(o.delivery && o.delivery.label) ? ' <span class="tag ok">' + esc(o.delivery.label) + '</span>' : ''} <span style="font-size:11px;color:var(--muted);">${esc(o.stage)} · ${esc(String(o.days_in_stage))}d</span></div>
      </div>`).join('') : intentEmpty('Nothing going cold', 'When a deal stalls or cools off, it shows up here first.', [
        {label: 'Run pipeline sync', action: 'open-csv-input', primary: true},
        {label: 'Open Pipeline', action: 'show-tab', tab: 'pipeline'},
      ]);
  }
  const sc = data.second_chance || [];
  const scEl = document.getElementById('secondChanceList');
  if (scEl) {
    scEl.innerHTML = sc.length ? sc.map(o => `
      <div class="row" style="flex-direction:column;align-items:stretch;gap:4px;">
        <div style="display:flex;justify-content:space-between;gap:8px;">
          <strong>${esc(o.name)}</strong>
          <button class="btn btn-sm btn-ghost" data-action="enroll-second-chance" data-id="${esc(o.opportunity_id || '')}">Re-engage</button>
        </div>
        <div><span class="tag stall">Second chance</span> <span style="font-size:11px;color:var(--muted);">${esc(o.stage)} · ${esc(String(o.days_in_stage))}d · ${esc((o.second_chance && o.second_chance.reason) || '')}</span></div>
      </div>`).join('') : '<p class="empty-state">No second-chance leads right now. Dormant and unbooked intake leads show up here.</p>';
  }
  const board = data.delivery_board || [];
  const boardEl = document.getElementById('deliveryBoard');
  if (boardEl) {
    boardEl.innerHTML = board.length ? board.map(o => {
      const p = o.delivery || {};
      return `
      <div class="row" style="flex-direction:column;align-items:stretch;gap:4px;">
        <div style="display:flex;justify-content:space-between;gap:8px;">
          <strong>${esc(o.name)}</strong>
          <span class="tag ok">${esc(p.label || 'Delivery')}</span>
        </div>
        <div style="font-size:11px;color:var(--muted);">${esc(o.stage)} · <button class="btn btn-sm btn-ghost" data-action="prep-me" data-id="${esc(o.opportunity_id || '')}">Prep me</button></div>
      </div>`;
    }).join('') : '<p class="empty-state">Won deals open a delivery checklist here.</p>';
  }
  const acts = data.next_actions || [];
  const actEl = document.getElementById('nextActionsList');
  if (actEl) {
    actEl.innerHTML = acts.length ? acts.map(a => `
      <div class="row" style="flex-direction:column;align-items:stretch;gap:3px;">
        <strong style="font-size:12px;">${esc(a.action)}</strong>
        <div style="font-size:11px;color:var(--muted);">${esc(a.name)} · ${esc(a.agent)} · ${esc(a.why)}</div>
      </div>`).join('') : '<p class="empty-state">No queued moves. Run triage to generate next actions.</p>';
  }
  const rec = data.recent_approvals || [];
  const recEl = document.getElementById('recentApprovals');
  if (recEl) {
    recEl.innerHTML = rec.length ? rec.map(r => `
      <div class="row" style="gap:8px;">
        <div><strong style="font-size:12px;">${esc(r.action)}</strong> <span style="font-size:11px;color:var(--muted);">${esc(r.opportunity_id || r.item_id)} · ${esc(r.task_type || '')}</span></div>
        <span class="tag ${r.action.indexOf('REJECT') >= 0 ? 'stall' : 'ok'}">${esc(r.status || r.action)}</span>
      </div>`).join('') : '<p class="empty-state">No approvals yet. Review drafts in the Sign-Off Queue.</p>';
  }
  if (data.adoption) renderAdoption(data.adoption);
  if (data.whats_new) renderWhatsNew(data.whats_new);
  if (data.trial_active) {
    const tb = document.getElementById('trialBanner');
    const tt = document.getElementById('trialBannerText');
    if (tb && tt) {
      const days = data.trial_days_left;
      tt.textContent = days === 0 ? 'Trial ends today — subscribe to keep Handl Pro' : ('Trial ends in ' + days + ' day' + (days === 1 ? '' : 's') + ' · full Pro preview');
      tb.style.display = 'flex';
      tb.classList.remove('hidden');
    }
  }
}
function renderAdoption(ad) {
  const tag = document.getElementById('adoptionScoreTag');
  const bar = document.getElementById('adoptionScoreBar');
  const next = document.getElementById('adoptionNext');
  const stepsEl = document.getElementById('adoptionSteps');
  const score = ad.score || 0;
  if (tag) tag.textContent = score + ' / 100';
  if (bar) bar.style.width = score + '%';
  const na = ad.next_action;
  const primary = document.getElementById('missionPrimaryBody');
  if (primary) {
    primary.innerHTML = na && na.cta
      ? '<button type="button" class="btn" data-action="' + esc(String(na.cta_action || 'run-triage')) + '">' + esc(na.cta) + '</button>' +
        '<div style="margin-top:8px;font-size:12px;color:var(--muted);">' + esc(na.prescription || '') + '</div>'
      : '<button type="button" class="btn" data-action="run-triage">Sync & Run Pipeline</button>' +
        '<div style="margin-top:8px;font-size:12px;color:var(--muted);">Setup complete — keep the pipeline moving.</div>';
  }
  if (next) {
    next.innerHTML = na
      ? '<strong style="color:var(--text);">Next: ' + esc(na.prescription) + '</strong><div style="margin-top:4px;">' + esc(na.detail) + '</div>' +
        (na.cta ? '<button class="btn btn-sm" style="margin-top:8px;" data-action="' + esc(String(na.cta_action || '')) + '">' + esc(na.cta) + '</button>' : '')
      : '<strong style="color:var(--green);">Setup complete — Handl is fully wired.</strong>';
  }
  if (stepsEl) {
    stepsEl.innerHTML = (ad.steps || []).map((s, i) => `
      <div class="checklist-step ${s.done ? 'done' : ''}">
        <div class="checklist-num">${s.done ? '✓' : (i + 1)}</div>
        <div>
          <div style="font-size:12px;font-weight:600;">${esc(s.title)}</div>
          <div style="font-size:11px;color:var(--muted);">${esc(s.done ? s.detail : s.prescription)}</div>
        </div>
      </div>`).join('');
  }
}
function renderWhatsNew(wn) {
  const ver = document.getElementById('whatsNewVersion');
  const body = document.getElementById('whatsNewBody');
  if (ver) ver.textContent = 'v' + (wn.version || '');
  if (!body) return;
  const items = wn.items || [];
  body.innerHTML = items.map(it => `
    <div class="row" style="flex-direction:column;align-items:stretch;gap:2px;">
      <strong style="font-size:12px;">${esc(it.title)}</strong>
      <div style="font-size:11px;color:var(--muted);">${esc(it.detail)}</div>
    </div>`).join('') || '<p class="empty-state">No release notes yet.</p>';
}
async function loadCredits() {
  const res = await fetch('/account/credits');
  const d = await readJson(res);
  const bar = document.getElementById('creditMeterBar');
  const txt = document.getElementById('creditMeterText');
  const label = document.getElementById('aiCreditsLabel');
  const blurb = document.getElementById('aiCreditsBlurb');
  if (!res.ok) {
    if (txt) txt.textContent = 'Sign in to see credits';
    return;
  }
  const byok = (d.mode === 'byok') || (d.enforced === false) || (d.stub === true);
  if (byok) {
    if (label) label.textContent = 'Bring your own AI key';
    if (blurb) blurb.textContent = 'No platform AI pool here — connect your own model key in AI settings.';
    if (bar) bar.style.width = '100%';
    if (txt) txt.textContent = 'Bring your own AI key';
    window.__credits = d;
    return;
  }
  const total = d.total || 0, used = d.used || 0, remaining = d.remaining || 0;
  const pct = total ? Math.max(0, Math.min(100, Math.round((remaining / total) * 100))) : 0;
  if (bar) bar.style.width = pct + '%';
  if (label) label.textContent = 'Platform AI · credits enforced';
  if (blurb) blurb.textContent = 'Platform-key drafts and agent runs draw from this workspace pool.';
  if (txt) txt.textContent = remaining + ' / ' + total + ' credits remaining · ' + used + ' used';
  window.__credits = d;
}
async function loadSecurity() {
  const res = await fetch('/account/security');
  const d = await readJson(res);
  const panel = document.getElementById('securityPanel');
  if (!panel) return;
  if (!res.ok) {
    panel.textContent = friendlyError(d, 'Sign in as owner/manager to view security posture.');
    return;
  }
  const sso = d.sso || {};
  const tfa = d.two_factor || {};
  const methods = d.login_methods || [];
  const hasPw = !!d.has_password;
  const methodChips = methods.length
    ? methods.map((m) => {
        if (m.provider === 'password') return '<span class="tag ok">Password</span>';
        return '<span class="tag">' + esc(m.provider) + '</span> <button class="btn btn-ghost btn-sm" data-action="disconnect-login" data-provider="' + esc(m.provider) + '">Disconnect ' + esc(m.provider) + '</button>';
      }).join(' ')
    : '<span class="tag">none</span>';
  const needPassword = !hasPw;
  panel.innerHTML = `
    <div class="row"><div><strong>SSO (SAML/OIDC)</strong><br><span>${esc(sso.note || '')}</span></div>
      <span class="tag ${d.sso_required ? 'ok' : ''}">${d.sso_required ? 'Required flag ON' : 'Not required'}</span></div>
    <div class="row"><div><strong>Two-factor auth</strong><br><span>${esc(tfa.note || '')}</span></div>
      <span class="tag">${esc(tfa.status || 'not_implemented')}</span></div>
    <div class="row"><div><strong>Sign-in methods</strong><br><span>${needPassword ? 'No password set — set one before disconnecting your only OAuth method.' : 'Email/password plus any connected OAuth sign-in methods.'}</span>
      <div style="margin-top:6px;display:flex;gap:6px;flex-wrap:wrap;align-items:center;">${methodChips}</div>
      <div id="setPasswordRow" style="margin-top:8px;display:flex;gap:6px;flex-wrap:wrap;${needPassword ? '' : 'display:none;'}">
        <input id="newLoginPass" type="password" autocomplete="new-password" placeholder="New password (12+ chars)" style="background:#09090b;color:#fff;border:1px solid var(--border);border-radius:8px;padding:7px 10px;font-size:12px;min-width:180px;" />
        <button class="btn btn-sm" data-action="set-login-password">Set password</button>
      </div></div>
      <span class="tag">${hasPw ? 'Password on' : 'Password off'}</span></div>
    <div class="row"><div><strong>Sessions</strong><br><span>Active sessions: ${esc(String(d.active_sessions || 0))} · failed-login lockout ${esc(String(d.failed_login_lock_seconds || 900))}s after 5 failures · session TTL ${esc(String(d.session_ttl_days || 7))}d</span></div>
      <span class="tag ok">Controls live</span></div>
    <div class="row"><div><strong>Your role</strong><br><span>Visibility: rep and field-tech see own or unassigned deals; manager and owner see all.</span></div>
      <span class="tag">${esc(d.role || 'owner')}</span></div>`;
  const pwRow = document.getElementById('setPasswordRow');
  if (pwRow) pwRow.style.display = needPassword ? 'flex' : 'none';
}
async function logoutAllSessions() {
  const res = await fetch('/auth/logout_all', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{}'});
  const d = await readJson(res);
  if (!res.ok) { toast(friendlyError(d, 'Could not sign out sessions.'), true); return; }
  toast('Signed out ' + (d.revoked_sessions || 0) + ' session(s).', false);
}
async function loadFlags() {
  const res = await fetch('/account/flags');
  const d = await readJson(res);
  const panel = document.getElementById('flagsPanel');
  if (!panel) return;
  if (!res.ok) { panel.textContent = friendlyError(d, 'Sign in to see flags.'); return; }
  const flags = d.flags || [];
  panel.innerHTML = '<div style="display:flex;flex-wrap:wrap;gap:6px;">' +
    (flags.length ? flags.map(f => '<span class="tag ok">' + esc(f) + '</span>').join('') : '<span class="tag">none enabled</span>') +
    '</div><div style="margin-top:8px;">Known flags: ' + esc((d.known_flags || []).join(', ')) + '</div>';
  const input = document.getElementById('flagsInput');
  if (input && !input.value) input.value = (d.tenant_flags || []).join(', ');
}
async function saveFlags() {
  const input = document.getElementById('flagsInput');
  const raw = (input && input.value) || '';
  const res = await fetch('/account/flags', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({flags: raw.split(/[\\s,]+/).filter(Boolean).filter(Boolean)}),
  });
  const d = await readJson(res);
  if (!res.ok) { toast(friendlyError(d, 'Could not save flags.'), true); return; }
  toast('Feature flags saved.', false);
  loadFlags();
}
async function saveRole() {
  const sel = document.getElementById('roleSelect');
  const role = (sel && sel.value) || '';
  const res = await fetch('/account/role', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({role}),
  });
  const d = await readJson(res);
  if (!res.ok) { toast(friendlyError(d, 'Could not change role.'), true); return; }
  const tag = document.getElementById('roleTag');
  if (tag) tag.textContent = d.role || role;
  toast('Role set to ' + (d.role || role) + '.', false);
}
async function loadAgentScope() {
  const res = await fetch('/account/scope');
  const d = await readJson(res);
  const sel = document.getElementById('agentScopeSelect');
  const tag = document.getElementById('agentScopeTag');
  if (!res.ok) return;
  if (sel) sel.value = d.scope || 'write-with-approve';
  if (tag) tag.textContent = d.scope || '';
}
async function saveAgentScope() {
  const sel = document.getElementById('agentScopeSelect');
  if (!sel) return;
  const res = await fetch('/account/scope', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({scope: sel.value}),
  });
  const d = await readJson(res);
  if (!res.ok) { toast(friendlyError(d, 'Could not save scope.'), true); return; }
  const tag = document.getElementById('agentScopeTag');
  if (tag) tag.textContent = d.scope || sel.value;
  toast('Agent scope set to ' + (d.scope || sel.value) + '.', false);
}
async function showTrust() {
  const panel = document.getElementById('trustPanel');
  if (!panel) return;
  if (!panel.classList.contains('hidden')) { panel.classList.add('hidden'); return; }
  const res = await fetch('/trust');
  const d = await readJson(res);
  if (!res.ok) { toast('Trust center unavailable.', true); return; }
  const posture = Object.entries(d.posture || {}).map(([k, v]) => `<li><strong>${esc(k.replace(/_/g, ' '))}</strong>: ${esc(v)}</li>`).join('');
  const subs = (d.subprocessors || []).map(s => `<li>${esc(s.name)} — ${esc(s.purpose)}</li>`).join('');
  panel.innerHTML = `
    <div><strong style="color:var(--text);">${esc(d.name || 'Handl OS')}</strong> · trust center ${esc(d.trust_center_version || '')}</div>
    <ul style="margin:8px 0;padding-left:18px;">${posture}</ul>
    <div><strong style="color:var(--text);">AI privacy</strong>: ${esc((d.ai_privacy && d.ai_privacy.training) || '')}</div>
    <div style="margin-top:6px;"><strong style="color:var(--text);">Subprocessors</strong><ul style="margin:4px 0;padding-left:18px;">${subs}</ul></div>
    <div>Uptime: ${esc(d.uptime_target || '')} · Contact: ${esc(d.security_contact || '')}</div>`;
  panel.classList.remove('hidden');
}
function startSamplePipeline() {
  const sample = [
    'Opportunity ID,Opportunity Name,Stage,Days in Stage,Track C,Open Cases',
    'OPP-101,Sample Solar Home,Stage 4,18,,0',
    'OPP-102,Sample Roofing Job,Stage 3,5,Missing Electric Bill,1',
    'OPP-103,Sample Battery Deal,Stage 2,3,,0'
  ].join(String.fromCharCode(10));
  const box = document.getElementById('csvInputBox');
  document.getElementById('csvInput').classList.remove('hidden');
  if (box) box.value = sample;
  toast('Loaded a sample pipeline. Click Sync & Run Pipeline.', false);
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
function navBtn(tab) {
  return document.querySelector('.nav-btn[data-tab="' + tab + '"]') || document.querySelector('.nav-btn');
}
function showTab(tab, el) {
  const adminOk = window.__signedIn === true && window.__isAdmin === true;
  if (tab === 'owner' && !adminOk) {
    tab = 'movement';
    el = navBtn('movement');
  }
  document.querySelectorAll('.nav-btn').forEach(b => b.classList.remove('active'));
  if (el) el.classList.add('active');
  const asideEl = document.querySelector('aside');
  if (asideEl) asideEl.classList.remove('open');
  ['movement', 'mission', 'queue', 'inbox', 'relay', 'pipeline', 'miner', 'voice', 'intake', 'plugins', 'audit', 'account', 'owner'].forEach(t => {
    const pane = document.getElementById('tab-' + t);
    if (pane) pane.classList.toggle('hidden', tab !== t);
  });
  if (tab === 'movement') loadMovement();
  if (tab === 'audit') loadAudit();
  if (tab === 'inbox') loadMailbox();
  if (tab === 'pipeline') loadPipelineRows();
  if (tab === 'intake') { loadIntake(); loadStyle(); }
  if (tab === 'owner') loadInAppTenants();
  if (tab === 'mission') { loadMovementStrip(); loadMission(); loadAgents(true); loadSequences(); loadStalePresets(); }
  if (tab === 'account') { loadAgentScope(); loadCredits(); loadSecurity(); loadFlags(); }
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
  window.__missionTriage = data;
  document.getElementById('kTotal').textContent = data.total_opportunities;
  document.getElementById('kDoFirst').textContent = data.do_first_count;
  document.getElementById('oppList').innerHTML = doFirst.length ? doFirst.map(o => `
    <div class="row" style="flex-direction:column;align-items:stretch;gap:6px;">
      <div style="display:flex;justify-content:space-between;gap:8px;cursor:pointer;" title="Click to inspect ${esc(o.opportunity_id)} in Pipeline" data-action="show-tab" data-tab="pipeline">
        <div><strong>${esc(o.name)}</strong> <span style="font-size:11px;color:var(--accent);text-decoration:underline;">${esc(o.opportunity_id)}</span> <span style="font-size:11px;color:var(--muted);">· ${esc(o.stage)}</span></div>
        ${healthChip(o)}
      </div>
      <div>${cueTags(o.cues)}${(o.reasons || []).map(r => `<span class="tag ${String(r).includes('stalled')?'stall':''}">${esc(r)}</span>`).join(' ')}</div>
      <div style="font-size:11px;color:var(--muted);">Next: ${esc((o.next_action && o.next_action.action) || 'Review')}</div>
    </div>`).join('') : intentEmpty('Your do-first queue is clear', 'Import a Salesforce CSV, capture a lead from the intake form, or run the sample pipeline to surface Stage-4 stalls, Track C gaps, and open cases.', [
      {label: 'Load sample pipeline', action: 'sample-pipeline', primary: true},
      {label: 'Open intake form', action: 'open-intake-form'},
      {label: 'Open CSV box', action: 'open-csv-input'},
      {label: 'Connect live sync', action: 'show-tab', tab: 'plugins'},
    ]);
  document.getElementById('fullPipelineTable').innerHTML = doFirst.length ? doFirst.map(o => `
    <tr title="Hover Info: ${esc(o.name)} (${esc(o.opportunity_id)}) | ${esc(o.stage)} | ${esc((o.reasons || []).join(', '))}">
      <td><strong>${esc(o.name)}</strong> (${esc(o.opportunity_id)})<div style="margin-top:4px;">${healthChip(o)}</div></td>
      <td>${esc(o.stage)}</td>
      <td>${cueTags(o.cues)}${(o.reasons || []).map(r => `<span class="tag ${String(r).includes('stalled')?'stall':''}">${esc(r)}</span>`).join(' ')}<div style="margin-top:6px;"><button class="btn btn-sm btn-ghost" data-action="enroll-from-pipeline" data-id="${esc(o.opportunity_id || '')}">Enroll in cadence</button></div></td>
    </tr>`).join('') : '<tr><td colspan="3">' + intentEmpty('No pipeline yet', 'Run Sync & Run Pipeline, or load a sample, to populate stages with health chips.', [
      {label: 'Load sample pipeline', action: 'sample-pipeline', primary: true},
      {label: 'Back to Mission', action: 'show-tab', tab: 'mission'},
    ]) + '</td></tr>';
  document.getElementById('voiceOpp').innerHTML = doFirst.map(o => `<option value="${esc(o.opportunity_id)}">${esc(o.opportunity_id)} · ${esc(o.name)}</option>`).join('') || '<option value="">No synced appointments</option>';
  toast(`Triaged ${data.total_opportunities} rows. ${data.do_first_count} need attention today.`, false);
  loadQueue();
  loadMission();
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
let __stalePresets = [];
let __staleReport = null;
function staleSetTag(text, cls) {
  const el = document.getElementById('staleStateTag');
  if (!el) return;
  el.textContent = text;
  el.className = 'tag ' + (cls || '');
}
function staleSetLocked(locked) {
  const lockEl = document.getElementById('staleLocked');
  const controls = document.getElementById('staleControls');
  if (!lockEl || !controls) return;
  // Browse stays available on the free tier: presets, CSV fields and any
  // previously generated report remain visible; generate/export are Pro.
  controls.classList.remove('hidden');
  if (locked) {
    lockEl.classList.remove('hidden');
    lockEl.innerHTML = lockedEmpty('Stale pipeline report generate & export');
    staleSetTag('Browse · Pro to run', 'stall');
  } else {
    lockEl.classList.add('hidden');
    lockEl.innerHTML = '';
  }
  document.querySelectorAll('#staleControls .stale-pro-action').forEach(b => { b.disabled = !!locked; });
}
function staleValue(id) {
  const el = document.getElementById(id);
  return el ? String(el.value || '').trim() : '';
}
function staleRelayCsv() {
  return staleValue('staleCsv');
}
function staleSetValue(id, value) {
  const el = document.getElementById(id);
  if (el) el.value = value == null ? '' : String(value);
}
function staleSplitList(value) {
  return String(value || '').split(/[\\n,;]+/).map(x => x.trim()).filter(Boolean);
}
function staleFillFilters(filters) {
  const f = filters || {};
  if (f.stages) staleSetValue('staleStages', (f.stages || []).join(', '));
  if (f.stale_days != null) staleSetValue('staleDays', f.stale_days);
  if (f.created_on_or_after !== undefined) staleSetValue('staleAfter', f.created_on_or_after || '');
  if (f.states) staleSetValue('staleStates', (f.states || []).join(', '));
  if (f.owners) staleSetValue('staleOwners', (f.owners || []).join(String.fromCharCode(10)));
  if (f.exclude_owners) staleSetValue('staleExclude', (f.exclude_owners || []).join(String.fromCharCode(10)));
  if (f.as_of) staleSetValue('staleAsOf', f.as_of);
}
function staleFiltersFromForm() {
  return {
    stages: staleSplitList(staleValue('staleStages')),
    stale_days: Number(staleValue('staleDays')) || 90,
    created_on_or_after: staleValue('staleAfter'),
    states: staleSplitList(staleValue('staleStates')),
    owners: staleValue('staleOwners'),
    exclude_owners: staleValue('staleExclude'),
    open_only: true,
    include_blank_activity: true,
    as_of: staleValue('staleAsOf')
  };
}
async function loadStalePresets() {
  try {
    const res = await fetch('/stale-pipeline/presets');
    const data = await readJson(res);
    if (!res.ok) {
      if (res.status === 401) return;
      staleSetTag('Unavailable', 'stall');
      return;
    }
    __stalePresets = data.presets || [];
    const locked = !!data.locked || isPaywalled(res, data);
    staleSetLocked(locked);
    const sel = document.getElementById('stalePreset');
    if (sel) {
      sel.innerHTML = __stalePresets.map(p => `<option value="${esc(p.id)}">${esc(p.name)}</option>`).join('');
      if (__stalePresets.length && !window.__stalePresetPicked) {
        sel.value = __stalePresets[0].id;
        staleFillFilters(__stalePresets[0].filters || {});
        window.__stalePresetPicked = true;
      }
    }
    if (!locked) staleSetTag('Idle', '');
  } catch (e) {
    staleSetTag('Unavailable', 'stall');
  }
}
function applyStalePreset(id) {
  const preset = (__stalePresets || []).find(p => p.id === id);
  if (!preset) return;
  staleFillFilters(preset.filters || {});
  window.__stalePresetPicked = true;
  staleSetTag('Preset loaded', 'ok');
  toast('Loaded preset: ' + preset.name, false);
}
function readStaleCsv(input) {
  const file = input && input.files && input.files[0];
  if (!file) return;
  const reader = new FileReader();
  reader.onload = () => {
    staleSetValue('staleCsv', reader.result);
    toast('Loaded ' + file.name + '. Generate the stale report when ready.', false);
  };
  reader.readAsText(file);
}
function readStaleContactsCsv(input) {
  const file = input && input.files && input.files[0];
  if (!file) return;
  const reader = new FileReader();
  reader.onload = () => {
    staleSetValue('staleContactsCsv', reader.result);
    toast('Loaded Contact Roles CSV ' + file.name + '. Primary = True wins.', false);
  };
  reader.readAsText(file);
}
function staleFlagTags(flags) {
  return (flags || []).map(f => {
    const cls = (f === 'merged_duplicate' || f === 'phone_from_opportunity') ? 'ok' : (f.indexOf('missing') === 0 || f === 'address_out_of_state' || f === 'placeholder_email' ? 'stall' : '');
    return `<span class="tag ${cls}">${esc(f)}</span>`;
  }).join(' ');
}
function staleRowTable(rows, emptyTitle, emptyBlurb) {
  if (!rows || !rows.length) {
    return `<p class="empty-state">${esc(emptyTitle)} ${esc(emptyBlurb || '')}</p>`;
  }
  const shown = rows.slice(0, 50);
  const more = rows.length > shown.length ? `<p style="font-size:11px;color:var(--muted);">Showing first ${shown.length} of ${rows.length}. Exports include every row.</p>` : '';
  return `<div class="table-wrap"><table>
    <thead><tr>
      <th style="text-align:left;">Owner</th><th style="text-align:left;">Opportunity</th><th style="text-align:left;">Stage</th>
      <th style="text-align:left;">Last activity</th><th style="text-align:left;">Contact</th><th style="text-align:left;">Contact Phone</th>
      <th style="text-align:left;">Email</th><th style="text-align:left;">Flags</th>
    </tr></thead>
    <tbody>${shown.map(r => `<tr>
      <td>${esc(r.owner || '')}</td>
      <td><strong>${esc(r.name || '')}</strong><div style="font-size:10px;color:var(--muted);">${esc(r.opportunity_id || '')} · ${esc(r.state || '')}</div></td>
      <td>${esc(r.stage || '')}</td>
      <td>${esc(r.last_activity || 'blank activity')}${r.days_stale != null ? `<div style="font-size:10px;color:var(--muted);">${esc(String(r.days_stale))}d stale</div>` : ''}</td>
      <td>${esc(r.contact_name || '—')}</td>
      <td>${r.phone_source === 'opportunity' ? '—<div style="font-size:10px;color:var(--muted);">opp main: ' + esc(r.contact_phone || '') + ' (not contact)</div>' : esc(r.contact_phone || '—')}</td>
      <td>${esc(r.contact_email || '—')}</td>
      <td>${staleFlagTags(r.flags)}</td>
    </tr>`).join('')}</tbody>
  </table></div>${more}`;
}
function renderStaleReport(data) {
  const s = data.summary || {};
  const filters = data.filters || {};
  const warnings = data.warnings || [];
  const voice = data.voice_changes || [];
  const summaryEl = document.getElementById('staleSummary');
  if (summaryEl) {
    summaryEl.innerHTML = `<div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;margin-bottom:8px;">
      <span class="tag ok">${esc(String(s.stale_count || 0))} stale</span>
      <span class="tag ${Number(s.blank_activity_count || 0) ? 'stall' : ''}">${esc(String(s.blank_activity_count || 0))} blank activity</span>
      <span class="tag">${esc(String(s.reps || 0))} rep(s)</span>
      <span class="tag">${esc(String(s.duplicates_merged || 0))} duplicate(s) merged</span>
      <span class="tag ok">Read-only · 0 CRM writes</span>
    </div>
    <p style="font-size:11px;color:var(--muted);margin:0 0 6px;">As of ${esc(data.as_of || '')} · stale cutoff ${esc(data.stale_cutoff || '')} · Last Activity on or before cutoff qualifies. Last Modified is ignored.</p>
    <p style="font-size:11px;color:var(--muted);margin:0;">Stages: ${esc((filters.stages || []).join(', '))} · States: ${esc((filters.states || []).join('/'))} · Owners: ${esc((filters.owners || []).length ? (filters.owners || []).join(', ') : 'all')} · Excluded: ${esc((filters.exclude_owners || []).length ? (filters.exclude_owners || []).join(', ') : 'none')}</p>
    ${voice.length ? `<div style="margin-top:6px;">${voice.map(v => `<span class="tag ok">${esc(v)}</span>`).join(' ')}</div>` : ''}
    ${warnings.length ? `<ul style="margin:8px 0 0;padding-left:18px;font-size:11px;color:var(--muted);">${warnings.map(w => `<li>${esc(w)}</li>`).join('')}</ul>` : ''}`;
  }
  const repsEl = document.getElementById('staleReps');
  if (repsEl) {
    const reps = data.per_rep || [];
    repsEl.innerHTML = reps.length ? `<div class="table-wrap"><table>
      <thead><tr><th style="text-align:left;">Rep</th><th style="text-align:left;">Stale</th><th style="text-align:left;">Blank</th><th style="text-align:left;">Total</th><th style="text-align:left;">Oldest activity</th><th style="text-align:left;">Roster</th><th style="text-align:left;">Export</th></tr></thead>
      <tbody>${reps.map(r => `<tr>
        <td>${esc(r.owner || '')}</td><td>${esc(String(r.stale_count || 0))}</td><td>${esc(String(r.blank_count || 0))}</td>
        <td>${esc(String(r.total || 0))}</td><td>${esc(r.oldest_last_activity || 'blank')}</td>
        <td><button type="button" class="btn btn-sm btn-ghost stale-roster" data-mode="only" data-owner="${esc(r.owner || '')}">Only</button> <button type="button" class="btn btn-sm btn-ghost stale-roster" data-mode="exclude" data-owner="${esc(r.owner || '')}">Exclude</button></td>
        <td><button type="button" class="btn btn-sm btn-ghost stale-export stale-pro-action" data-format="xlsx" data-rep="${esc(r.owner || '')}">.xlsx</button> <button type="button" class="btn btn-sm btn-ghost stale-export stale-pro-action" data-format="pdf" data-rep="${esc(r.owner || '')}">PDF</button></td>
      </tr>`).join('')}</tbody>
    </table></div>` : '<p class="empty-state">No rep rows for these filters.</p>';
  }
  const rowsEl = document.getElementById('staleRows');
  if (rowsEl) rowsEl.innerHTML = `<div style="font-size:12px;font-weight:600;margin:4px 0 6px;">Stale opportunities — owner, then oldest Last Activity</div>` + staleRowTable(data.rows || [], 'No stale opportunities.', 'Either the filters exclude them or Last Activity is inside the threshold.');
  const blankEl = document.getElementById('staleBlank');
  if (blankEl) blankEl.innerHTML = `<div style="font-size:12px;font-weight:600;margin:4px 0 6px;">Blank Last Activity — second pass, kept separate</div>` + staleRowTable(data.blank_activity || [], 'No blank-activity rows.', 'Rows with a blank Last Activity appear here, never mixed into the stale list.');
  const repSel = document.getElementById('staleExportRep');
  if (repSel) {
    repSel.innerHTML = '<option value="">All reps</option>' + (data.per_rep || []).map(r => `<option value="${esc(r.owner || '')}">${esc(r.owner || '')}</option>`).join('');
  }
}
async function generateStaleReport(utterance) {
  if (requirePaywall()) return;
  const csv = staleValue('staleCsv');
  if (!csv) {
    toast('Paste or upload a Salesforce opportunity CSV with a Last Activity column first.', true);
    const box = document.getElementById('staleCsv');
    if (box) box.focus();
    return;
  }
  const body = { csv: csv, contacts_csv: staleValue('staleContactsCsv'), filters: staleFiltersFromForm() };
  if (utterance !== undefined && String(utterance || '').trim()) body.utterance = String(utterance).trim();
  staleSetTag('Generating…', '');
  const summaryEl = document.getElementById('staleSummary');
  if (summaryEl) summaryEl.innerHTML = '<p class="empty-state">Filtering open opportunities, measuring Last Activity, and joining primary contacts…</p>';
  try {
    const res = await fetch('/stale-pipeline/report', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body) });
    const data = await readJson(res);
    if (!res.ok) {
      if (res.status === 402 || data.error === 'free_tier_limited') {
        staleSetLocked(true);
        toast(lockedMsg('Stale pipeline report'), true);
        return;
      }
      staleSetTag('Needs attention', 'stall');
      if (summaryEl) summaryEl.innerHTML = `<p class="empty-state">${esc(friendlyError(data, 'Could not generate the stale report.'))}</p>`;
      toast(friendlyError(data, 'Could not generate the stale report.'), true);
      return;
    }
    __staleReport = data;
    renderStaleReport(data);
    staleSetLocked(false);
    staleSetTag('Ready', 'ok');
    toast('Stale report ready in ' + (data.read_only ? 'read-only' : '') + ' mode. Nothing written to the CRM.', false);
  } catch (e) {
    staleSetTag('Needs attention', 'stall');
    if (summaryEl) summaryEl.innerHTML = '<p class="empty-state">Network error while generating the report. Try again.</p>';
    toast('Network error while generating the stale report.', true);
  }
}
function applyStaleVoice() {
  const cmd = staleValue('staleVoice');
  if (!cmd) { toast('Type a Relay command like “add stage 3” or “exclude Dana Manager”.', true); return; }
  generateStaleReport(cmd);
}
async function exportStale(fmt, rep) {
  if (requirePaywall()) return;
  if (!__staleReport) {
    toast('Generate the stale report before exporting.', true);
    return;
  }
  const chosen = rep !== undefined && rep !== null && rep !== '' ? rep : ((document.getElementById('staleExportRep') || {}).value || '');
  const res = await fetch('/stale-pipeline/export?format=' + encodeURIComponent(fmt) + '&rep=' + encodeURIComponent(chosen));
  if (!res.ok) {
    const data = await readJson(res);
    if (res.status === 402 || data.error === 'free_tier_limited') { staleSetLocked(true); toast(lockedMsg('Stale pipeline export'), true); return; }
    toast(friendlyError(data, 'Could not export the stale report.'), true);
    return;
  }
  const blob = await res.blob();
  const cd = res.headers.get('Content-Disposition') || '';
  const match = cd.match(/filename="([^"]+)"/);
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = match ? match[1] : ('handl-stale-pipeline.' + fmt);
  a.click();
  URL.revokeObjectURL(a.href);
  toast('Downloaded read-only ' + fmt.toUpperCase() + ' export.', false);
}
async function handoffStaleReport() {
  if (requirePaywall()) return;
  if (!__staleReport) {
    toast('Generate the stale report before handing it to outreach.', true);
    return;
  }
  const rep = (document.getElementById('staleExportRep') || {}).value || '';
  const res = await fetch('/stale-pipeline/handoff', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ rep: rep, include_blank_activity: true })
  });
  const data = await readJson(res);
  if (!res.ok) {
    if (res.status === 402 || data.error === 'free_tier_limited') { staleSetLocked(true); toast(lockedMsg('Stale pipeline handoff'), true); return; }
    toast(friendlyError(data, 'Could not hand off the stale list.'), true);
    return;
  }
  staleSetTag('Drafts queued', 'ok');
  toast('Drafted ' + data.drafted + ' message(s) for sign-off. Nothing was sent.', false);
  loadSequences();
}
async function saveStalePreset() {
  if (requirePaywall()) return;
  const name = staleValue('stalePresetName');
  if (!name) { toast('Name the preset first.', true); return; }
  const res = await fetch('/stale-pipeline/presets', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ name: name, filters: staleFiltersFromForm() })
  });
  const data = await readJson(res);
  if (!res.ok) {
    if (res.status === 402 || data.error === 'free_tier_limited') { staleSetLocked(true); toast(lockedMsg('Saved filter presets'), true); return; }
    toast(friendlyError(data, 'Could not save the preset.'), true);
    return;
  }
  toast('Saved preset: ' + ((data.preset && data.preset.name) || name), false);
  staleSetValue('stalePresetName', '');
  await loadStalePresets();
  const sel = document.getElementById('stalePreset');
  if (sel && data.preset) sel.value = data.preset.id;
}
async function deleteStalePreset() {
  if (requirePaywall()) return;
  const sel = document.getElementById('stalePreset');
  const preset = (__stalePresets || []).find(p => p.id === (sel ? sel.value : ''));
  if (!preset) { toast('Pick a saved preset first.', true); return; }
  if (preset.builtin) { toast('Built-in presets cannot be deleted.', true); return; }
  const res = await fetch('/stale-pipeline/presets/delete', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ id: preset.id })
  });
  const data = await readJson(res);
  if (!res.ok) {
    if (res.status === 402 || data.error === 'free_tier_limited') { staleSetLocked(true); toast(lockedMsg('Saved filter presets'), true); return; }
    toast(friendlyError(data, 'Could not delete the preset.'), true);
    return;
  }
  toast('Deleted preset: ' + preset.name, false);
  await loadStalePresets();
}
function stalePickOwner(owner, mode) {
  if (!owner) return;
  const fieldId = mode === 'exclude' ? 'staleExclude' : 'staleOwners';
  const list = staleSplitList(staleValue(fieldId));
  if (!list.some(name => name.toLowerCase() === owner.toLowerCase())) list.push(owner);
  staleSetValue(fieldId, list.join(String.fromCharCode(10)));
  staleSetTag('Roster updated', 'ok');
  toast((mode === 'exclude' ? 'Excluded ' : 'Added to roster: ') + owner + '. Generate to apply.', false);
}
document.addEventListener('click', (e) => {
  const rosterBtn = e.target.closest('.stale-roster');
  if (rosterBtn) {
    stalePickOwner(rosterBtn.dataset.owner || '', rosterBtn.dataset.mode || 'only');
    return;
  }
  const btn = e.target.closest('.stale-export');
  if (!btn) return;
  exportStale(btn.dataset.format || 'xlsx', btn.dataset.rep || '');
});
document.addEventListener('change', (e) => {
  if (e.target && e.target.id === 'stalePreset') applyStalePreset(e.target.value);
});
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
function mvEsc(s) { return esc(s == null ? '' : String(s)); }
function mvTag(state) {
  const st = state || 'gated';
  const cls = st === 'auto' ? 'auto' : (st === 'needs-you' ? 'needs-you' : (st === 'human_approved' ? 'human' : 'gated'));
  return '<span class="mv-tag ' + cls + '">' + mvEsc(st) + '</span>';
}
function mvRevLine(item) {
  if (item && item.reversible) {
    return '<div class="mv-rev-line is-rev">Reversible until provider handoff</div>';
  }
  if (item && item.reversibility === 'handed_off') {
    return '<div class="mv-rev-line is-handed">Handed off · not reversible</div>';
  }
  return '<div class="mv-rev-line is-handed">' + mvEsc((item && item.reversibility) || 'not reversible') + '</div>';
}
function mvMetaLine(it) {
  const bits = [];
  if (it.agent_id) bits.push(mvEsc(it.agent_id));
  if (it.process) bits.push(mvEsc(it.process));
  if (it.stage) bits.push(mvEsc(it.stage));
  return '<div class="mv-meta">' + bits.join('<span class="mv-dot" aria-hidden="true">·</span>') + '</div>';
}
function mvCard(it) {
  const rec = it.recommended_action || '';
  const recId = it.recommended_action_id || '';
  const canApprove = recId && recId.indexOf('approve:') === 0;
  const isPf = recId.indexOf('pf_review:') === 0 || recId.indexOf('pf_gap:') === 0;
  const isNeeds = it.authority_state === 'needs-you';
  const streamLabel = it.stream_label || it.stream || '';
  return '<article class="mv-card' + (isNeeds ? ' mv-card--needs' : '') + '" data-mv-id="' + mvEsc(it.id) + '" data-mv-state="' + mvEsc(it.authority_state || '') + '">' +
    '<div class="mv-card-top"><div class="mv-title">' + mvEsc(it.title) + '</div>' + mvTag(it.authority_state) + '</div>' +
    (it.subtitle ? '<div class="mv-sub">' + mvEsc(it.subtitle) + '</div>' : '') +
    mvMetaLine(it) +
    (streamLabel ? '<div class="mv-meta"><span class="mv-tag">' + mvEsc(streamLabel) + '</span></div>' : '') +
    mvRevLine(it) +
    (rec ? '<div class="mv-rec"><div class="mv-rec-text">' + mvEsc(rec) + '</div>' +
      (canApprove ? '<button type="button" class="btn btn-sm btn-green mv-act" data-act="approve" data-id="' + mvEsc(recId) + '" aria-label="Approve ' + mvEsc(rec) + '">Approve</button>' : '') +
      (canApprove ? '<button type="button" class="btn btn-sm btn-ghost mv-act" data-act="edit" data-id="' + mvEsc(recId) + '" aria-label="Edit draft in Sign-Off Queue">Edit</button>' : '') +
      (isPf ? '<button type="button" class="btn btn-sm btn-green mv-act" data-act="pf_review" data-id="' + mvEsc(recId) + '" aria-label="Review email draft">Review email</button>' : '') +
      '</div>' : '') +
  '</article>';
}
function mvSendAuthLabel(enabled) {
  // Honest chip text: templates-only policy auto-send when ON; one-push when OFF.
  return enabled ? 'Send authority ON · templates-only auto-send' : 'Send authority OFF · one-push send';
}
function mvDigestRow(row) {
  const rec = row.recommended_action || '';
  const link = row.deep_link || {};
  const canApprove = (row.recommended_action_id || '').indexOf('approve:') === 0;
  const isPf = (row.recommended_action_id || '').indexOf('pf_review:') === 0 || (row.recommended_action_id || '').indexOf('pf_gap:') === 0;
  const typeLabel = row.type_label || row.type || '';
  return '<article class="mv-card mv-card--needs" data-mv-id="' + mvEsc(row.id) + '" data-mv-state="needs-you">' +
    '<div class="mv-card-top"><div class="mv-title">' + mvEsc(row.title) + '</div>' + mvTag(row.authority_state || 'needs-you') + '</div>' +
    (row.subtitle ? '<div class="mv-sub">' + mvEsc(row.subtitle) + '</div>' : '') +
    '<div class="mv-meta"><span class="mv-tag">' + mvEsc(typeLabel) + '</span>' +
      (link.tab ? '<span class="mv-tag">' + mvEsc(link.tab) + '</span>' : '') + '</div>' +
    mvRevLine(row) +
    (rec ? '<div class="mv-rec"><div class="mv-rec-text">' + mvEsc(rec) + '</div>' +
      (canApprove ? '<button type="button" class="btn btn-sm btn-green mv-act" data-act="approve" data-id="' + mvEsc(row.recommended_action_id) + '" aria-label="Approve ' + mvEsc(rec) + '">Approve</button>' : '') +
      (isPf ? '<button type="button" class="btn btn-sm btn-green mv-act" data-act="pf_review" data-id="' + mvEsc(row.recommended_action_id) + '" aria-label="Review email draft">Review email</button>' : '') +
      '<button type="button" class="btn btn-sm btn-ghost mv-veto" data-veto="snooze" data-item="' + mvEsc(row.id) + '" aria-label="Snooze digest item">Snooze</button>' +
      '<button type="button" class="btn btn-sm btn-ghost mv-veto" data-veto="dismiss" data-item="' + mvEsc(row.id) + '" aria-label="Dismiss digest item">Dismiss</button>' +
      '</div>' : '') +
  '</article>';
}
function mvDigestHtml(d) {
  const counts = d.counts || {};
  const types = d.type_order || Object.keys(counts);
  const chips = types.map(function (k) {
    if (k === 'total') return '';
    const n = counts[k] || 0;
    const label = (d.type_labels && d.type_labels[k]) || k;
    return '<span class="mv-chip"><strong>' + n + '</strong> ' + mvEsc(label) + '</span>';
  }).join('');
  const items = d.items || [];
  const body = items.length
    ? items.map(mvDigestRow).join('')
    : '<p class="mv-empty">Nothing in the prompt lane. Streams keep moving.</p>';
  const totals = d.totals || {};
  return '<div class="mv-hero" aria-label="Digest counts">' + chips +
    '<span class="mv-chip needs"><strong>' + (totals.prompt_lane || 0) + '</strong> prompt lane</span>' +
    '<span class="mv-chip"><strong>' + (totals.vetoed || 0) + '</strong> vetoed</span>' +
    '</div>' +
    '<p class="mv-empty" style="margin:8px 0;">' + mvEsc(d.counts_note || '') + '</p>' +
    body;
}
function setExceptionToggle(on) {
  const btn = document.getElementById('mvExceptionToggle');
  if (!btn) return;
  btn.textContent = 'Exception-only: ' + (on ? 'on' : 'off');
  btn.setAttribute('aria-pressed', on ? 'true' : 'false');
}
async function toggleExceptionOnly() {
  const cur = (window.__movement && window.__movement.exception_only) ? true : false;
  try {
    const res = await fetch('/digest/mode', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ exception_only: !cur })
    });
    const data = await readJson(res);
    if (!res.ok) { toast(friendlyError(data, 'Could not change exception-only mode.'), true); return; }
    toast(data.exception_only ? 'Exception-only digest on.' : 'Exception-only digest off.', false);
    window.__movement = data.movement || window.__movement;
    loadMovement();
  } catch (e) {
    toast('Could not change exception-only mode.', true);
  }
}
async function digestVeto(item_id, action) {
  try {
    const res = await fetch('/digest/veto', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ item_id: item_id, action: action })
    });
    const data = await readJson(res);
    if (!res.ok) { toast(friendlyError(data, 'Could not apply that veto.'), true); return; }
    toast(action === 'snooze' ? 'Snoozed out of the prompt lane. Nothing was sent.' : 'Dismissed from the prompt lane. Nothing was sent.', false);
    if (data.movement) window.__movement = data.movement;
    loadMovement();
  } catch (e) {
    toast('Could not apply that veto.', true);
  }
}
async function loadMovement() {
  try {
    const res = await fetch('/movement');
    const data = await readJson(res);
    if (!res.ok) { toast(friendlyError(data, 'Could not load movement.'), true); return; }
    window.__movement = data;
    const total = (data.summary && data.summary.total) || (data.items || []).length;
    const needs = (data.summary && data.summary.needs_you) || (data.needs_you || []).length;
    const moving = (data.summary && typeof data.summary.moving === 'number')
      ? data.summary.moving
      : (data.moving || []).length;
    let auto = 0, gated = 0, human = 0;
    (data.items || []).forEach(i => {
      if (i.authority_state === 'auto') auto++;
      else if (i.authority_state === 'gated') gated++;
      else if (i.authority_state === 'human_approved') human++;
    });
    const set = (id, v) => { const el = document.getElementById(id); if (el) el.textContent = String(v); };
    set('mvMoving', moving); set('mvNeeds', needs); set('mvAuto', auto); set('mvGated', gated); set('mvHuman', human);
    const sa = document.getElementById('mvSendAuth');
    if (sa) sa.textContent = mvSendAuthLabel(Boolean(data.summary && data.summary.send_authority_enabled));
    const exOn = Boolean(data.exception_only);
    setExceptionToggle(exOn);
    const digestPanel = document.getElementById('mvDigestPanel');
    const needsList = document.getElementById('mvNeedsList');
    const laneTitle = document.getElementById('mvNeedsLaneTitle');
    const laneNote = document.getElementById('mvNeedsLaneNote');
    if (exOn) {
      // Exception-only: digest is the primary needs-you surface (not a prompt wall).
      if (laneTitle) laneTitle.textContent = 'Daily digest';
      if (laneNote) laneNote.textContent = 'exception-only · counts match the live queue · individual items stay reachable';
      if (digestPanel) {
        digestPanel.classList.remove('hidden');
        digestPanel.style.display = '';
        digestPanel.innerHTML = mvDigestHtml(data.digest || {});
      }
      if (needsList) {
        const hiddenRows = data.needs_you || [];
        needsList.innerHTML = '<details class="mv-details"><summary>View all ' + hiddenRows.length + ' needs-you items</summary>' +
          hiddenRows.slice(0, 30).map(mvCard).join('') + '</details>';
      }
    } else {
      if (laneTitle) laneTitle.textContent = 'Needs you';
      if (laneNote) laneNote.textContent = 'the only prompt surface · one-push actions';
      if (digestPanel) {
        digestPanel.classList.add('hidden');
        digestPanel.style.display = 'none';
        digestPanel.innerHTML = '';
      }
      if (needsList) {
        const rows = (data.needs_you_prompt || data.needs_you || []);
        needsList.innerHTML = rows.length ? rows.slice(0, 12).map(mvCard).join('') : '<p class="mv-empty">Nothing waiting on you. Streams below keep moving.</p>';
      }
    }
    const streamBox = document.getElementById('mvStreams');
    if (streamBox) {
      const groups = data.streams || [];
      streamBox.innerHTML = groups.length ? groups.map(g =>
        '<section class="mv-stream"><div class="mv-lane-head"><h3>' + mvEsc(g.label) + '</h3><span>' + g.count + '</span></div>' +
        (g.items || []).slice(0, 6).map(mvCard).join('') +
        ((g.items || []).length === 0 ? '<p class="mv-empty">Quiet.</p>' : '') +
        '</section>'
      ).join('') : '<p class="mv-empty">No streams yet. Sync a pipeline or generate a stale report.</p>';
    }
    renderMovementStrip(data);
  } catch (e) {
    const streamBox = document.getElementById('mvStreams');
    if (streamBox) streamBox.innerHTML = '<p class="mv-empty">Movement unavailable.</p>';
  }
}
function renderMovementStrip(data) {
  const box = document.getElementById('movementStrip');
  const d = data || window.__movement || {};
  const needs = (d.needs_you || []).length;
  const moving = (d.moving || []).length;
  let auto = 0, gated = 0;
  (d.items || []).forEach(i => {
    if (i.authority_state === 'auto') auto++;
    else if (i.authority_state === 'gated') gated++;
  });
  const sum = d.summary || {};
  if (typeof sum.auto === 'number') auto = sum.auto;
  if (typeof sum.gated === 'number') gated = sum.gated;
  const setMissionKpi = (id, v) => { const el = document.getElementById(id); if (el) el.textContent = String(v); };
  setMissionKpi('missionKpiMoving', moving);
  setMissionKpi('missionKpiNeeds', needs);
  setMissionKpi('missionKpiAuto', auto);
  setMissionKpi('missionKpiGated', gated);
  const msa = document.getElementById('missionSendAuth');
  if (msa) msa.textContent = mvSendAuthLabel(Boolean(sum.send_authority_enabled));
  if (!box) return;
  const streams = d.streams || [];
  const chips = streams.slice(0, 6).map(g =>
    '<span class="mv-chip"><strong>' + g.count + '</strong> ' + mvEsc(g.label) + '</span>'
  ).join('');
  box.innerHTML =
    '<span class="mv-chip needs"><strong>' + needs + '</strong> needs you</span>' +
    '<span class="mv-chip moving"><strong>' + moving + '</strong> moving</span>' +
    chips +
    '<button type="button" class="btn btn-sm mv-open-full" aria-label="Open full Movement screen">Full movement</button>';
}
async function loadMovementStrip() {
  if (window.__movement) { renderMovementStrip(window.__movement); }
  try {
    const res = await fetch('/movement');
    const data = await readJson(res);
    if (res.ok) { window.__movement = data; renderMovementStrip(data); }
  } catch (e) {}
}
document.addEventListener('click', (e) => {
  if (e.target.closest && e.target.closest('.mv-open-full')) {
    showTab('movement', navBtn('movement'));
    return;
  }
  const vetoBtn = e.target.closest && e.target.closest('.mv-veto');
  if (vetoBtn) {
    digestVeto(vetoBtn.dataset.item || '', vetoBtn.dataset.veto || 'dismiss');
    return;
  }
  const btn = e.target.closest && e.target.closest('.mv-act');
  if (!btn) return;
  const act = btn.dataset.act || 'approve';
  const id = btn.dataset.id || '';
  if (act === 'pf_review') {
    pfOpen(id.split(':').pop());
    return;
  }
  if (act === 'edit') {
    const card = btn.closest('.mv-card');
    const qid = id.split(':').pop();
    showTab('queue', navBtn('queue'));
    toast('Edit draft ' + qid + ' in the Sign-Off Queue.', false);
    return;
  }
  fetch('/movement/act', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ id: id, action: act })
  }).then(async (res) => {
    const data = await readJson(res);
    if (!res.ok) { toast(friendlyError(data, 'Could not apply that action.'), true); return; }
    toast(act === 'approve' ? 'Approved. Still draft-only until you send.' : 'Done.', false);
    loadMovement();
  }).catch(() => toast('Could not apply that action.', true));
});

// ---- Proposal follow-up: one screen (recipients, subject, body, attachment, flags) ----
function pfClose() {
  const modal = document.getElementById('pfModal');
  if (modal) modal.classList.add('hidden');
  window.__pfItem = null;
}
function pfFlagChips(flags) {
  const out = [];
  if (flags && flags.spanish_preference) out.push('<span class="mv-tag">Spanish preference — default English</span>');
  if (flags && flags.quote_expiration) out.push('<span class="mv-tag">quote expires ' + esc(flags.quote_expiration) + '</span>');
  if (flags && flags.attachment_file) out.push('<span class="mv-tag">proposal PDF attached as file</span>');
  if (flags && flags.send_mode === 'separate') out.push('<span class="mv-tag">separate emails</span>');
  return out.join(' ');
}
function pfRender(rec) {
  const box = document.getElementById('pfScreenBody');
  if (!box) return;
  window.__pfItem = rec;
  const to = (rec.to || []).map(esc).join(', ');
  const att = rec.attachment || null;
  const gap = rec.gap || (rec.missing_facts || []).length;
  const missing = (rec.missing_facts || []).map(function (m) { return esc(String(m).replace(/_/g, ' ')); }).join(', ');
  const bodyHtml = gap
    ? '<p class="empty-state" style="text-align:left;">Missing quote facts: ' + missing + '. Handl never invents prices or system sizes — add the facts and the draft appears.</p>'
    : '<pre style="white-space:pre-wrap;font-size:13px;background:var(--glass);border:1px solid var(--border);border-radius:10px;padding:12px;margin:0;">' + esc(rec.body || '') + '</pre>';
  const attachmentHtml = att
    ? '<div class="mv-meta"><span class="mv-tag">' + esc(att.filename) + '</span><span class="mv-tag">' + (att.content_pending ? 'content pending' : esc(String(att.size || 0)) + ' bytes') + '</span><span class="mv-tag">file attachment · not a share link</span></div>'
    : '<p class="empty-state" style="text-align:left;margin:0;">No proposal PDF attached yet.</p>';
  const sent = (rec.status || '').toUpperCase() === 'SENT';
  const actions = sent
    ? '<p class="mv-empty">Sent. The next recommended draft is chained as a draft — never auto-sent.</p>'
    : (gap
      ? '<div style="display:flex;gap:8px;justify-content:flex-end;"><button class="btn btn-ghost" data-action="pf-close">Close</button></div>'
      : '<div style="display:flex;gap:8px;justify-content:flex-end;">' +
        '<button class="btn btn-ghost" data-action="pf-edit-toggle">Edit</button>' +
        '<button class="btn btn-green" data-action="pf-approve-send">Approve+Send</button>' +
        '</div>');
  const payment = (rec.facts && rec.facts.monthly_payment) ? ('$' + esc(rec.facts.monthly_payment) + '/mo') : 'quote facts';
  box.innerHTML =
    '<div class="mv-card-top"><div class="mv-title">Proposal follow-up ready for ' + esc(rec.customer_name || '') + '</div>' +
    '<span class="mv-tag">' + esc(rec.status || '') + '</span></div>' +
    '<div class="mv-sub">' + payment + ' · ' + esc(rec.opportunity_id || '') + '</div>' +
    '<div class="mv-meta"><span class="mv-tag">To: ' + to + '</span></div>' +
    '<p style="font-size:13px;margin:10px 0 4px;"><strong>Subject:</strong> ' + esc(rec.subject || '') + '</p>' +
    bodyHtml +
    '<p style="font-size:13px;margin:10px 0 4px;"><strong>Attachment</strong></p>' + attachmentHtml +
    '<div class="mv-meta" style="margin-top:10px;">' + pfFlagChips(rec.flags || {}) + '</div>' +
    '<div id="pfEditBox" class="hidden" style="margin-top:12px;">' +
      '<label style="font-size:12px;color:var(--muted);">Subject</label>' +
      '<input id="pfEditSubject" class="field" style="width:100%;" />' +
      '<label style="font-size:12px;color:var(--muted);">Body</label>' +
      '<textarea id="pfEditBody" class="field" style="width:100%;min-height:140px;"></textarea>' +
      '<p class="mv-empty">Editing clears the approval — this email needs a fresh Approve+Send.</p>' +
      '<div style="display:flex;gap:8px;justify-content:flex-end;">' +
        '<button class="btn btn-ghost" data-action="pf-edit-toggle">Cancel</button>' +
        '<button class="btn" data-action="pf-save-edit">Save edit</button>' +
      '</div>' +
    '</div>' +
    '<div style="margin-top:14px;">' + actions + '</div>';
  const subjectInput = document.getElementById('pfEditSubject');
  if (subjectInput) subjectInput.value = rec.subject || '';
  const bodyArea = document.getElementById('pfEditBody');
  if (bodyArea) bodyArea.value = rec.body || '';
}
async function pfOpen(id) {
  const modal = document.getElementById('pfModal');
  if (modal) modal.classList.remove('hidden');
  const box = document.getElementById('pfScreenBody');
  if (box) box.innerHTML = '<p class="empty-state">Loading…</p>';
  try {
    const res = await fetch('/proposal-followup/' + encodeURIComponent(id));
    const data = await readJson(res);
    if (!res.ok) {
      toast(friendlyError(data, 'Could not load this draft.'), true);
      if (modal) modal.classList.add('hidden');
      return;
    }
    pfRender(data.item || data.screen || data);
  } catch (err) {
    toast('Could not load this draft.', true);
    if (modal) modal.classList.add('hidden');
  }
}
function pfEditToggle() {
  const box = document.getElementById('pfEditBox');
  if (box) box.classList.toggle('hidden');
}
async function pfSaveEdit() {
  const rec = window.__pfItem || {};
  const subject = document.getElementById('pfEditSubject').value;
  const body = document.getElementById('pfEditBody').value;
  const res = await fetch('/proposal-followup/' + encodeURIComponent(rec.id) + '/edit', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ subject: subject, body: body })
  });
  const data = await readJson(res);
  if (!res.ok) { toast(friendlyError(data, 'Could not save the edit.'), true); return; }
  toast('Edit saved. Approval cleared — approve again to send.', false);
  pfRender(data.item || data);
  loadMovement();
}
async function pfApproveSend() {
  const rec = window.__pfItem || {};
  const res = await fetch('/proposal-followup/' + encodeURIComponent(rec.id) + '/approve_send', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ action: 'approve_send' })
  });
  const data = await readJson(res);
  if (!res.ok) { toast(friendlyError(data, 'Could not approve and send.'), true); return; }
  sendToast(data, 'Approved and sent. Next recommended draft is queued as a draft.');
  pfClose();
  loadMovement();
}

async function loadAudit() {
  // Movement (authority) view
  try {
    const mres = await fetch('/authority/movement');
    const mdata = await readJson(mres);
    const mrows = (mres.ok && mdata && mdata.items) ? mdata.items : [];
    window.__sendAuthorityEnabled = false;
    const msum = document.getElementById('movementSummary');
    if (msum) msum.textContent = mrows.length ? (mrows.length + ' authority events · send authority OFF') : 'No authority events yet. Send authority is OFF (draft-only).';
    const mt = document.getElementById('movementTable');
    if (mt) mt.innerHTML = mrows.length ? mrows.map(r => {
      const st = r.authority_state || 'gated';
      const tag = st === 'auto' ? 'ok' : (st === 'needs-you' ? 'warn' : '');
      const rev = r.reversible ? 'reversible (before handoff)' : (r.reversibility === 'handed_off' ? 'handed off · not reversible' : (r.reversibility || 'not reversible'));
      return `<tr>
        <td style="color:var(--muted);white-space:nowrap;">${esc(formatAuditTs(r.ts))}</td>
        <td>${esc(r.agent_id || 'system')}</td>
        <td><span class="tag">${esc(r.action || '')}</span><div style="font-size:11px;color:var(--muted);margin-top:2px;">${esc(r.detail || '')}</div></td>
        <td><span class="tag ${tag}">${esc(st)}</span></td>
        <td style="font-size:12px;color:${r.reversible ? 'var(--amber)' : 'var(--muted)'};">${esc(rev)}</td>
      </tr>`;
    }).join('') : '<tr><td colspan="5" class="empty-state">No movement yet. Policy decisions and authority changes will appear here.</td></tr>';
  } catch (e) {
    const mt = document.getElementById('movementTable');
    if (mt) mt.innerHTML = '<tr><td colspan="5" class="empty-state">Movement unavailable.</td></tr>';
  }

  const res = await fetch('/audit');
  const data = await readJson(res);
  const log = res.ok ? (data.log || []) : [];
  window.__auditLog = log;
  const sum = document.getElementById('auditSummary');
  if (sum) {
    const acts = {};
    log.forEach(l => { const k = (l.action || '').split(':')[0]; acts[k] = (acts[k] || 0) + 1; });
    const chips = Object.keys(acts).slice(0, 8).map(k => '<span class="tag ok" style="margin-right:6px;">' + esc(k) + ' ' + acts[k] + '</span>').join('');
    const chain = data.authority_chain;
    const chainHtml = chain ? '<span class="tag ' + (chain.ok ? 'ok' : 'bad') + '" style="margin-right:6px;">chain: ' + (chain.ok ? 'verified' : 'BROKEN') + '</span>' : '';
    sum.innerHTML = '<div class="card-head"><h2>Compliance summary</h2><span style="font-size:11px;color:var(--muted);">Immutable log · ' + log.length + ' events</span></div><div>' + chainHtml + (chips || '<span style="font-size:12px;color:var(--muted);">No events yet.</span>') + '</div>';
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
  if (isNaN(d.getTime())) return String(ts).replace('T', ' ').replace(/\\.\\d+/, '').replace(/[+-]\\d\\d:\\d\\d$/, '');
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
      <div id="draftText-${esc(i.id)}" style="font-size:12px;line-height:1.45;">${esc(i.draft_text)}</div>
      <textarea id="draftEdit-${esc(i.id)}" class="hidden" style="height:100px;">${esc(i.draft_text)}</textarea>
      ${i.status==='PENDING_APPROVAL' ? `<div style="display:flex;gap:6px;flex-wrap:wrap;">
          <button class="btn btn-sm btn-green q-act" data-id="${esc(i.id)}" data-act="approve">Approve</button>
          <button class="btn btn-sm btn-green" data-action="one-push-sms" data-id="${esc(i.id)}">Approve + Send SMS</button>
          <button class="btn btn-sm btn-ghost" data-action="start-edit-draft" data-id="${esc(i.id)}">Edit before approve</button>
          <button class="btn btn-sm btn-red q-act" data-id="${esc(i.id)}" data-act="reject">Reject</button>
          <button class="btn btn-sm hidden" id="saveEdit-${esc(i.id)}" data-action="save-draft-edit" data-id="${esc(i.id)}">Save edit</button>
        </div>` : `<div style="display:flex;gap:6px;flex-wrap:wrap;">${i.status !== 'SENT' ? `<button class="btn btn-sm btn-green" data-action="send-draft" data-id="${esc(i.id)}" data-email="${esc(i.to_email || '')}">Send${i.to_email ? ' to ' + esc(maskEmail(i.to_email)) : ''}</button>` : '<span class="tag ok">SENT</span>'}<a class="btn btn-sm btn-ghost" style="text-decoration:none;" href="mailto:${encodeURIComponent(i.to_email || '')}?subject=${encodeURIComponent('Solar Project Update - ' + i.opportunity_id)}&body=${encodeURIComponent(i.draft_text)}">Open in Mail</a></div>`}
    </div>`).join('') : (res.status === 402 ? lockedEmpty('Sign-Off Queue') : intentEmpty('What are you here to do?', 'Agent drafts land here for sign-off. Start a pipeline sync, mine dormant leads, or load the sample.', [
        {label: 'Load sample pipeline', action: 'sample-pipeline', primary: true},
        {label: 'Go to Mission', action: 'show-tab', tab: 'mission'},
        {label: 'Open Miner', action: 'show-tab', tab: 'miner'},
      ]));
}
function startEditDraft(id) {
  const ta = document.getElementById('draftEdit-' + id);
  const view = document.getElementById('draftText-' + id);
  const save = document.getElementById('saveEdit-' + id);
  if (!ta || !view) return;
  ta.classList.remove('hidden');
  view.classList.add('hidden');
  if (save) save.classList.remove('hidden');
  ta.focus();
}
async function saveDraftEdit(id) {
  const ta = document.getElementById('draftEdit-' + id);
  if (!ta) return;
  const res = await fetch('/queue/' + encodeURIComponent(id) + '/edit', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({draft_text: ta.value}),
  });
  const d = await readJson(res);
  if (!res.ok) { toast(friendlyError(d, 'Could not save that edit.'), true); return; }
  toast('Draft updated. Approve when it reads right.', false);
  loadQueue();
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
  sendToast(d, 'Sent to ' + maskEmail(d.to_email || to) + '.');
  loadQueue();
}

async function onePushSms(id) {
  if (requirePaywall()) return;
  const to = (prompt('Destination phone for one-push SMS:') || '').trim();
  if (!to) return;
  const res = await fetch('/queue/' + encodeURIComponent(id) + '/send_sms', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({to_phone: to, actor: 'human-one-push'}),
  });
  const d = await readJson(res);
  if (!res.ok) { toast(friendlyError(d, 'SMS send failed.'), true); return; }
  sendToast(d, 'SMS handed off (not reversible after provider).');
  loadQueue();
  loadMovement();
}

async function submitIntake() {
  if (requirePaywall()) return;
  const kind = document.getElementById('intakeKind').value;
  const filename = document.getElementById('intakeFilename').value;
  const text = document.getElementById('intakeText').value;
  const opp = document.getElementById('intakeOpp').value;
  const btn = document.getElementById('intakeSubmitBtn');
  if (btn) { btn.disabled = true; btn.textContent = 'Working...'; }
  const res = await fetch('/intake/media', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({kind: kind, filename: filename, text: text, opportunity_id: opp}),
  });
  const d = await readJson(res);
  if (btn) { btn.disabled = false; btn.textContent = 'Submit intake to draft'; }
  const box = document.getElementById('intakeResult');
  if (!res.ok) {
    if (box) box.textContent = friendlyError(d, 'Intake failed.');
    toast(friendlyError(d, 'Intake failed.'), true);
    return;
  }
  const ctx = d.context || {};
  const qid = d.queue_item_id || (d.intake && d.intake.queue_item_id) || '';
  if (box) {
    box.textContent = 'Sealed intake ' + (d.intake && d.intake.id) + ' · extracted ' +
      (ctx.contact_email || ctx.contact_name || ctx.phone || 'context') +
      (qid ? ' · draft ' + qid + ' queued for your one-push approve.' : ' · no auto draft (need opportunity or contact).');
  }
  toast('Intake stored sealed. Review the draft in Sign-Off Queue.', false);
  loadIntake();
  loadQueue();
  loadMovement();
}

async function loadIntake() {
  const res = await fetch('/intake/media');
  const d = await readJson(res);
  const box = document.getElementById('intakeList');
  if (!box) return;
  const items = (res.ok && d.items) || [];
  box.innerHTML = items.length ? items.map(i => {
    const c = i.context || {};
    const qexp = c.quote_expiration || '';
    const pii = c.pii_present || {};
    const piiTag = (pii.emails || pii.phones || pii.contact_name || pii.contact_email) ? ' · PII sealed' : '';
    return '<div class="row"><div><strong>' + esc(i.kind) + '</strong> · ' + esc(i.filename || '(unnamed)') +
      '<div style="font-size:11px;color:var(--muted);">' + esc(i.opportunity_id || '') + piiTag +
      (qexp ? ' · quote expires ' + esc(qexp) : '') +
      ' · purges ' + esc(String(i.expires_at || '').slice(0, 10)) + '</div></div></div>';
  }).join('') : '<p class="empty-state">No intake yet.</p>';
}

async function loadStyle() {
  const res = await fetch('/style');
  const d = await readJson(res);
  const box = document.getElementById('styleProfile');
  if (!box) return;
  if (!res.ok) { box.textContent = friendlyError(d, 'Could not load style.'); return; }
  const p = d.profile || {};
  box.innerHTML = '<div style="font-size:12px;line-height:1.6;">' +
    '<div><strong>Summary:</strong> ' + esc(d.summary || '') + '</div>' +
    '<div><strong>Tone:</strong> ' + esc(p.tone || 'neutral') + '</div>' +
    '<div><strong>Sign-off:</strong> ' + esc(p.sign_off || '(none yet)') + '</div>' +
    '<div><strong>Timelines:</strong> ' + esc((p.timelines || []).join(', ') || '(none)') + '</div>' +
    '<div><strong>Phrases:</strong> ' + esc((p.common_phrases || []).slice(0, 4).join(' · ') || '(none)') + '</div>' +
    '<div style="color:var(--muted);margin-top:6px;">Style shapes tone only. Facts always come from deal data + intake.</div>' +
    '</div>';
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
  const res = await fetch('/helper/ask', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({question: q, csv: staleRelayCsv()}) });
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
    showTab('mission', navBtn('mission'));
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
        <input type="checkbox" class="tenant-check" value="${esc(t.tenant_id)}" data-action="update-tenant-sel-count" />
        <span style="min-width:0;">
          <strong>${esc(window.__showTenantEmails ? t.tenant_id : maskEmail(t.tenant_id))}</strong>
          <span style="font-size:11px;color:var(--muted);"> (${esc(t.role || 'member')} · ${esc(t.plan)} · ${esc(t.reason)} · ${esc(String(t.member_days || 0))}d${t.has_login ? ' · login' : ''})</span>
        </span>
      </label>
      <span class="tag ${t.sandbox ? '' : (t.active ? 'ok' : '')}">${t.sandbox ? 'Sandbox' : (t.active ? 'Active' : 'Off')}</span>
      <button class="btn btn-sm ${t.sandbox ? 'btn-green' : 'btn-ghost'} inapp-sbx" data-tenant="${esc(t.tenant_id)}" data-sandbox="${t.sandbox ? 'false' : 'true'}">${t.sandbox ? 'Go live' : 'Sandbox'}</button>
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
document.addEventListener('click', (e) => {
  const b = e.target.closest('.inapp-sbx');
  if (!b) return;
  if (!inAppAdmTok) { toast('Sign in as Admin first.', true); return; }
  fetch('/admin/sandbox', {
    method: 'POST',
    headers: {'Content-Type': 'application/json', 'Authorization': 'Bearer ' + inAppAdmTok},
    body: JSON.stringify({tenant_id: b.dataset.tenant, sandbox: b.dataset.sandbox === 'true'}),
  }).then(r => r.json()).then(d => {
    if (d && d.error) { toast(d.message || d.error, true); return; }
    toast((b.dataset.sandbox === 'true' ? 'Sandbox enabled for ' : 'Back live for ') + maskEmail(b.dataset.tenant) + '.', false);
    loadInAppTenants();
    refreshSessionState();
  }).catch(() => toast('Sandbox toggle failed.', true));
});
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
  {id:'salesforce',name:'Salesforce',category:'CRM',auth_mode:'OAuth · read-only sync',retention_days:365,connected:false},
  {id:'hubspot',name:'HubSpot',category:'CRM',auth_mode:'OAuth · read-only sync',retention_days:365,connected:false},
  {id:'servicetitan',name:'ServiceTitan',category:'Home Services FSM',auth_mode:'Coming soon',retention_days:365,connected:false},
  {id:'jobnimbus',name:'JobNimbus / AccuLynx',category:'Roofing CRM',auth_mode:'Coming soon',retention_days:365,connected:false},
  {id:'roofr',name:'Roofr',category:'Roofing Proposals',auth_mode:'Coming soon',retention_days:365,connected:false},
  {id:'aurora_onedraw',name:'Aurora / OneDRAW',category:'Design & Proposals',auth_mode:'Coming soon',retention_days:365,connected:false},
  {id:'outlook',name:'Microsoft Outlook / Gmail',category:'Email',auth_mode:'Coming soon',retention_days:365,connected:false},
  {id:'sms_whatsapp',name:'SMS / iMessage / WhatsApp',category:'Messaging',auth_mode:'Coming soon',retention_days:365,connected:false},
  {id:'finance',name:'LightReach / GoodLeap / Sunnova',category:'Financing',auth_mode:'Coming soon',retention_days:365,connected:false},
  {id:'utilities',name:'Utilities & State Incentives',category:'Utility',auth_mode:'Coming soon',retention_days:365,connected:false},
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
    <button class="btn btn-sm ${p.needs_reauth ? 'btn-red' : (p.connected ? 'btn-green' : 'btn-ghost')}" data-action="start-oauth" data-id="${esc(p.id)}" title="${esc(p.category)}">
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
async function openBillingPortal() {
  const res = await fetch('/billing/portal', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({}),
  });
  const d = await readJson(res);
  if (!res.ok) { toast(friendlyError(d, 'Billing portal is not available.'), true); return; }
  if (d.url) window.open(d.url, '_blank', 'noopener');
  else toast('Billing portal is not available.', true);
}
async function crmSyncNow() {
  if (requirePaywall()) return;
  toast('Syncing Salesforce / HubSpot (read-only)…', false);
  const res = await fetch('/crm/sync', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({}),
  });
  const d = await readJson(res);
  if (!res.ok) { toast(friendlyError(d, 'CRM sync failed.'), true); return; }
  const fails = (d.results || []).filter(r => !r.ok);
  if (!d.synced) {
    toast(fails.length ? friendlyError(fails[0], 'Nothing synced — connect Salesforce or HubSpot first.') : 'Nothing synced — connect Salesforce or HubSpot first.', true);
    return;
  }
  toast('Synced ' + d.rows + ' opportunity rows from ' + d.synced + ' CRM(s).', false);
  loadMovement();
  loadQueue();
}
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
        ${p.auth_mode === 'Coming soon' ? '<span class="tag">Coming soon</span>' : `<button class="btn btn-sm plugin-act ${p.connected?'btn-red':'btn-green'}" data-id="${esc(p.id)}" data-connect="${!p.connected}">${p.connected?'Disconnect':(/outlook|mail|gmail|email/i.test(p.id + ' ' + (p.name||'')) ? 'Live mail sync' : 'Live sync')}</button>`}
        ${p.connected && !p.needs_reauth && p.auth_mode !== 'Coming soon' ? `<button class="btn btn-sm btn-ghost" title="Mark if this portal session dropped" data-action="mark-reauth" data-id="${esc(p.id)}">Session dropped?</button>` : ''}
      </td>
      <td>
        <div style="display:flex;gap:6px;flex-wrap:wrap;">
          <button class="btn btn-sm btn-ghost" data-id="${esc(p.id)}" data-action="import-plugin-csv" data-id="${esc(p.id)}" title="Only if you have an offline file">File…</button>
          <button class="btn btn-sm btn-ghost" data-action="open-api-key-modal" data-id="${esc(p.id)}">${p.has_api_key ? 'Key ✓' : 'API key'}</button>
        </div>
      </td>
    </tr>`).join('') : '<tr><td colspan="7" class="empty-state">No matching apps found.</td></tr>';
}
const AI_MODELS = __AI_MODELS_JSON__;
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
  const res = await fetch('/helper/ask', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({question: q, csv: staleRelayCsv()}) });
  const data = await readJson(res);
  if (isPaywalled(res, data)) {
    if (replyEl) replyEl.innerHTML = lockedEmpty('Relay');
    return;
  }
  if (replyEl) replyEl.innerHTML = `<span style="color:var(--text);">${esc(res.ok ? data.answer : friendlyError(data, 'Relay is unavailable.'))}</span>`;
  if (res.ok && /stale|stuck/i.test(q) && staleRelayCsv()) {
    const r2 = await fetch('/stale-pipeline/report');
    const d2 = await readJson(r2);
    if (r2.ok && d2.has_report) {
      __staleReport = d2.report;
      renderStaleReport(d2.report);
      staleSetTag('Ready', 'ok');
    }
  }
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
async function loadOAuthLoginButtons() {
  // Honest UI: buttons stay "Coming soon" until the server says a client id is configured.
  try {
    const res = await fetch('/auth/oauth/providers');
    const d = await readJson(res);
    if (!res.ok || !d.providers) return;
    d.providers.forEach((p) => {
      const btn = document.getElementById(p.id + 'LoginBtn');
      if (!btn) return;
      btn.textContent = p.action_label || 'Coming soon';
      btn.disabled = !p.configured;
      btn.title = p.configured ? ('Sign in with ' + p.name) : 'Not configured yet';
    });
  } catch (e) { /* keep Coming soon */ }
}
async function startOAuthLogin(el) {
  const provider = (el && el.dataset && el.dataset.provider) || '';
  if (!provider || el.disabled) return;
  try {
    const res = await fetch('/auth/oauth/start?provider=' + encodeURIComponent(provider), { method: 'GET' });
    const d = await readJson(res);
    if (!res.ok) { toast(friendlyError(d, 'Could not start sign in.'), true); return; }
    if (d.authorize_url) window.location.href = d.authorize_url;
  } catch (e) {
    toast('Could not start sign in.', true);
  }
}
async function disconnectLoginMethod(provider) {
  if (!provider) return;
  if (!confirm('Disconnect ' + provider + ' sign-in? You will sign in with another method.')) return;
  const res = await fetch('/auth/disconnect_login', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({provider}),
  });
  const d = await readJson(res);
  if (!res.ok) {
    toast(friendlyError(d, 'Could not disconnect that sign-in method.'), true);
    loadSecurity();
    return;
  }
  toast(d.message || 'Sign-in method disconnected.', false);
  loadSecurity();
}
async function setLoginPassword() {
  const input = document.getElementById('newLoginPass');
  const password = (input && input.value) || '';
  if (password.length < 12) { toast('Choose a password of at least 12 characters.', true); return; }
  const res = await fetch('/auth/set_password', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({password}),
  });
  const d = await readJson(res);
  if (!res.ok) { toast(friendlyError(d, 'Could not set password.'), true); return; }
  if (input) input.value = '';
  toast(d.message || 'Password set.', false);
  loadSecurity();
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
    showTab('account', navBtn('account'));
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
function maskSiteToken(token) {
  const k = String(token || '');
  if (!k) return 'Sign in to see your site token';
  if (k.length <= 4) return '••••';
  return 'handl_site_••••' + k.slice(-4);
}
async function revealSiteToken() {
  const r = await fetch('/billing/site_token', { method: 'GET' });
  const d = await readJson(r);
  if (!r.ok) { toast(friendlyError(d, 'Could not reveal site token.'), true); return ''; }
  return d.site_token || '';
}
async function toggleRevealSiteToken() {
  const el = document.getElementById('siteToken');
  const btn = document.getElementById('revealSiteTokenBtn');
  if (!el) return;
  if (window.__siteTokenRevealed) {
    window.__siteTokenRevealed = false;
    el.textContent = maskSiteToken(window.__siteTokenMasked || window.__siteToken);
    if (btn) btn.textContent = 'Reveal';
    return;
  }
  const full = await revealSiteToken();
  if (!full) return;
  window.__siteToken = full;
  window.__siteTokenRevealed = true;
  el.textContent = full;
  if (btn) btn.textContent = 'Hide';
}
async function rotateSiteToken() {
  if (!confirm('Rotate your website intake token? The old token stops working immediately.')) return;
  const r = await fetch('/billing/rotate_site_token', { method: 'POST' });
  const d = await readJson(r);
  if (!r.ok) { toast(friendlyError(d, 'Could not rotate site token.'), true); return; }
  window.__siteToken = d.site_token || '';
  window.__siteTokenMasked = d.site_token_masked || maskSiteToken(window.__siteToken);
  window.__siteTokenRevealed = true;
  const el = document.getElementById('siteToken');
  if (el) el.textContent = window.__siteToken;
  const btn = document.getElementById('revealSiteTokenBtn');
  if (btn) btn.textContent = 'Hide';
  toast('Site token rotated. The old token no longer works.', false);
}
async function copySiteToken() {
  let token = window.__siteTokenRevealed ? (window.__siteToken || '') : '';
  if (!token) token = await revealSiteToken();
  if (!token) { toast('Sign in to get your site token.', true); return; }
  window.__siteToken = token;
  try {
    await navigator.clipboard.writeText(token);
    toast('Site token copied — put it in your form POST body as site_token.', false);
  } catch (e) {
    window.__siteTokenRevealed = true;
    const el = document.getElementById('siteToken');
    if (el) el.textContent = token;
    toast('Copy failed — token is shown above.', true);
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
  showTab('account', navBtn('account'));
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
  showTab('account', navBtn('account'));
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
  showTab('account', navBtn('account'));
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
  const who = localStorage.getItem('handl_user') || st.email || '';
  if (st.email) { try { localStorage.setItem('handl_user', st.email); } catch (e) {} }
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
  window.__sandbox = !!st.sandbox;
  const sbx = document.getElementById('sandboxBanner');
  if (sbx) {
    if (signedIn && st.sandbox) {
      sbx.classList.remove('hidden');
      sbx.style.display = 'flex';
    } else {
      sbx.classList.add('hidden');
      sbx.style.display = 'none';
    }
  }
  window.__publicApiKeyMasked = st.public_api_key_masked || '';
  if (st.checkout_url) window.__checkoutUrl = st.checkout_url;
  if (!window.__keyRevealed) window.__publicApiKey = '';
  const keyEl = document.getElementById('publicApiKey');
  if (keyEl && !window.__keyRevealed) keyEl.textContent = st.public_api_key_masked || 'Sign in to see your key';
  window.__siteTokenMasked = st.site_token_masked || '';
  if (!window.__siteTokenRevealed) window.__siteToken = '';
  const siteEl = document.getElementById('siteToken');
  if (siteEl && !window.__siteTokenRevealed) siteEl.textContent = st.site_token_masked || 'Sign in to see your site token';
  const navOwner = document.getElementById('navOwnerBtn');
  const acctOwner = document.getElementById('acctOwnerBtn');
  const subscribeBtn = document.getElementById('subscribeBtn');
  const manageBillingBtn = document.getElementById('manageBillingBtn');
  const adminOk = signedIn && window.__isAdmin === true;
  if (navOwner) navOwner.classList.toggle('hidden', !adminOk);
  if (acctOwner) acctOwner.classList.toggle('hidden', !adminOk);
  if (subscribeBtn) subscribeBtn.classList.toggle('hidden', !!(signedIn && st.active));
  if (manageBillingBtn) manageBillingBtn.classList.toggle('hidden', !(signedIn && st.active));
    const trialRow = document.getElementById('trialRow');
  const freeRow = document.getElementById('freeTierRow');
  const trialBanner = document.getElementById('trialBanner');
  if (trialRow) {
    if (st.plan_tier === 'trial' && st.active) {
      trialRow.style.display = 'flex';
      const days = st.trial_days_left;
      const tdt = document.getElementById('trialDetail');
      const tdg = document.getElementById('trialDaysTag');
      if (tdt) tdt.textContent = days === 0 ? 'Trial ends today — subscribe to keep Pro.' : ('Full Pro preview · ' + days + ' day' + (days === 1 ? '' : 's') + ' left on your 14-day trial.');
      if (tdg) tdg.textContent = 'Trial · ' + days + 'd left';
      if (trialBanner) {
        const tt = document.getElementById('trialBannerText');
        if (tt) tt.textContent = 'Trial ends in ' + days + ' day' + (days === 1 ? '' : 's') + ' · full Pro preview';
        trialBanner.style.display = 'flex';
        trialBanner.classList.remove('hidden');
      }
    } else {
      trialRow.style.display = 'none';
      if (trialBanner) { trialBanner.style.display = 'none'; trialBanner.classList.add('hidden'); }
    }
  }
  if (freeRow) {
    if (st.free_tier || st.plan_tier === 'free') {
      freeRow.style.display = 'flex';
      const ft = document.getElementById('freeTierDetail');
      const fs = document.getElementById('freeSeatsTag');
      const seats = st.seats || 1;
      const cap = st.free_seat_cap || 3;
      const triage = st.free_triage || {};
      if (ft) ft.textContent = 'Read + limited triage · ' + seats + '/' + cap + ' seats · ' + (triage.remaining != null ? triage.remaining + ' triage runs left today' : 'limited triage');
      if (fs) fs.textContent = 'Free · ' + seats + '/' + cap + ' seats';
    } else {
      freeRow.style.display = 'none';
    }
  }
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
      showTab('mission', navBtn('mission'));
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
  loadMission();
  loadAgents(true);
  loadSequences();
  loadStalePresets();
  loadAgentScope();
  loadCredits();
}
const TOUR_STEPS = [
  { tab: 'plugins', idx: 7, title: '1. Connect Your Tech Stack', body: 'Start in Tech Stack & Vault. Click Connect on Salesforce or HubSpot (read-only sync), or Open portal for the rest.' },
  { tab: 'mission', idx: 0, title: '2. Select & Sign Into Your AI', body: 'Pick your AI provider (OpenAI, Anthropic, Gemini, Grok) in the top bar of Pipeline Command to power Relay, drafting, and coaching.' },
  { tab: 'mission', idx: 0, title: '3. Sync & Run Pipeline', body: 'Click ⚡ Sync & Run Pipeline to ingest your live Salesforce data and surface Stage-4 >14d stalls, Track C gaps, and Open Cases.' },
  { tab: 'queue', idx: 1, title: '4. Review & Approve Outreach', body: 'Triage drafts are handled autonomously (Disclaimer Lock ON). Open the Sign-Off Queue to review anything held back or to open approved drafts in Mail.' },
  <!--IF:voice_coach-->{ tab: 'voice', idx: 6, title: '5. Mine Leads & Coach Calls', body: 'Use Opportunity Miner for dormant leads, and Voice Coaching to upload appointment clips for AI ratings and tactical tweaks.' },<!--/IF:voice_coach-->
];
let tourIdx = 0;
function startTour() { tourIdx = 0; renderTour(); document.getElementById('tourModal').classList.remove('hidden'); }
function endTour() { document.getElementById('tourModal').classList.add('hidden'); localStorage.setItem('handl_tour_done', '1'); }
function renderTour() {
  const s = TOUR_STEPS[tourIdx];
  showTab(s.tab, navBtn(s.tab));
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
    </div>`).join('') : (res && res.status === 402 ? lockedEmpty('Inbox') : intentEmpty('What are you here to do?', 'Handl can read your desktop Mail window or a page capture. Pick a starting point.', [
      {label: 'Open Tech Stack sync', action: 'show-tab', tab: 'plugins', primary: true},
      {label: 'Connect live sync', action: 'show-tab', tab: 'plugins'},
      {label: 'Back to Mission', action: 'show-tab', tab: 'mission'},
    ]));
}
async function loadPipelineRows() {
  const res = await fetch('/pipeline');
  const d = await readJson(res);
  const rows = res.ok ? (d.rows || []) : [];
  const el = document.getElementById('fullPipelineTable');
  if (!el) return;
  const deals = (d.deals && d.deals.length) ? d.deals : (window.__doFirst || []);
  if (rows.length) {
    el.innerHTML = rows.map(r => `
      <tr><td colspan="3" style="font-size:12px;">${esc(r.row)}</td></tr>`).join('') +
      deals.map(o => `
      <tr>
        <td><strong>${esc(o.name)}</strong> (${esc(o.opportunity_id)})<div style="margin-top:4px;">${healthChip(o)}</div></td>
        <td>${esc(o.stage)} · ${esc(String(o.days_in_stage || ''))}d</td>
        <td>${cueTags(o.cues)}${o.is_second_chance ? '<span class="tag stall">Second chance</span> ' : ''}${(o.delivery && o.delivery.label) ? `<span class="tag ok">${esc(o.delivery.label)}</span> ` : ''}${(o.reasons || []).map(r2 => `<span class="tag">${esc(r2)}</span>`).join(' ')}<div style="margin-top:6px;"><button class="btn btn-sm btn-ghost" data-action="enroll-from-pipeline" data-id="${esc(o.opportunity_id || '')}">Enroll in cadence</button> <button class="btn btn-sm btn-ghost" data-action="prep-me" data-id="${esc(o.opportunity_id || '')}">Prep me</button></div></td>
      </tr>`).join('');
  } else if (deals.length) {
    el.innerHTML = deals.map(o => `
      <tr>
        <td><strong>${esc(o.name)}</strong> (${esc(o.opportunity_id)})<div style="margin-top:4px;">${healthChip(o)}</div></td>
        <td>${esc(o.stage)} · ${esc(String(o.days_in_stage || ''))}d</td>
        <td>${cueTags(o.cues)}${o.is_second_chance ? '<span class="tag stall">Second chance</span> ' : ''}${(o.delivery && o.delivery.label) ? `<span class="tag ok">${esc(o.delivery.label)}</span> ` : ''}${(o.reasons || []).map(r2 => `<span class="tag">${esc(r2)}</span>`).join(' ')}<div style="margin-top:6px;"><button class="btn btn-sm btn-ghost" data-action="enroll-from-pipeline" data-id="${esc(o.opportunity_id || '')}">Enroll in cadence</button> <button class="btn btn-sm btn-ghost" data-action="prep-me" data-id="${esc(o.opportunity_id || '')}">Prep me</button></div></td>
      </tr>`).join('');
  } else {
    el.innerHTML = res.status === 402 ? '<tr><td colspan="3">' + lockedEmpty('Pipeline & Stages') + '</td></tr>' :
      '<tr><td colspan="3">' + intentEmpty('What are you here to do?', 'Import a pipeline, capture a lead from the intake form, or run a sample to see health chips on every deal.', [
        {label: 'Load sample pipeline', action: 'sample-pipeline', primary: true},
        {label: 'Open intake form', action: 'open-intake-form'},
        {label: 'Run from Mission', action: 'show-tab', tab: 'mission'},
        {label: 'Connect live sync', action: 'show-tab', tab: 'plugins'},
      ]) + '</td></tr>';
  }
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
    const labels = ['movement','mission','queue','inbox','relay','pipeline','miner','voice','plugins','audit','account','owner'];
    if (labels.indexOf(tab) >= 0) {
      showTab(tab, navBtn(tab));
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
  loadOAuthLoginButtons();
}
refreshSessionState().then(() => {
  loadOAuthLoginButtons();
  showTab('movement', navBtn('movement'));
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
            # Inline event handlers are gone (data-action + delegated listeners),
            # so script-src-attr can fall back to script-src and stay strict.
            self.send_header(
                "Content-Security-Policy",
                f"default-src 'self'; {script_src}; style-src 'self' 'unsafe-inline'; "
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

        def _intake_page(self) -> str:
            """Public one-hop intake form: submit -> lead + optional cadence enroll.

            Auth for the POST is a site token in the request body (or the app
            session). URL query credentials (?key=) are never accepted. The
            follow-up-sequence checkbox defaults on only for Pro/trial tenants.
            """
            page_tenant = self._tenant()
            auto_enroll_checked = False
            if page_tenant:
                auto_enroll_checked = runtime.kill_switch.requires_upgrade(page_tenant, "sequences") is None
            enroll_attr = " checked" if auto_enroll_checked else ""
            return """<!DOCTYPE html>
<html lang="en"><head><meta charset="UTF-8"/><meta name="viewport" content="width=device-width,initial-scale=1.0"/>
<title>Handl — __INTAKE_TITLE__</title>
<style>
  body{margin:0;background:#09090b;color:#fafafa;font-family:-apple-system,Inter,sans-serif;min-height:100vh;display:flex;align-items:center;justify-content:center;padding:24px;}
  .card{background:#121217;border:1px solid rgba(255,255,255,0.08);border-radius:16px;padding:28px;width:100%;max-width:420px;}
  h1{margin:0 0 6px;font-size:20px;} p.sub{margin:0 0 18px;color:#a1a1aa;font-size:13px;}
  label{display:block;font-size:12px;color:#a1a1aa;margin:12px 0 4px;}
  input,textarea{width:100%;box-sizing:border-box;background:#09090b;color:#fff;border:1px solid rgba(255,255,255,0.12);border-radius:8px;padding:10px 12px;font-size:13px;}
  button{margin-top:18px;width:100%;background:#6366f1;color:#fff;border:none;border-radius:8px;padding:12px;font-size:14px;font-weight:600;cursor:pointer;}
  button:hover{background:#4f46e5;}
  .ok{display:none;margin-top:14px;padding:12px;border-radius:8px;background:rgba(16,185,129,0.12);color:#10b981;font-size:13px;}
  .err{display:none;margin-top:14px;padding:12px;border-radius:8px;background:rgba(239,68,68,0.12);color:#ef4444;font-size:13px;}
</style></head><body>
<div class="card">
  <h1>__INTAKE_HEADING__</h1>
  <p class="sub">Tell us a little about your project. We will follow up within one business day.</p>
  <form id="intakeForm" method="post" action="/intake">
    <label for="name">Name</label>
    <input id="name" name="name" required autocomplete="name" />
    <label for="email">Email</label>
    <input id="email" name="email" type="email" required autocomplete="email" />
    <label for="phone">Phone (optional)</label>
    <input id="phone" name="phone" type="tel" autocomplete="tel" />
    <label for="notes">What are you looking for? (optional)</label>
    <textarea id="notes" name="notes" rows="3"></textarea>
    <label style="display:flex;align-items:center;gap:8px;margin-top:14px;"><input id="auto_enroll" type="checkbox"__AUTO_ENROLL_ATTR__ style="width:auto;"/> Keep me posted with a follow-up sequence</label>
    <button type="submit">Request quote</button>
  </form>
  <div id="ok" class="ok"></div>
  <div id="err" class="err"></div>
</div>
<script>
(function(){
  // Site token travels in the URL fragment (never sent to the server) and is
  // posted in the request body. Keys in ?query= are rejected by the API.
  var siteToken = '';
  var hash = window.location.hash.replace(/^#/, '');
  hash.split('&').forEach(function(pair){
    var kv = pair.split('=');
    if (kv[0] === 'site_token') siteToken = decodeURIComponent(kv[1] || '');
  });
  var params = new URLSearchParams(window.location.search);
  var urlCred = params.get('key') || params.get('api_key') || params.get('site_token') || params.get('token') || '';
  var errBox = document.getElementById('err');
  if (urlCred) {
    errBox.style.display = 'block';
    errBox.textContent = 'Keys in the URL are not accepted. Send the site token in the request body (embed it as site_token).';
  }
  var form = document.getElementById('intakeForm');
  form.addEventListener('submit', function(e){
    e.preventDefault();
    if (urlCred) {
      errBox.style.display = 'block';
      errBox.textContent = 'Keys in the URL are not accepted. Send the site token in the request body (embed it as site_token).';
      return;
    }
    var payload = {
      name: document.getElementById('name').value.trim(),
      email: document.getElementById('email').value.trim(),
      phone: document.getElementById('phone').value.trim(),
      notes: document.getElementById('notes').value.trim(),
      auto_enroll: document.getElementById('auto_enroll').checked
    };
    if (siteToken) payload.site_token = siteToken;
    fetch('/intake', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      credentials: 'same-origin',
      body: JSON.stringify(payload)
    }).then(function(r){ return r.json().then(function(d){ return {ok:r.ok, d:d}; }); })
      .then(function(res){
        var ok = document.getElementById('ok'), err = document.getElementById('err');
        if (res.ok) {
          ok.style.display = 'block';
          ok.textContent = 'Thank you — your request is in. A specialist will reach out shortly.';
          form.reset();
        } else {
          err.style.display = 'block';
          err.textContent = (res.d && (res.d.message || res.d.error)) || 'Could not submit. Try again.';
        }
      }).catch(function(){
        var err = document.getElementById('err');
        err.style.display = 'block';
        err.textContent = 'Network error. Try again.';
      });
  });
})();
</script>
</body></html>""".replace("__INTAKE_TITLE__", __import__("industry_packs").intake_title()).replace("__INTAKE_HEADING__", __import__("industry_packs").intake_heading()).replace("__AUTO_ENROLL_ATTR__", enroll_attr)

        def _extension_origin(self) -> str:
            """chrome-extension://<id> when pinned in HANDL_EXTENSION_IDS, else ''."""
            origin = self.headers.get("Origin", "")
            if not origin.startswith("chrome-extension://"):
                return ""
            ext_id = origin[len("chrome-extension://"):]
            allowed = [i.strip() for i in (os.environ.get("HANDL_EXTENSION_IDS") or "").split(",") if i.strip()]
            return origin if ext_id in allowed else ""

        def _extension_import_tenant(self) -> str:
            """POST /import/page from the extension: valid Bearer key, no cookie.

            The only cross-origin POST the CSRF gate lets through: it carries a
            hashed per-tenant handl_pub_* key instead of a session cookie.
            """
            if self.path != "/import/page":
                return ""
            if self.headers.get("Cookie", ""):
                return ""
            header = self.headers.get("Authorization", "")
            if not header.startswith("Bearer "):
                return ""
            return self._bearer_tenant()

        def _origin_allowed(self) -> bool:
            if self.headers.get("Sec-Fetch-Site", "") == "cross-site":
                return False
            origin = self.headers.get("Origin", "")
            if not origin:
                return True
            allowed = runtime.config.allowed_origin
            return allowed == "*" or origin == allowed

        def _cors_origin(self) -> str:
            """ACAO value: the pinned extension origin when called from one."""
            return self._extension_origin() or runtime.config.allowed_origin

        def _send_json(self, code: int, payload: Dict[str, Any], extra_headers: Dict[str, str] = None) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Access-Control-Allow-Origin", self._cors_origin())
            self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_html(self, code: int, html: str, extra_headers: Dict[str, str] = None) -> None:
            body = html.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _handle_unsubscribe(self) -> bool:
            """Working CAN-SPAM unsubscribe. GET shows confirm; both record opt-out."""
            from urllib.parse import parse_qs, urlparse

            raw = self.path.split("?", 1)[1] if "?" in self.path else ""
            params = {k: (vs[0] if vs else "") for k, vs in parse_qs(raw).items()}
            if self.path.startswith("/unsubscribe"):
                if self.path.split("?")[0] not in ("/unsubscribe", "/unsubscribe/"):
                    return False
            else:
                return False
            email = (params.get("e") or params.get("email") or "").strip()
            tenant = (params.get("t") or params.get("tenant") or "").strip()
            token = (params.get("s") or params.get("token") or "").strip()
            from can_spam import EmailOptoutStore, verify_unsubscribe_token

            ok = bool(email and tenant and verify_unsubscribe_token(tenant, email, token))
            if ok:
                EmailOptoutStore(db_path=runtime.db_path).opt_out(tenant, email, reason="unsubscribe")
                try:
                    runtime.queue._log(tenant, email, "EMAIL_UNSUBSCRIBE")
                except Exception:
                    pass
            if self.command == "GET":
                title = "Unsubscribed" if ok else "Unsubscribe link invalid"
                msg = (
                    "You are unsubscribed. You will not receive further commercial email at this address."
                    if ok
                    else "This unsubscribe link is not valid. Contact your representative to be removed."
                )
                self._send_html(
                    200 if ok else 400,
                    f"<!doctype html><html><head><meta charset='utf-8'><title>{title}</title></head>"
                    f"<body style='font-family:sans-serif;max-width:32rem;margin:3rem auto;padding:0 1rem;'>"
                    f"<h1>{title}</h1><p>{msg}</p></body></html>",
                )
                return True
            self._send_json(200 if ok else 400, {"unsubscribed": ok, "email": email[:64] if ok else ""})
            return True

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
            self.send_header("Access-Control-Allow-Origin", self._cors_origin())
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

        def _session_context(self) -> Dict[str, str]:
            """Phase 4: session resolves to (user_email, org_id, role)."""
            user = self._session_user()
            if not user:
                bearer = self._bearer_tenant()
                role = runtime.kill_switch.get_role(bearer) if bearer else ""
                return {"user_email": "", "org_id": bearer, "role": normalize_role(role) if role else ""}
            org_id = runtime.orgs.org_for_user(user)
            if not org_id:
                org_id = runtime.orgs.ensure_personal_org(user)
            role = runtime.orgs.member_role(org_id, user) or runtime.kill_switch.get_role(org_id) or "owner"
            return {"user_email": user, "org_id": org_id, "role": normalize_role(role)}

        def _tenant(self) -> str:
            """Data-plane tenant key: org_id for signed-in users, else bearer tenant."""
            user = self._session_user()
            if user:
                ctx = self._session_context()
                return ctx.get("org_id") or user
            return self._bearer_tenant()

        def _tenant_email(self) -> str:
            """Human identity for checkout links / display."""
            ctx = self._session_context()
            if ctx.get("user_email"):
                return ctx["user_email"]
            org = ctx.get("org_id") or ""
            return runtime.orgs.email_for_org(org) if org else ""

        def _admin_tenant(self, raw: str) -> str:
            """Admin APIs may pass email or org_id; normalize to the org tenant key."""
            return runtime.orgs.resolve_tenant(raw, ensure=True)

        def _intake_url_credentials(self) -> str:
            """Non-empty query key name when credentials appear in the URL, else ''."""
            qs = parse_qs(urlparse(self.path).query)
            for name in ("key", "api_key", "site_token", "token"):
                if (qs.get(name) or [""])[0]:
                    return name
            return ""

        def _intake_tenant(self, data: Dict[str, Any]) -> str:
            """Tenant for public intake: site token in the POST body, else the session.

            Never accepts handl_pub_* Bearer keys or URL credentials — the site
            token is scoped to create-lead/intake and is not a data-plane Bearer.
            """
            site_token = (data.get("site_token") or "").strip()
            if site_token:
                return runtime.kill_switch.tenant_for_site_token(site_token)
            return self._tenant()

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

        def _oauth_login_page(self, ok: bool, email: str = "", message: str = "") -> str:
            """Landing page for /auth/oauth/callback. Sets handl_user, then returns to the app."""
            if ok:
                safe_email = json.dumps(email or "")
                return (
                    "<!doctype html><html><head><meta charset='utf-8'>"
                    "<meta http-equiv='refresh' content='1;url=/'>"
                    "<title>Signed in to Handl</title></head>"
                    "<body style='font-family:sans-serif;max-width:32rem;margin:3rem auto;padding:0 1rem;'>"
                    "<h1>Signed in</h1>"
                    "<p>You are signed in. Returning to Handl OS…</p>"
                    "<p><a href='/'>Continue to Handl OS</a></p>"
                    f"<script>try{{localStorage.setItem('handl_user', {safe_email});}}catch(e){{}}</script>"
                    "</body></html>"
                )
            from html import escape as _esc
            return (
                "<!doctype html><html><head><meta charset='utf-8'><title>Sign in failed</title></head>"
                "<body style='font-family:sans-serif;max-width:32rem;margin:3rem auto;padding:0 1rem;'>"
                f"<h1>Sign in failed</h1><p>{_esc(message or 'Sign in did not complete. Close this tab and try again.')}</p>"
                "<p><a href='/'>Back to Handl OS</a></p></body></html>"
            )

        def _handle_oauth_login_callback(self) -> None:
            """OAuth LOGIN callback: PKCE + single-use state, link/create by verified email."""
            qs = parse_qs(urlparse(self.path).query)
            code = (qs.get("code") or [""])[0]
            state = (qs.get("state") or [""])[0]
            pending = runtime.oauth.pop_pending(state) if state else None
            if not code or not pending or pending.get("kind") != "login":
                self._send_html(400, self._oauth_login_page(False, message="Sign in did not complete. Close this tab and try again."))
                return
            pid = (pending.get("provider") or "").strip().lower()
            if pid not in LOGIN_PROVIDER_IDS:
                self._send_html(400, self._oauth_login_page(False, message="Unknown sign-in provider."))
                return
            creds = runtime.oauth.get_app_credentials(pid)
            try:
                tok = exchange_code(
                    PROVIDER_BY_ID[pid],
                    creds.get("client_id", ""),
                    creds.get("client_secret", ""),
                    code,
                    pending.get("redirect", ""),
                    pending.get("verifier", ""),
                )
            except Exception:
                self._send_html(400, self._oauth_login_page(False, message="Sign in did not complete. Close this tab and try again."))
                return
            identity = {}
            try:
                identity = fetch_identity(pid, tok.get("access_token", "") or "")
            except Exception:
                identity = {}
            email = (identity.get("email") or "").strip().lower()
            if not email or not identity.get("email_verified"):
                self._send_html(400, self._oauth_login_page(False, message="Your provider did not share a verified email. Allow email access and try again."))
                return
            # HSEC-01: the admin identity is config-only; OAuth must never take it over.
            if email == runtime.config.admin_email.strip().lower():
                self._send_html(403, self._oauth_login_page(False, message="That email address is reserved."))
                return
            subject = identity.get("subject") or ""
            created = runtime.auth.get_user(email) is None
            if created:
                if not runtime.auth.create_user_oauth(email):
                    self._send_html(400, self._oauth_login_page(False, message="Could not create your account. Try again."))
                    return
                org_id = runtime.orgs.ensure_personal_org(email)
                runtime.orgs.promote_email_tenant(email, org_id)
                pre_granted = runtime.kill_switch.check(org_id)
                runtime.kill_switch.set_role(org_id, "owner")
                runtime.auth.set_user_role(email, "owner")
                runtime.auth.link_login_method(email, pid, subject)
                # Provider-verified email == the post-verify state of password signup.
                if not pre_granted.active:
                    runtime.kill_switch.start_trial(org_id, TRIAL_DAYS)
                    runtime.queue._log(org_id, "trial", f"TRIAL_STARTED:{TRIAL_DAYS}d")
                runtime.queue._log(org_id, org_id, "USER_SIGNUP_OAUTH")
            else:
                runtime.auth.link_login_method(email, pid, subject)
                org_id = runtime.orgs.resolve_tenant(email, ensure=True)
                runtime.queue._log(org_id or email, org_id or email, "USER_LOGIN_OAUTH")
            runtime.auth.clear_login_failures(email)
            session_id = runtime.auth.rotate_session(email)
            self._send_html(
                200,
                self._oauth_login_page(True, email=email),
                {"Set-Cookie": self._set_session_cookie(session_id)},
            )
            return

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
            # Read-through: sessions survive restart via SQLite.
            if dbmod.pop_expired_admin_session(runtime.db_path, token):
                runtime.admin_sessions[token] = time.time() + 3600
                return True
            return False

        def _user_role(self) -> str:
            """Role of the signed-in user in their org (owner|manager|rep|field-tech)."""
            ctx = self._session_context()
            role = ctx.get("role") or ""
            if role:
                return role
            return runtime.kill_switch.get_role(self._tenant())

        def _require_role(self, *allowed: str) -> bool:
            """Enforce owner|manager|rep|field-tech on sensitive routes."""
            tenant = self._tenant()
            if not (tenant or "").strip():
                self._send_json(401, {"error": "sign_in_required", "message": "Sign in to continue."})
                return False
            ctx = self._session_context()
            role = self._user_role()
            if allowed:
                min_rank = min(ROLE_RANK.get(a, 99) for a in allowed)
                if ROLE_RANK.get(normalize_role(role), 0) >= min_rank:
                    return True
                # Org member: org role is authoritative (no kill_switch fallback).
                if ctx.get("user_email"):
                    self._send_json(403, {
                        "error": "role_denied",
                        "message": f"Role '{role}' cannot perform this action. Requires: {', '.join(allowed)}.",
                        "role": role,
                        "required_roles": list(allowed),
                    })
                    return False
            try:
                runtime.kill_switch.require_role(tenant, *allowed)
            except PermissionError as exc:
                self._send_json(403, {
                    "error": "role_denied",
                    "message": str(exc),
                    "role": self._user_role(),
                    "required_roles": list(allowed),
                })
                return False
            return True

        def _require_pro(self, action: str) -> bool:
            """Free-for-few tier is read + limited triage; anything else needs Pro/trial."""
            tenant = self._tenant()
            reason = runtime.kill_switch.requires_upgrade(tenant, action)
            if reason is None:
                return True
            if reason == "free_tier_limited":
                self._send_json(402, {
                    "error": "free_tier_limited",
                    "message": "Free for few is read + limited triage. Upgrade to Handl Pro for queues, Relay, sequences, and live agent writes.",
                    "plan_tier": "free",
                    "checkout_url": checkout_url_for(tenant),
                })
                return False
            if not (tenant or "").strip():
                self._send_json(401, {"error": "sign_in_required", "message": "Sign in to continue."})
            else:
                self._send_json(402, {"error": f"KILL_SWITCH_ACTIVE: Tenant '{tenant}' blocked ({reason})."})
            return False

        def _can_read_pii(self, agent_id: str = "") -> bool:
            """Unsealing intake PII body/fields requires the read_pii capability."""
            tenant = self._tenant()
            if not (tenant or "").strip():
                return False
            aid = (agent_id or "").strip() or self._session_user() or tenant
            try:
                return bool(runtime.authority.has_scope(tenant, aid, CAP_READ_PII))
            except Exception:
                return False

        def _require_read_pii(self, agent_id: str = "") -> bool:
            """403 unless the actor holds read_pii."""
            if self._can_read_pii(agent_id):
                return True
            self._send_json(403, {
                "error": "read_pii_required",
                "message": "Unsealing intake PII requires the read_pii capability.",
                "capability": CAP_READ_PII,
            })
            return False

        def _visible_deals(self, deals: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
            """Org-scoped visibility: rep/field-tech see own (or unassigned); manager/owner see all."""
            ctx = self._session_context()
            user = ctx.get("user_email") or self._tenant()
            return filter_visible(self._user_role(), user, deals or [], owner_key="owner_email")

        def _visible_queue(self, items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
            ctx = self._session_context()
            user = ctx.get("user_email") or self._tenant()
            return filter_visible(self._user_role(), user, items or [], owner_key="owner_email")

        def _adoption_payload(self, tenant: str) -> Dict[str, Any]:
            signals = signals_from_runtime(runtime, tenant, tenant)
            return runtime.adoption.evaluate(tenant, signals)

        def _decorate_deal(self, tenant: str, deal: Dict[str, Any], mode: str = "live") -> Dict[str, Any]:
            """Attach delivery progress + second-chance flag for deal cards and Mission."""
            d = dict(deal or {})
            opp = (d.get("opportunity_id") or "").strip()
            d["delivery"] = runtime.delivery.progress(tenant, opp, mode=mode) if opp else {"label": "", "done": 0, "total": 0, "complete": False}
            sc = second_chance_flag(d)
            d["second_chance"] = sc
            d["is_second_chance"] = bool(sc)
            return d

        def _find_deal(self, tenant: str, opportunity_id: str) -> Optional[Dict[str, Any]]:
            opp = (opportunity_id or "").strip()
            for d in (runtime.pipeline_state(tenant).get("synced_opps") or []):
                if (d.get("opportunity_id") or "").strip() == opp:
                    return d
            return None

        def _after_human_approve(self, tenant: str, item: Any) -> Dict[str, Any]:
            """Style learning + continuous next-draft chain after a human approve."""
            style_applied = False
            chained = None
            try:
                text = getattr(item, "draft_text", "") or (item.get("draft_text") if isinstance(item, dict) else "") or ""
                tt = getattr(item, "task_type", "") or (item.get("task_type") if isinstance(item, dict) else "") or ""
                if text:
                    runtime.style_profiles.learn_from_draft(tenant, text, task_type=tt, source="approved")
                    style_applied = True
            except Exception:
                style_applied = False
            try:
                from autopilot import chain_next_after_approve

                chained = chain_next_after_approve(
                    tenant_id=tenant,
                    queue_item=item,
                    generate_draft=lambda tt, ctx, lang="en": runtime.generate_draft(tenant, tt, ctx, lang),
                    enqueue=runtime.queue.enqueue,
                    language="en",
                    sandbox=runtime.sandbox_on(tenant),
                )
            except Exception:
                chained = None
            return {"style_learned": style_applied, "chained": chained}

        def _whats_new(self) -> Dict[str, Any]:
            """What's New blurb for this build, listing enabled staged-rollout flags."""
            return {
                "version": HANDL_VERSION,
                "released": "v2.1.5 — exception-only daily digest: one needs-you surface, audited vetoes, no new send paths",
                "items": [
                    {"id": "daily_digest", "title": "Daily digest", "detail": "One summary of every needs-you item: counts by type, top items with recommended actions, deep links to the one-push screens."},
                    {"id": "exception_only_mode", "title": "Exception-only mode", "detail": "When on, Movement shows the digest as the primary needs-you surface. Individual items stay reachable. Auto/policy work keeps running silently."},
                    {"id": "digest_veto", "title": "Digest veto", "detail": "Dismiss or snooze a digest item out of the prompt lane. Audited. A veto never sends."},
                    {"id": "media_intake", "title": "Notes & template intake", "detail": "Pasted notes, photo text (OCR), and proposal templates land as sealed PII intake → structured deal context → drafts."},
                    {"id": "style_learning", "title": "Style learning", "detail": "Learns tone, sign-off, phrases, and timelines from your approved/edited drafts. Never invents facts."},
                    {"id": "template_fill", "title": "Template fill", "detail": "Fill uploaded proposal/estimate templates from deal context. Disclaimer lock preserved."},
                    {"id": "human_one_push_sms", "title": "Human one-push SMS", "detail": "Draft SMS, one-push approve → mock send. Audited, rate-limited, reversible only before provider handoff. Policy auto-send stays OFF."},
                    {"id": "continuous_inflow", "title": "Continuous inflow", "detail": "After approve/send, Handl enqueues the next recommended touch so the stream never idles."},
                    {"id": "proposal_followup", "title": "Proposal follow-up", "detail": "Draft-only proposal emails that quote deal facts only (never invented numbers), attach the proposal PDF as a file, and send only on explicit approval of that exact email. Edit requires re-approve."},
                    {"id": "delivery_handoff", "title": "Won → delivery handoff", "detail": "Permit, survey, install, PTO checklist opens when a deal is Won."},
                    {"id": "second_chance", "title": "Second Chance Leads", "detail": "Dormant and unbooked leads surface on Mission with a re-engage cadence."},
                    {"id": "trial_clock", "title": "14-day Pro preview", "detail": "New workspaces try Handl Pro for 14 days, then gate to Stripe."},
                    {"id": "feature_flags", "title": "Feature flags", "detail": "HANDL_FLAGS and per-tenant flags for staged rollout."},
                    {"id": "roles", "title": "Roles & visibility", "detail": "owner | manager | rep | field-tech with deal visibility groups."},
                ],
            }

        def _send_unauthorized(self) -> None:
            if not runtime.config.admin_token:
                self._send_json(401, {"error": "admin_not_configured"})
            else:
                self._send_json(401, {"error": "unauthorized_admin"})

        def _send_outreach(self, tenant: str, to_email: str, body_text: str) -> dict:
            """Send a drafted outreach message via the configured email provider.

            Returns {ok, provider, provider_id, error}. Never called unless policy allows.
            Fail-closed: missing provider credentials => provider_not_configured,
            nothing is sent (no silent mock fallback in production).
            Sequence/nurture outreach is commercial: CAN-SPAM footer applied,
            email opt-outs refuse the send.
            """
            from can_spam import EmailOptoutStore, apply_commercial_footer, list_unsubscribe_header

            pack = runtime.orgs.get_industry_pack(tenant)
            subject = __import__("industry_packs").outbound_subject(pack)
            optouts = EmailOptoutStore(db_path=runtime.db_path)
            if optouts.is_opted_out(tenant, to_email):
                runtime.queue._log(tenant, to_email, "OUTREACH_BLOCKED:email_opted_out")
                return {"ok": False, "provider": "none", "provider_id": "", "error": "email_opted_out"}
            body_text = apply_commercial_footer(
                body_text, kind="outreach", tenant_id=tenant, email=to_email
            )
            from delivery_providers import resolve_email_provider
            resolved = resolve_email_provider()
            if not resolved.get("ok"):
                result = resolved.get("result") or {}
                runtime.queue._log(tenant, to_email, f"OUTREACH_FAIL:{result.get('error') or 'provider_not_configured'}")
                return {
                    "ok": False,
                    "provider": result.get("provider") or "none",
                    "provider_id": "",
                    "error": result.get("error") or "provider_not_configured",
                }
            provider = resolved["instance"]
            try:
                metadata = {"tenant_id": tenant, "path": "outreach"}
                unsub = list_unsubscribe_header(tenant, to_email)
                if unsub:
                    metadata["list_unsubscribe"] = unsub
                sent = provider.send(
                    [to_email], subject, body_text,
                    metadata=metadata,
                )
                if sent.get("ok"):
                    runtime.queue._log(tenant, to_email, "OUTREACH_SENT")
                    return {"ok": True, "provider": sent.get("provider") or provider.name,
                            "provider_id": sent.get("provider_id") or "", "error": ""}
                runtime.queue._log(tenant, to_email, f"OUTREACH_FAIL:{sent.get('error') or 'send_failed'}")
                return {"ok": False, "provider": sent.get("provider") or provider.name,
                        "provider_id": "", "error": sent.get("error") or "send_failed"}
            except Exception as exc:
                return {"ok": False, "provider": getattr(provider, "name", "none"), "provider_id": "", "error": str(exc)}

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
            # Mutations are POST-only. GET must never write.
            _mutating = (
                "/helper/ask",
                "/authority/freeze",
                "/authority/policy",
                "/authority/rung/raise",
                "/authority/template/approve",
                "/authority/template/revoke",
                "/authority/complaint",
            )
            if self.path.split("?")[0] in _mutating:
                self._send_json(405, {"error": "method_not_allowed", "message": "Use POST for this endpoint."})
                return
            # CAN-SPAM unsubscribe links arrive as GET from email clients. Token-authenticated,
            # idempotent, scoped to one tenant+email — not an app state mutation.
            if self.path.split("?")[0] in ("/unsubscribe", "/unsubscribe/"):
                self._handle_unsubscribe()
                return
            if self.path == "/" or self.path.startswith("/?"):
                html = INDEX_HTML.replace("__HANDL_VERSION__", HANDL_VERSION).replace(
                    "__SEND_AUTH_CHIP__",
                    "Send authority ON · templates-only auto-send"
                    if SEND_AUTHORITY_ENABLED
                    else "Send authority OFF · one-push send",
                ).replace(
                    "__AI_CREDITS_LABEL__",
                    "Platform AI · credits enforced"
                    if platform_ai_enabled()
                    else "Bring your own AI key",
                ).replace("__AI_MODELS_JSON__", _ai_models_json())
                # Honest UI: sections behind a flag are not rendered when it is off.
                html = apply_feature_flags(html, runtime.kill_switch.enabled_flags(self._tenant()))
                body = self._html_with_nonce(html)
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
                    "description": "Autonomous sales operations: pipeline triage, sign-off queue.",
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
                if not user:
                    # Signed-out: bounce to the app (no auth surface to probe).
                    self.send_response(302)
                    self.send_header("Location", "/")
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    return
                if not ct_eq(user, runtime.config.admin_email.lower()):
                    # Authenticated non-admin: explicit forbid (acceptance 403).
                    self.send_response(403)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Cache-Control", "no-store")
                    body = b'{"error":"forbidden","message":"Owner Command Center is admin only."}'
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                from backup import warn_if_no_s3 as _warn_s3
                _bw = _warn_s3()
                _bw_html = (f'<div class="card" style="border-color:rgba(245,158,11,0.45);background:rgba(245,158,11,0.08);"><strong style="color:#f59e0b;">Off-box backup not configured</strong><br/><span style="color:#a1a1aa;font-size:12px;">{_bw}</span></div>' if _bw else '')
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
  " + _bw_html + "
  <div class="card" style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;">
    <input id="admEmail" type="email" placeholder="Admin Email (admin@handl.os)" />
    <input id="admPass" type="password" placeholder="Admin Password" />
    <button class="btn" data-action="admin-login">Admin Sign In</button>
    <input id="newTenant" type="text" placeholder="Tenant ID (e.g. rep-john)" />
    <button class="btn" data-action="owner-provision">+ Provision Active</button>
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
    <div><strong>${esc(maskEmail(t.tenant_id))}</strong> <span style="font-size:12px;color:#a1a1aa;">(${esc(t.plan)} · ${esc(t.reason)}${t.sandbox?' · <span style="color:#10b981;">Sandbox</span>':''})</span></div>
    <div style="display:flex;gap:6px;">
      <button class="btn btn-green ent-act" data-tenant="${esc(t.tenant_id)}" data-active="true" data-reason="active">Active</button>
      <button class="btn ent-act" data-tenant="${esc(t.tenant_id)}" data-active="true" data-reason="owner_override">Override</button>
      <button class="btn btn-amber ent-act" data-tenant="${esc(t.tenant_id)}" data-active="true" data-reason="past_due">Past Due</button>
      <button class="btn btn-red ent-act" data-tenant="${esc(t.tenant_id)}" data-active="false" data-reason="unpaid_subscription">Kill Switch</button>
      <button class="btn ${t.sandbox?'btn-green':'btn-ghost'} sbx-act" data-tenant="${esc(t.tenant_id)}" data-sandbox="${t.sandbox?'false':'true'}">${t.sandbox?'Exit sandbox':'Sandbox'}</button>
    </div></div>`).join(''):'<p style="color:#a1a1aa;">No subscribers yet.</p>';
}
document.addEventListener('click',(e)=>{const s=e.target.closest('.sbx-act');if(s){toggleSandbox(s.dataset.tenant,s.dataset.sandbox==='true');}});
async function toggleSandbox(tenant_id, enabled){
  if(!tenant_id) return;
  const r=await fetch('/admin/sandbox',{method:'POST',headers:hdrs(),body:JSON.stringify({tenant_id,sandbox:!!enabled})});
  const d=await r.json().catch(()=>({}));
  if(!r.ok){showMsg(d.message||'Sandbox toggle failed.',true);return;}
  showMsg(maskEmail(tenant_id)+(enabled?' is now in Sandbox mode.':' is back on live data.'),false);
  loadTenants();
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
const OWNER_ACTIONS = {
  'admin-login': () => adminLogin(),
  'owner-provision': () => {
    const input = document.getElementById('newTenant');
    if (input) setEnt(input.value, true, 'active');
  },
};
document.addEventListener('click', (e) => {
  const el = e.target.closest('[data-action]');
  if (!el) return;
  const fn = OWNER_ACTIONS[el.getAttribute('data-action')];
  if (typeof fn === 'function') fn(el, e);
});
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
                    owner_email = runtime.orgs.email_for_org(t.get("tenant_id", ""))
                    t["email"] = owner_email
                    t["has_login"] = runtime.auth.get_user(owner_email or t.get("tenant_id", "")) is not None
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
                    status = (parse_qs(urlparse(self.path).query).get("status") or [""])[0]
                self._send_json(200, {"tickets": runtime.queue.list_feedback_tickets(status)})
                return
            if self.path == "/org":
                # Org info for the signed-in member: id, name, pack, members, role.
                tenant = self._tenant()
                if not (tenant or "").strip():
                    self._send_json(401, {"error": "sign_in_required", "message": "Sign in to continue."})
                    return
                ctx = self._session_context()
                org = runtime.orgs.get_org(tenant) or {"id": tenant, "name": "", "industry_pack": runtime.orgs.get_industry_pack(tenant), "member_count": 0}
                st = runtime.kill_switch.check(tenant)
                self._send_json(200, {
                    "org_id": tenant,
                    "org": org,
                    "members": runtime.orgs.members(tenant),
                    "role": ctx.get("role") or self._user_role(),
                    "user_email": ctx.get("user_email", ""),
                    "industry_pack": runtime.orgs.get_industry_pack(tenant),
                    "seats": st.seats,
                    "seat_limit": runtime.orgs.seat_limit(st.plan, st.seats),
                    "plan_tier": st.plan_tier(),
                    "invites": runtime.orgs.invites_for_org(tenant) if self._user_role() in ("owner", "manager") else [],
                })
                return
            if self.path == "/org/pack":
                tenant = self._tenant()
                if not (tenant or "").strip():
                    self._send_json(401, {"error": "sign_in_required", "message": "Sign in to continue."})
                    return
                self._send_json(200, {
                    "org_id": tenant,
                    "industry_pack": runtime.orgs.get_industry_pack(tenant),
                })
                return
            if self.path == "/org/invites":
                tenant = self._tenant()
                if not (tenant or "").strip():
                    self._send_json(401, {"error": "sign_in_required", "message": "Sign in to continue."})
                    return
                self._send_json(200, {"invites": runtime.orgs.invites_for_org(tenant)})
                return
            if self.path == "/billing/status":
                tenant = self._tenant()
                snap = runtime.kill_switch.billing_snapshot(tenant)
                st = runtime.kill_switch.check(tenant)
                owner_email = self._tenant_email() or runtime.orgs.email_for_org(tenant or "")
                is_admin = bool(owner_email) and ct_eq(owner_email, runtime.config.admin_email.lower())
                # Hashed at rest: only a mask/fingerprint is shown — never the raw token.
                masked = runtime.kill_switch.api_key_masked(tenant) if tenant else ""
                site_masked = runtime.kill_switch.site_token_masked(tenant) if tenant else ""
                self._send_json(200, {
                    "tenant_id": st.tenant_id,
                    "email": owner_email,
                    "org_id": tenant,
                    "role": self._user_role(),
                    "active": st.active,
                    "plan": st.plan,
                    "reason": st.reason,
                    "is_admin": is_admin,
                    "sandbox": runtime.sandbox_on(tenant) if tenant else False,
                    "public_api_key_masked": masked,
                    "public_api_key_last4": masked[-4:] if masked else "",
                    "site_token_masked": site_masked,
                    "site_token_last4": site_masked[-4:] if site_masked else "",
                    "checkout_url": checkout_url_for(owner_email or tenant) if tenant else "",
                    **snap,
                })
                return
            if self.path == "/billing/api_key":
                tenant = self._tenant()
                if not (tenant or "").strip():
                    self._send_json(401, {"error": "sign_in_required", "message": "Sign in to continue."})
                    return
                # Raw token is shown once at creation; later reads require rotate.
                raw = runtime.kill_switch.issue_api_key(tenant)
                if raw:
                    self._send_json(200, {
                        "public_api_key": raw,
                        "public_api_key_masked": runtime.kill_switch.api_key_masked(tenant),
                        "shown_once": True,
                    })
                    return
                self._send_json(200, {
                    "public_api_key": "",
                    "public_api_key_masked": runtime.kill_switch.api_key_masked(tenant),
                    "shown_once": False,
                    "message": "API key already issued. Rotate to reveal a new raw key.",
                })
                return
            if self.path == "/billing/site_token":
                tenant = self._tenant()
                if not (tenant or "").strip():
                    self._send_json(401, {"error": "sign_in_required", "message": "Sign in to continue."})
                    return
                token = runtime.kill_switch.issue_site_token(tenant)
                payload = {
                    "site_token": token,
                    "site_token_masked": runtime.kill_switch.site_token_masked(tenant),
                    "shown_once": bool(token),
                    "embed_hint": "Send this token in the POST body as site_token (never in the URL). It can only create leads via /intake and /intake/agent.",
                }
                if not token:
                    payload["message"] = "Site token already issued. Rotate to reveal a new raw token."
                self._send_json(200, payload)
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
                if not self._require_admin():
                    self._send_unauthorized()
                    return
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
            if self.path == "/auth/oauth/providers":
                # Honest UI: only claim "Sign in with ..." when a client id is configured.
                items = []
                for pid in LOGIN_PROVIDER_IDS:
                    name = "Google" if pid == "google" else "Microsoft"
                    creds = runtime.oauth.get_app_credentials(pid)
                    configured = bool(creds.get("client_id"))
                    items.append({
                        "id": pid,
                        "name": name,
                        "configured": configured,
                        "action_label": f"Sign in with {name}" if configured else "Coming soon",
                    })
                self._send_json(200, {"providers": items})
                return

            if self.path.split("?")[0] == "/auth/oauth/start":
                qs = parse_qs(urlparse(self.path).query)
                pid = (qs.get("provider") or [""])[0].strip().lower()
                if pid not in LOGIN_PROVIDER_IDS:
                    self._send_json(404, {"error": "unknown_provider", "message": "Unknown sign-in provider."})
                    return
                creds = runtime.oauth.get_app_credentials(pid)
                if not creds.get("client_id"):
                    self._send_json(400, {
                        "error": "oauth_app_not_configured",
                        "message": "Sign in with this provider is not configured yet.",
                    })
                    return
                if not runtime.rate.allow(f"oauth_login_start:{self._client_key()}", 20, 300):
                    self._send_json(429, {"error": "rate_limited", "message": "Too many sign-in attempts. Try again later."})
                    return
                host = os.environ.get("HANDL_PUBLIC_ORIGIN", "").strip()
                if not host or host == "*":
                    host = runtime.config.allowed_origin.rstrip("/")
                redirect = host + "/auth/oauth/callback"
                state = secrets.token_urlsafe(24)
                pkce = new_pkce()
                # Single-use state: pop_pending consumes it. Kind separates login from data sync.
                runtime.oauth.save_pending(state, {
                    "kind": "login",
                    "provider": pid,
                    "verifier": pkce["verifier"],
                    "redirect": redirect,
                })
                url = build_login_authorize_url(pid, creds["client_id"], redirect, state, pkce)
                self._send_json(200, {"authorize_url": url, "state": state})
                return

            if self.path.split("?")[0] == "/auth/oauth/callback":
                self._handle_oauth_login_callback()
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
                        "auth_mode": "OAuth2 · read-only sync" if creds.get("client_id") else "OAuth2 · admin must add client ID",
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

            if self.path == "/trust":
                self._send_json(200, {
                    "name": "Handl OS",
                    "trust_center_version": "2026-12",
                    "posture": {
                        "encryption_at_rest": "encrypt-then-MAC (HMAC-SHA256 keystream + HMAC tag) plus owner-only 0600 data directory",
                        "encryption_in_transit": "TLS (HTTPS) in production with HSTS enabled",
                        "tenant_isolation": "Every query is tenant-scoped; API keys are bound to a single tenant",
                        "authentication": "Email/password with PBKDF2-HMAC-SHA256, session rotation, and login rate limits",
                        "admin_access": "Config-only admin identity; admin tokens are scoped and expiring",
                        "secrets": "No secrets in client HTML; keys hashed at rest",
                        "backup": "Daily local snapshots with 14-day retention; S3 off-box upload when HANDL_BACKUP_S3_* is set",
                        "audit": "Append-only audit stream for auth, OAuth, billing, admin, and agent writes",
                        "compliance": "Outbound proposal/estimate drafts keep mandatory site-survey / AHJ disclaimers",
                    },
                    "ai_privacy": {
                        "training": "We never train models on your CRM or mail data.",
                        "processing": "Drafts use your connected model provider or local templates; data stays in your workspace.",
                    },
                    "subprocessors": [
                        {"name": "Stripe", "purpose": "Billing"},
                        {"name": "Your chosen AI provider (OpenAI / Anthropic / Google / xAI)", "purpose": "Optional draft generation"},
                    ],
                    "uptime_target": "99.5% monthly for Handl cloud sync",
                    "dpa": "Standard DPA available on request via the security contact",
                    "security_contact": "security@handl.example",
                })
                return

            if self.path.split("?")[0] == "/intake":
                intake_html = self._html_with_nonce(self._intake_page())
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(intake_html)))
                self.end_headers()
                self.wfile.write(intake_html)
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
                mode = runtime.queue_mode(tenant)
                items = self._visible_queue(runtime.queue.list_items(tenant, mode=mode))
                self._send_json(200, {
                    "items": items,
                    "mode": mode,
                    "sandbox": mode == "sandbox",
                    "role": self._user_role(),
                })
                return
            if self.path == "/sequences":
                state = runtime.pipeline_state(tenant)
                self._send_json(200, {
                    "sequences": runtime.sequences.list_sequences(tenant),
                    "enrollments": runtime.sequences.list_enrollments(tenant),
                    "steps": runtime.sequences.list_steps(tenant),
                    "sandbox": runtime.sandbox_on(tenant),
                    "opportunity_ids": [o.get("opportunity_id", "") for o in state.get("synced_opps") or []],
                })
                return
            if self.path.startswith("/oauth/callback"):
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
                log = runtime.queue.list_audit(tenant, limit=200)
                agent_actions = runtime.agents.list_actions(tenant, limit=100)
                authority_rows = runtime.authority.list_audit(tenant, limit=100)
                merged = log + [{**a, "item_id": a.get("agent_id", ""), "action": f"AGENT_{a.get('action', '')}", "category": "agent"} for a in agent_actions]
                merged += [{
                    "timestamp": a.get("ts", ""),
                    "tenant_id": a.get("tenant_id", tenant),
                    "item_id": a.get("agent_id", ""),
                    "action": f"AUTH_{a.get('action','').upper()}",
                    "category": "authority",
                    "authority_state": a.get("authority_state"),
                    "reversible": a.get("reversible"),
                    "reversibility": a.get("reversibility"),
                    "audit_id": a.get("audit_id"),
                    "detail": a.get("detail"),
                } for a in authority_rows]
                merged.sort(key=lambda e: e.get("timestamp") or "", reverse=True)
                categories = {}
                for e in merged:
                    cat = e.get("category") or "other"
                    categories[cat] = categories.get(cat, 0) + 1
                self._send_json(200, {
                    "log": merged[:200],
                    "categories": categories,
                    "count": len(merged),
                    "authority_chain": runtime.authority.verify_audit_chain(tenant),
                })
                return
            if self.path == "/agents":
                agents = runtime.agents.list_agents(tenant)
                self._send_json(200, {
                    "agents": agents,
                    "recent_actions": runtime.agents.list_actions(tenant, limit=20),
                    "scope": runtime.kill_switch.get_agent_scope(tenant),
                })
                return
            if self.path == "/agents/actions":
                self._send_json(200, {"actions": runtime.agents.list_actions(tenant, limit=50)})
                return
            if self.path == "/account/scope":
                agent_id = (parse_qs(urlparse(self.path).query).get("agent_id") or [""])[0].strip()
                payload = {
                    "scope": runtime.kill_switch.get_agent_scope(tenant),
                    "valid_scopes": list(VALID_AGENT_SCOPES),
                    "default": DEFAULT_AGENT_SCOPE,
                    "send_authority_enabled": SEND_AUTHORITY_ENABLED,
                }
                if agent_id:
                    payload["agent_id"] = agent_id
                    payload["capabilities"] = runtime.authority.get_scopes(tenant, agent_id)
                    payload["frozen"] = runtime.authority.is_frozen(tenant, agent_id)
                    payload["rung"] = runtime.authority.get_rung(tenant, agent_id)
                self._send_json(200, payload)
                return
            if self.path == "/account/credits":
                self._send_json(200, runtime.kill_switch.credit_summary(tenant))
                return
            if self.path == "/authority/scopes":
                if not self._require_role("owner", "manager"):
                    return
                agent_id = (parse_qs(urlparse(self.path).query).get("agent_id") or [""])[0].strip()
                agents = {}
                for a in runtime.agents.list_agents(tenant):
                    aid = a.get("id") or a.get("agent_id") or ""
                    if not aid:
                        continue
                    if agent_id and aid != agent_id:
                        continue
                    agents[aid] = {
                        "agent_id": aid,
                        "capabilities": runtime.authority.get_scopes(tenant, aid),
                        "frozen": runtime.authority.is_frozen(tenant, aid),
                        "rung": runtime.authority.get_rung(tenant, aid),
                    }
                self._send_json(200, {
                    "agents": agents,
                    "grantable_capabilities": list(GRANTABLE_CAPABILITIES),
                    "valid_capabilities": list(VALID_CAPABILITIES),
                    "send_caps": ["send_policy", "send_exception"],
                    "send_authority_enabled": SEND_AUTHORITY_ENABLED,
                })
                return
            if self.path == "/authority/audit":
                if not self._require_role("owner", "manager"):
                    return
                qs = parse_qs(urlparse(self.path).query)
                limit = int((qs.get("limit") or ["200"])[0] or 200)
                rows = runtime.authority.list_audit(tenant, limit=limit)
                chain = runtime.authority.verify_audit_chain(tenant)
                self._send_json(200, {"log": rows, "chain": chain, "count": len(rows)})
                return
            if self.path == "/movement":
                # First-class Movement screen data: itemized process streams.
                payload = runtime.movement_payload(tenant)
                self._send_json(200, payload)
                return
            if self.path == "/digest":
                # On-demand exception-only digest (daily surface, live counts).
                self._send_json(200, runtime.digest_payload(tenant))
                return
            if self.path == "/authority/movement":
                if not self._require_role("owner", "manager"):
                    return
                # Full movement payload + legacy audit items for older clients.
                payload = runtime.movement_payload(tenant)
                rows = runtime.authority.list_audit(tenant, limit=100)
                items = []
                for r in rows:
                    items.append({
                        "id": r.get("audit_id"),
                        "ts": r.get("ts"),
                        "agent_id": r.get("agent_id"),
                        "action": r.get("action"),
                        "authority_state": r.get("authority_state"),
                        "reversible": r.get("reversible"),
                        "reversibility": r.get("reversibility"),
                        "detail": r.get("detail"),
                        "policy_clause": r.get("policy_clause"),
                    })
                payload["items"] = items
                payload["count"] = len(items)
                self._send_json(200, payload)
                return
            if self.path == "/account/flags":
                self._send_json(200, {
                    "flags": runtime.kill_switch.enabled_flags(tenant),
                    "tenant_flags": runtime.kill_switch.tenant_flags(tenant),
                    "global_flags": runtime.kill_switch.global_flags(),
                    "known_flags": list(KNOWN_FLAGS),
                })
                return
            if self.path == "/account/security":
                # Owner/manager only: SSO is a documented integration point, not a half-built IdP.
                if not self._require_role("owner", "manager"):
                    return
                sec = runtime.kill_switch.security_flags(tenant)
                user_email = self._session_context().get("user_email") or ""
                self._send_json(200, {
                    **sec,
                    "role": self._user_role(),
                    "valid_roles": list(VALID_ROLES),
                    "active_sessions": runtime.auth.count_sessions(tenant),
                    "failed_login_lock_seconds": 15 * 60,
                    "session_ttl_days": 7,
                    "login_methods": runtime.auth.list_login_methods(user_email) if user_email else [],
                    "has_password": runtime.auth.has_password(user_email) if user_email else False,
                })
                return
            if self.path == "/whatsnew":
                self._send_json(200, self._whats_new())
                return
            if self.path == "/mission":
                pipe = runtime.pipeline_state(tenant)
                qmode = runtime.queue_mode(tenant)
                brief = pipe.get("last_brief") or {}
                do_first_all = pipe.get("synced_opps") or []
                # Phase C: attach delivery progress + second-chance flags to every deal.
                decorated_all = [self._decorate_deal(tenant, d, qmode) for d in do_first_all]
                # Visibility groups: rep/field-tech see own deals; manager/owner see all.
                do_first = self._visible_deals(decorated_all)
                cold_stalled = [d for d in do_first if d.get("is_cold_or_stalled") or any((c or {}).get("code") in ("stalled", "cold", "cooling") for c in (d.get("cues") or []))]
                second_chance = [d for d in do_first if d.get("is_second_chance")]
                delivery_board = [
                    {
                        "opportunity_id": d.get("opportunity_id", ""),
                        "name": d.get("name", ""),
                        "stage": d.get("stage", ""),
                        "delivery": d.get("delivery") or {},
                    }
                    for d in do_first
                    if (d.get("delivery") or {}).get("label")
                ]
                next_actions = []
                for d in do_first:
                    na = d.get("next_action") or {}
                    next_actions.append({
                        "opportunity_id": d.get("opportunity_id", ""),
                        "name": d.get("name", ""),
                        "action": na.get("action", "Review deal"),
                        "agent": na.get("agent", "hygiene"),
                        "why": na.get("why", ""),
                    })
                recent = runtime.queue.list_recent_decisions(tenant, limit=8)
                items = self._visible_queue(runtime.queue.list_items(tenant, mode=qmode))
                captured_mail = runtime.queue.list_captured(tenant, source="mail", limit=1, mode=qmode)
                captured_any = runtime.queue.list_captured(tenant, limit=1, mode=qmode)
                plugins = runtime.integrations.list_plugins(tenant)
                connected = [p for p in plugins if p.get("connected")]
                has_pipeline = bool(runtime.pipelines.get(tenant)) or bool(brief.get("total_opportunities"))
                has_sync = bool(captured_any) or bool(connected)
                has_triage = bool(brief) or bool(do_first)
                has_queue = bool(items)
                has_approved = any(i.get("status") in ("APPROVED", "SENT") for i in items)
                checklist = {
                    "steps": [
                        {
                            "id": "import",
                            "title": "Import your pipeline",
                            "detail": "Paste a Salesforce CSV or start desktop sync.",
                            "done": bool(has_pipeline),
                            "cta": "Open CSV",
                            "cta_action": "open-csv-input",
                        },
                        {
                            "id": "connect",
                            "title": "Connect inbox or tech stack",
                            "detail": "Live sync or Mail capture unlocks intake and context.",
                            "done": bool(has_sync or captured_mail),
                            "cta": "Tech Stack",
                            "cta_action": "show-plugins",
                        },
                        {
                            "id": "triage",
                            "title": "Run first triage",
                            "detail": "Score health and surface do-first work.",
                            "done": bool(has_triage),
                            "cta": "Sync & Run",
                            "cta_action": "run-triage",
                        },
                        {
                            "id": "review",
                            "title": "Review your first draft",
                            "detail": "Edit before approve — every write stays reversible.",
                            "done": bool(has_queue),
                            "cta": "Sign-Off Queue",
                            "cta_action": "show-queue",
                        },
                        {
                            "id": "approve",
                            "title": "Approve or send one outreach",
                            "detail": "Close the loop on your first autonomous draft.",
                            "done": bool(has_approved),
                            "cta": "Open Queue",
                            "cta_action": "show-queue",
                        },
                    ],
                }
                adoption = self._adoption_payload(tenant)
                st = runtime.kill_switch.check(tenant)
                self._send_json(200, {
                    "do_first": do_first,
                    "do_first_count": brief.get("do_first_count", len(do_first)),
                    "total_opportunities": brief.get("total_opportunities", 0),
                    "cold_stalled": cold_stalled,
                    "second_chance": second_chance,
                    "delivery_board": delivery_board,
                    "next_actions": next_actions[:8],
                    "recent_approvals": recent,
                    "checklist": checklist,
                    "agents": runtime.agents.list_agents(tenant),
                    "scope": runtime.kill_switch.get_agent_scope(tenant),
                    "sandbox": qmode == "sandbox",
                    "mode": qmode,
                    "adoption": adoption,
                    "role": self._user_role(),
                    "trial_active": st.plan_tier() == "trial" and st.active,
                    "trial_days_left": st.trial_days_left(),
                    "plan_tier": st.plan_tier(),
                    "whats_new": self._whats_new(),
                    "visibility": {
                        "role": self._user_role(),
                        "rule": "rep and field-tech see own or unassigned deals; manager and owner see all",
                        "hidden_count": max(0, len(do_first_all) - len(do_first)),
                    },
                })
                return
            if self.path == "/triage/summary":
                brief = runtime.pipeline_state(tenant).get("last_brief") or {"total_opportunities": 0, "do_first_count": 0}
                trend = runtime.brief_history.get(tenant, []) if not runtime.sandbox_on(tenant) else []
                self._send_json(200, {
                    **brief,
                    "trend": trend,
                    "sandbox": runtime.sandbox_on(tenant),
                })
                return
            if self.path == "/mailbox":
                qmode = runtime.queue_mode(tenant)
                msgs = runtime.queue.list_captured(tenant, source="mail", limit=80, mode=qmode)
                if not msgs:
                    msgs = [m for m in runtime.queue.list_captured(tenant, limit=200, mode=qmode) if "mail" in (m.get("source") or "") or "@" in (m.get("row") or "")]
                self._send_json(200, {"messages": msgs, "sandbox": qmode == "sandbox"})
                return
            if self.path == "/pipeline":
                qmode = runtime.queue_mode(tenant)
                rows = runtime.queue.list_captured(tenant, limit=200, mode=qmode)
                rows = [r for r in rows if r.get("source") != "mail"]
                pipe = runtime.pipeline_state(tenant)
                deals = self._visible_deals([self._decorate_deal(tenant, d, qmode) for d in (pipe.get("synced_opps") or [])])
                self._send_json(200, {
                    "rows": rows,
                    "brief": pipe.get("last_brief") or {},
                    "deals": deals,
                    "sandbox": qmode == "sandbox",
                    "mode": qmode,
                    "role": self._user_role(),
                })
                return
            if self.path.split("?")[0] == "/stale-pipeline/presets":
                st = runtime.kill_switch.check(tenant)
                locked = runtime.kill_switch.requires_upgrade(tenant, "stale_pipeline") is not None
                self._send_json(200, {
                    "presets": runtime.stale.list_presets(tenant),
                    "default_filters": default_filters(),
                    "default_stale_days": DEFAULT_STALE_DAYS,
                    "locked": locked,
                    "plan_tier": st.plan_tier() if hasattr(st, "plan_tier") else st.plan,
                    "read_only": True,
                })
                return
            if self.path.split("?")[0] == "/stale-pipeline/report":
                report = runtime.stale_reports.get(tenant)
                self._send_json(200, {
                    "has_report": bool(report),
                    "report": report or None,
                    "read_only": True,
                })
                return
            if self.path.split("?")[0] == "/stale-pipeline/export":
                if not self._require_pro("stale_pipeline_export"):
                    return
                report = runtime.stale_reports.get(tenant)
                if not report:
                    self._send_json(409, {
                        "error": "stale_report_required",
                        "message": "Generate a stale pipeline report before exporting.",
                    })
                    return
                qs = parse_qs(urlparse(self.path).query)
                fmt = ((qs.get("format") or ["xlsx"])[0] or "xlsx").strip().lower()
                rep = ((qs.get("rep") or [""])[0] or "").strip()
                if fmt not in ("xlsx", "pdf"):
                    self._send_json(400, {"error": "invalid_format", "message": "format must be xlsx or pdf."})
                    return
                if rep and not any(report_rows_for_rep(report, rep)):
                    self._send_json(404, {"error": "rep_not_found", "message": f"No stale rows for rep '{rep}'."})
                    return
                try:
                    blob = report_to_xlsx(report, rep) if fmt == "xlsx" else report_to_pdf(report, rep)
                except Exception:
                    self._send_json(500, {"error": "export_failed", "message": "Could not build the export."})
                    return
                safe = "".join(ch if ch.isalnum() or ch in ("-", "_") else "-" for ch in (rep or "all"))
                filename = f"handl-stale-pipeline-{safe}.{fmt}"
                content_type = (
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
                    if fmt == "xlsx" else "application/pdf"
                )
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(blob)))
                self.end_headers()
                self.wfile.write(blob)
                return
            if self.path.startswith("/delivery"):
                get_path = self.path.split("?", 1)[0].rstrip("/")
                if get_path != "/delivery":
                    self._send_json(404, {"error": "not_found"})
                    return
                qmode = runtime.queue_mode(tenant)
                qs = parse_qs(urlparse(self.path).query)
                opp = (qs.get("opportunity_id") or [""])[0].strip()
                if not opp:
                    self._send_json(400, {"error": "invalid_request", "message": "opportunity_id is required."})
                    return
                cl = runtime.delivery.get(tenant, opp, mode=qmode)
                self._send_json(200, {
                    "checklist": cl,
                    "progress": runtime.delivery.progress(tenant, opp, mode=qmode),
                    "mode": qmode,
                })
                return
            if self.path.startswith("/deals/") and self.path.endswith("/brief"):
                get_path = self.path.split("?", 1)[0]
                raw = get_path[len("/deals/"):]
                opp = raw[: raw.find("/brief")] if "/brief" in raw else ""
                opp = opp.strip().strip("/")
                if not opp:
                    self._send_json(400, {"error": "invalid_request", "message": "opportunity_id is required."})
                    return
                qmode = runtime.queue_mode(tenant)
                deal = self._find_deal(tenant, opp)
                if not deal:
                    self._send_json(404, {"error": "not_found", "message": f"No deal '{opp}' in the current pipeline."})
                    return
                decorated = self._decorate_deal(tenant, deal, qmode)
                queue_items = [
                    i for i in runtime.queue.list_items(tenant, mode=qmode)
                    if (i.get("opportunity_id") or "") == opp
                ]
                delivery = runtime.delivery.get(tenant, opp, mode=qmode)
                brief = deal_brief(decorated, queue_items=queue_items, delivery=delivery)
                self._send_json(200, {"brief": brief, "mode": qmode})
                return
            if self.path == "/mail/intake":
                if not runtime.config.allow_mail_intake:
                    self._send_json(404, {"error": "not_found"})
                    return
                self._send_json(200, fetch_local_inbox())
                return
            # ---- Vision end-scope: sealed intake + style + template (read) ----
            if self.path == "/intake/media":
                kind = (parse_qs(urlparse(self.path).query).get("kind") or [""])[0]
                items = runtime.media_intake.list(tenant, kind=kind, limit=100)
                self._send_json(200, {"items": items, "count": len(items), "retention_days": {
                    "audio": runtime.media_intake.retention_days_for(KIND_AUDIO, tenant),
                    "photo": runtime.media_intake.retention_days_for(KIND_PHOTO, tenant),
                    "template": runtime.media_intake.retention_days_for(KIND_TEMPLATE, tenant),
                }, "retention": runtime.media_intake.get_retention_days(tenant)})
                return
            if self.path.startswith("/intake/media/"):
                # Metadata is always safe. ?unseal=1 requires read_pii and audits.
                raw_path = self.path.split("?")[0]
                item_id = raw_path[len("/intake/media/"):]
                qs = parse_qs(urlparse(self.path).query)
                want_unseal = (qs.get("unseal") or [""])[0] in ("1", "true", "yes")
                agent_id = (qs.get("agent_id") or [""])[0].strip()
                if want_unseal:
                    if not self._require_read_pii(agent_id):
                        return
                try:
                    rec = runtime.media_intake.get(
                        tenant, item_id,
                        unseal_body=want_unseal,
                        has_read_pii=True if want_unseal else None,
                    )
                except PermissionError:
                    self._send_json(403, {
                        "error": "read_pii_required",
                        "message": "Unsealing intake PII requires the read_pii capability.",
                        "capability": CAP_READ_PII,
                    })
                    return
                if not rec:
                    self._send_json(404, {"error": "not_found"})
                    return
                if want_unseal:
                    try:
                        runtime.authority.append_audit(
                            tenant_id=tenant, agent_id=agent_id or tenant, action="intake_pii_unsealed",
                            authority_state=AUTH_GATED, policy_clause="read_pii_capability",
                            before={"item_id": item_id}, after={"unsealed": True},
                            reversibility="reversible", reversible=True, actor=tenant,
                            detail="Intake media PII unsealed via read_pii capability",
                        )
                    except Exception:
                        pass
                self._send_json(200, {"item": rec, "unsealed": bool(want_unseal)})
                return
            if self.path == "/style":
                prof = runtime.style_profiles.profile(tenant)
                self._send_json(200, {
                    "profile": prof,
                    "summary": style_summary(prof),
                    "sample_count": runtime.style_profiles.sample_count(tenant),
                    "send_authority_enabled": SEND_AUTHORITY_ENABLED,
                })
                return
            if self.path.split("?")[0] == "/proposal-followup":
                mode = runtime.queue_mode(tenant)
                self._send_json(200, {
                    "items": runtime.proposal_followups.list(tenant, mode=mode),
                    "company_profile": runtime.proposal_followups.company_profile(tenant),
                    "mode": mode,
                    "send_authority_enabled": SEND_AUTHORITY_ENABLED,
                })
                return
            if self.path.startswith("/proposal-followup/"):
                item_id = self.path.split("?")[0].split("/")[2]
                try:
                    rec = runtime.proposal_followups.get(tenant, item_id)
                except KeyError:
                    self._send_json(404, {"error": "not_found", "message": "Proposal follow-up not found."})
                    return
                self._send_json(200, {
                    "item": rec,
                    "screen": proposal_screen(rec),
                    "send_authority_enabled": SEND_AUTHORITY_ENABLED,
                })
                return
            self._send_json(404, {"error": "not_found"})

        def do_POST(self) -> None:
            # Token-authenticated one-click unsubscribe (List-Unsubscribe-Post).
            # Allowed cross-origin: the HMAC token is the auth, not a session cookie.
            if self.path.split("?")[0] in ("/unsubscribe", "/unsubscribe/"):
                self._handle_unsubscribe()
                return
            # Phase 6: the extension's /import/page POST is the one cross-origin
            # path the CSRF gate allows — Bearer handl_pub_* key, never a cookie.
            ext_tenant = self._extension_import_tenant()
            if not ext_tenant and not self._origin_allowed():
                self._send_json(403, {"error": "origin_not_allowed", "message": "Cross-origin requests are not permitted."})
                return
            tenant = ext_tenant or self._tenant()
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
                if len(password) < MIN_PASSWORD_LENGTH:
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
                entry = runtime.override_codes.get(override_code) or dbmod.peek_override_code(runtime.db_path, override_code)
                bound_ok = bool(entry) and entry.get("expires_at", 0) > time.time() and entry.get("email") == email
                is_override = bool(override_code and runtime.config.override_code and ct_eq(override_code, runtime.config.override_code)) or bound_ok
                if override_code and not is_override:
                    self._send_json(403, {"error": "invalid_override_code", "message": "That override code is not valid."})
                    return
                if bound_ok:
                    del runtime.override_codes[override_code]
                # Phase 4: personal org is the tenant key; promote any pre-granted email rows.
                org_id = runtime.orgs.ensure_personal_org(email)
                runtime.orgs.promote_email_tenant(email, org_id)
                pre_granted = runtime.kill_switch.check(org_id)
                already_pro = bool(pre_granted.active)
                runtime.auth.create_user(email, password)
                if is_override:
                    runtime.kill_switch.set_status(org_id, True, "pro", "owner_override")
                    runtime.queue._log(org_id, org_id, "USER_SIGNUP_OVERRIDE")
                    session_id = runtime.auth.create_session(email)
                    self._send_json(200, {"authenticated": True, "email": email, "org_id": org_id, "override": True, "active": True}, {"Set-Cookie": self._set_session_cookie(session_id)})
                    return
                session_id = runtime.auth.create_session(email)
                if already_pro:
                    runtime.queue._log(org_id, org_id, "USER_SIGNUP_PREGRANTED")
                    self._send_json(200, {
                        "authenticated": True,
                        "email": email,
                        "org_id": org_id,
                        "override": False,
                        "active": True,
                        "verification_required": False,
                        "message": "You're in — your workspace already has Handl Pro.",
                    }, {"Set-Cookie": self._set_session_cookie(session_id)})
                    return
                # Phase B2 trial starts only after email verification (HANDL_REQUIRE_EMAIL_VERIFY).
                runtime.kill_switch.set_role(org_id, "owner")
                runtime.auth.set_user_role(email, "owner")
                code6 = runtime.auth.issue_verify_code(email)
                delivered = self._deliver_verify_code(email, code6)
                runtime.queue._log(org_id, org_id, "USER_SIGNUP")
                if email_verify_required():
                    runtime.kill_switch.set_status(org_id, False, "none", "pending_verification")
                    resp = {
                        "authenticated": True,
                        "email": email,
                        "org_id": org_id,
                        "override": False,
                        "active": False,
                        "plan": "none",
                        "plan_tier": "none",
                        "trial": False,
                        "trial_expires_at": None,
                        "trial_days_left": 0,
                        "role": "owner",
                        "verification_required": True,
                        "checkout_url": checkout_url_for(email),
                        "delivery": delivered,
                        "message": (
                            "Check your email for a 6-digit code. "
                            f"Your {TRIAL_DAYS}-day Handl Pro preview starts after you verify."
                        ),
                    }
                else:
                    # Local dev shortcut (HANDL_REQUIRE_EMAIL_VERIFY=0): trial immediately.
                    trial_st = runtime.kill_switch.start_trial(org_id, TRIAL_DAYS)
                    runtime.queue._log(org_id, "trial", f"TRIAL_STARTED:{TRIAL_DAYS}d")
                    resp = {
                        "authenticated": True,
                        "email": email,
                        "org_id": org_id,
                        "override": False,
                        "active": True,
                        "plan": "trial",
                        "plan_tier": "trial",
                        "trial": True,
                        "trial_expires_at": trial_st.trial_expires_at,
                        "trial_days_left": trial_st.trial_days_left(),
                        "role": "owner",
                        "verification_required": False,
                        "checkout_url": checkout_url_for(email),
                        "delivery": delivered,
                        "message": (
                            f"Your {TRIAL_DAYS}-day Handl Pro preview has started. "
                            "Complete checkout before it ends to keep Pro actions."
                        ),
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
                org_id = runtime.orgs.resolve_tenant(email, ensure=True)
                st = runtime.kill_switch.check(org_id)
                runtime.queue._log(org_id, org_id, "USER_VERIFIED")
                trial_st = None
                if email_verify_required() and not st.active:
                    # Trial starts only after the 6-digit code is verified.
                    runtime.kill_switch.set_role(org_id, "owner")
                    trial_st = runtime.kill_switch.start_trial(org_id, TRIAL_DAYS)
                    runtime.queue._log(org_id, "trial", f"TRIAL_STARTED:{TRIAL_DAYS}d")
                elif st.reason in ("pending_verification", "subscription_not_found"):
                    runtime.kill_switch.set_status(org_id, False, "pro", "pending_payment")
                resp = {
                    "verified": True,
                    "email": email,
                    "org_id": org_id,
                    "checkout_url": checkout_url_for(email),
                    "message": (
                        f"Email verified. Your {TRIAL_DAYS}-day Handl Pro preview has started."
                        if trial_st is not None
                        else "Email verified. Complete checkout to activate your subscription, then sign in."
                    ),
                }
                if trial_st is not None:
                    resp.update({
                        "active": True,
                        "plan": "trial",
                        "plan_tier": "trial",
                        "trial": True,
                        "trial_expires_at": trial_st.trial_expires_at,
                        "trial_days_left": trial_st.trial_days_left(),
                    })
                self._send_json(200, resp)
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
                entry = runtime.override_codes.get(code) or dbmod.peek_override_code(runtime.db_path, code)
                user_email = self._session_context().get("user_email") or tenant
                bound_ok = bool(entry) and entry.get("expires_at", 0) > time.time() and entry.get("email") == user_email.lower()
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
                # Failed-login lockout hook (real counter + timed lock; no fake 2FA).
                lock_remaining = runtime.auth.is_locked_out(email)
                if lock_remaining > 0:
                    self._send_json(403, {
                        "error": "account_locked",
                        "message": "Too many failed sign-in attempts. Try again in a few minutes.",
                        "retry_after_seconds": int(lock_remaining) + 1,
                    })
                    return
                # API keys are hashed at rest and issued on first /billing/api_key fetch.
                if not is_admin_login and not runtime.auth.verify_login(email, password):
                    runtime.auth.record_login_failure(email)
                    self._send_json(401, {"error": "invalid_credentials", "message": "Email or password is incorrect."})
                    return
                runtime.auth.clear_login_failures(email)
                if is_admin_login:
                    runtime.kill_switch.set_status(email, True, plan="pro", reason="admin")
                login_org = runtime.orgs.resolve_tenant(email, ensure=True)
                st = runtime.kill_switch.check(login_org if login_org else email)
                runtime.queue._log(login_org or email, login_org or email, "USER_LOGIN")
                session_id = runtime.auth.rotate_session(email)
                login_role = runtime.orgs.member_role(login_org, email) if login_org else ""
                payload = {
                    "authenticated": True,
                    "email": email,
                    "org_id": login_org or email,
                    "active": bool(st.active),
                    "reason": st.reason,
                    "plan": st.plan,
                    "plan_tier": st.plan_tier(),
                    "role": login_role or st.effective_role,
                    "trial_expires_at": st.trial_expires_at,
                    "trial_days_left": st.trial_days_left(),
                }
                if is_admin_login:
                    admin_token = secrets.token_urlsafe(32)
                    runtime.admin_sessions[admin_token] = time.time() + 3600
                    dbmod.save_admin_session(runtime.db_path, admin_token, runtime.admin_sessions[admin_token])
                    payload["is_admin"] = True
                    payload["admin_token"] = admin_token
                if st.plan == "trial" and st.active:
                    payload["checkout_url"] = checkout_url_for(email)
                    payload["message"] = (
                        f"Trial ends in {st.trial_days_left()} day(s). "
                        "Complete checkout on Account & Billing to keep Handl Pro."
                    )
                elif not st.active:
                    payload["checkout_url"] = checkout_url_for(email)
                    payload["message"] = "You're signed in. Complete checkout to unlock Pro actions."
                self._send_json(200, payload, {"Set-Cookie": self._set_session_cookie(session_id)})
                return

            if self.path == "/billing/rotate_key":
                tenant = self._tenant()
                if not (tenant or "").strip():
                    self._send_json(401, {"error": "sign_in_required", "message": "Sign in to continue."})
                    return
                if not self._require_role("owner", "manager"):
                    return
                full_key = runtime.kill_switch.rotate_api_key(tenant)
                masked = ("handl_pub_\u2022\u2022\u2022\u2022" + full_key[-4:]) if full_key and len(full_key) > 4 else ""
                self._send_json(200, {"public_api_key": full_key, "public_api_key_masked": masked})
                return
            if self.path == "/billing/portal":
                tenant = self._tenant()
                if not (tenant or "").strip():
                    self._send_json(401, {"error": "sign_in_required", "message": "Sign in to continue."})
                    return
                if not self._require_role("owner", "manager"):
                    return
                secret = os.environ.get("HANDL_STRIPE_SECRET_KEY", "")
                if not secret:
                    self._send_json(503, {"error": "billing_not_configured", "message": "Billing portal is not configured."})
                    return
                customer = dbmod.load_billing_customer_for_tenant(runtime.db_path, tenant)
                if not customer:
                    self._send_json(404, {"error": "no_billing_customer", "message": "No Stripe customer is linked to this workspace yet."})
                    return
                form = {"customer": customer}
                return_url = runtime.config.allowed_origin
                if return_url.startswith(("http://", "https://")):
                    form["return_url"] = return_url
                req = urlrequest.Request(
                    "https://api.stripe.com/v1/billing_portal/sessions",
                    data=urlencode(form).encode("ascii"),
                    headers={
                        "Authorization": f"Bearer {secret}",
                        "Content-Type": "application/x-www-form-urlencoded",
                        "User-Agent": "HandlOS/1.0",
                    },
                    method="POST",
                )
                try:
                    with urlrequest.urlopen(req, timeout=20) as resp:
                        payload = json.loads(resp.read().decode("utf-8"))
                except (URLError, OSError, ValueError):
                    self._send_json(502, {"error": "stripe_error", "message": "Could not open the billing portal."})
                    return
                self._send_json(200, {"url": payload.get("url") or ""})
                return
            if self.path == "/billing/rotate_site_token":
                tenant = self._tenant()
                if not (tenant or "").strip():
                    self._send_json(401, {"error": "sign_in_required", "message": "Sign in to continue."})
                    return
                if not self._require_role("owner", "manager"):
                    return
                token = runtime.kill_switch.rotate_site_token(tenant)
                masked = ("handl_site_\u2022\u2022\u2022\u2022" + token[-4:]) if token and len(token) > 4 else ""
                runtime.queue._log(tenant, "site_token", "SITE_TOKEN_ROTATED")
                self._send_json(200, {
                    "site_token": token,
                    "site_token_masked": masked,
                    "message": "Site token rotated. The previous token no longer works.",
                })
                return
            if self.path == "/auth/logout":
                session_id = self._session_id()
                if session_id:
                    runtime.auth.delete_session(session_id)
                runtime.queue._log(tenant, "session", "USER_LOGOUT")
                self._send_json(200, {"authenticated": False}, {"Set-Cookie": self._clear_session_cookie()})
                return
            if self.path == "/auth/logout_all":
                user = self._session_user()
                if not (user or "").strip():
                    self._send_json(401, {"error": "sign_in_required", "message": "Sign in to continue."})
                    return
                revoked = runtime.auth.logout_all(user)
                runtime.queue._log(tenant, "session", f"LOGOUT_ALL:{revoked}")
                self._send_json(200, {
                    "authenticated": False,
                    "revoked_sessions": revoked,
                    "message": "Every session for this account has been signed out.",
                }, {"Set-Cookie": self._clear_session_cookie()})
                return

            if self.path == "/auth/disconnect_login":
                user = self._session_user()
                if not (user or "").strip():
                    self._send_json(401, {"error": "sign_in_required", "message": "Sign in to continue."})
                    return
                try:
                    data = self._read_json()
                except ValueError:
                    self._send_json(400, {"error": "invalid_json"})
                    return
                provider = (data.get("provider") or "").strip().lower()
                if provider not in LOGIN_PROVIDER_IDS:
                    self._send_json(400, {"error": "invalid_request", "message": "provider must be google or microsoft."})
                    return
                methods = runtime.auth.list_login_methods(user)
                remaining = [m for m in methods if m.get("provider") != provider]
                if not remaining:
                    # Only method and no password: force set password first so the user is never locked out.
                    self._send_json(409, {
                        "error": "set_password_first",
                        "message": "Set a password before disconnecting your only sign-in method.",
                        "login_methods": methods,
                        "has_password": runtime.auth.has_password(user),
                    })
                    return
                unlinked = runtime.auth.unlink_login_method(user, provider)
                runtime.queue._log(tenant, "session", f"LOGIN_METHOD_DISCONNECTED:{provider}")
                self._send_json(200, {
                    "disconnected": provider if unlinked else "",
                    "login_methods": runtime.auth.list_login_methods(user),
                    "has_password": runtime.auth.has_password(user),
                    "message": (
                        "Disconnected. Sign in with your password or another method."
                        if unlinked else "That sign-in method was not linked."
                    ),
                })
                return

            if self.path == "/auth/set_password":
                user = self._session_user()
                if not (user or "").strip():
                    self._send_json(401, {"error": "sign_in_required", "message": "Sign in to continue."})
                    return
                try:
                    data = self._read_json()
                except ValueError:
                    self._send_json(400, {"error": "invalid_json"})
                    return
                password = data.get("password") or ""
                if len(password) < MIN_PASSWORD_LENGTH:
                    self._send_json(400, {"error": "weak_password", "message": "Password must be at least 12 characters."})
                    return
                if not runtime.rate.allow(f"set_password:{user}", 10, 3600):
                    self._send_json(429, {"error": "rate_limited", "message": "Too many password changes. Try again later."})
                    return
                # Self-service: keep the current session so the user stays signed in.
                runtime.auth.set_password(user, password, revoke_sessions=False)
                runtime.queue._log(tenant, "session", "PASSWORD_SET")
                self._send_json(200, {
                    "ok": True,
                    "has_password": True,
                    "login_methods": runtime.auth.list_login_methods(user),
                    "message": "Password set. You can sign in with email and password now.",
                })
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
                    first_time = dbmod.remember_webhook_event(runtime.db_path, event_id)
                    if not first_time:
                        self._send_json(200, {"received": True, "duplicate": True})
                        return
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
                bound = (runtime.stripe_customer_tenants.get(customer_id, "") or (dbmod.load_billing_customer(runtime.db_path, customer_id) if customer_id else ""))
                if customer_id and bound:
                    runtime.stripe_customer_tenants[customer_id] = bound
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
                        dbmod.save_billing_customer(runtime.db_path, customer_id, target_tenant)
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

            # ---- Twilio inbound SMS webhook (STOP/START, signature-verified) ----
            if self.path == "/webhooks/twilio":
                try:
                    length = int(self.headers.get("Content-Length", "0") or 0)
                except ValueError:
                    self._send_json(400, {"error": "bad_content_length"})
                    return
                if length < 0 or length > self.MAX_BODY_BYTES:
                    self._send_json(413, {"error": "body_too_large"})
                    return
                raw_bytes = self.rfile.read(length) if length > 0 else b""
                from delivery_providers import (
                    SmsOptoutStore,
                    classify_sms_reply,
                    verify_twilio_signature,
                )
                auth_token = os.environ.get("HANDL_TWILIO_TOKEN", "")
                sig = self.headers.get("X-Twilio-Signature", "")
                # Reconstruct the full URL Twilio signed (scheme + host + path).
                host = self.headers.get("Host", "") or "localhost"
                url = f"https://{host}{self.path}"
                form: Dict[str, str] = {}
                try:
                    from urllib.parse import parse_qs
                    for k, vs in parse_qs(raw_bytes.decode("utf-8", errors="replace")).items():
                        form[k] = vs[0] if vs else ""
                except Exception:
                    form = {}
                if not auth_token or not verify_twilio_signature(auth_token, url, form, sig):
                    self._send_json(403, {"error": "invalid_twilio_signature"})
                    return
                msg_sid = (form.get("MessageSid") or form.get("SmsSid") or "").strip()
                from_phone = (form.get("From") or "").strip()
                body = (form.get("Body") or "").strip()
                # Replay protection: event-ID dedup on MessageSid.
                if msg_sid:
                    first_time = dbmod.remember_webhook_event(runtime.db_path, f"twilio:{msg_sid}")
                    if not first_time:
                        self._send_json(200, {"received": True, "duplicate": True})
                        return
                # Tenant attribution: our own send_handed_off rows first (provider_id),
                # then the phone we last messaged (inbound MessageSid is not our SID).
                row = runtime.authority.find_send_by_provider_id(msg_sid) if msg_sid else None
                tenant = (row or {}).get("tenant_id", "") if row else ""
                if not tenant and from_phone:
                    row = runtime.authority.find_send_by_phone(from_phone)
                    tenant = (row or {}).get("tenant_id", "") if row else ""
                kind = classify_sms_reply(body)
                optouts = SmsOptoutStore(db_path=runtime.db_path)
                if kind == "stop":
                    # STOP/UNSUBSCRIBE: record opt-out for the tenant that sent.
                    if tenant:
                        optouts.opt_out(tenant, from_phone, reason=body[:40] or "STOP")
                        runtime.queue._log(tenant, from_phone, f"SMS_OPTOUT:{msg_sid}")
                    self._send_json(200, {"received": True, "action": "opt_out", "tenant": tenant})
                    return
                if kind == "start":
                    if tenant:
                        optouts.opt_in(tenant, from_phone)
                        runtime.queue._log(tenant, from_phone, f"SMS_OPTIN:{msg_sid}")
                    self._send_json(200, {"received": True, "action": "opt_in", "tenant": tenant})
                    return
                # Unknown inbound: 200 + log (no tenant => nothing to attribute).
                if tenant:
                    runtime.queue._log(tenant, from_phone, f"SMS_INBOUND:{(body or '')[:60]}")
                self._send_json(200, {"received": True, "action": "ignored"})
                return

            # ---- Resend email events (Svix/HMAC, complaint signals) ----
            if self.path == "/webhooks/resend":
                try:
                    length = int(self.headers.get("Content-Length", "0") or 0)
                except ValueError:
                    self._send_json(400, {"error": "bad_content_length"})
                    return
                if length < 0 or length > self.MAX_BODY_BYTES:
                    self._send_json(413, {"error": "body_too_large"})
                    return
                raw_bytes = self.rfile.read(length) if length > 0 else b""
                from delivery_providers import verify_svix_signature
                secret = os.environ.get("HANDL_RESEND_WEBHOOK_SECRET", "")
                msg_id = self.headers.get("svix-id", "") or self.headers.get("Svix-Id", "")
                msg_ts = self.headers.get("svix-timestamp", "") or self.headers.get("Svix-Timestamp", "")
                msg_sig = self.headers.get("svix-signature", "") or self.headers.get("Svix-Signature", "")
                if not secret or not verify_svix_signature(secret, msg_id, msg_ts, raw_bytes, msg_sig):
                    self._send_json(403, {"error": "invalid_svix_signature"})
                    return
                event_id = msg_id or ""
                if not event_id:
                    try:
                        event_id = str((json.loads(raw_bytes) or {}).get("id") or "")
                    except Exception:
                        event_id = ""
                if event_id:
                    first_time = dbmod.remember_webhook_event(runtime.db_path, f"resend:{event_id}")
                    if not first_time:
                        self._send_json(200, {"received": True, "duplicate": True})
                        return
                try:
                    payload = json.loads(raw_bytes.decode("utf-8", errors="replace"))
                except ValueError:
                    self._send_json(400, {"error": "invalid_json"})
                    return
                event_type = str(payload.get("type") or "").strip()
                data_obj = payload.get("data") or {}
                provider_id = str(data_obj.get("email_id") or data_obj.get("id") or "").strip()
                # Tenant attribution ONLY from our own send_handed_off rows (provider_id).
                row = runtime.authority.find_send_by_provider_id(provider_id) if provider_id else None
                tenant = (row or {}).get("tenant_id", "") if row else ""
                agent_id = (row or {}).get("agent_id", "closer") if row else "closer"
                if event_type in ("email.bounced", "email.hard_bounce", "bounced"):
                    signal = "hard_bounce"
                elif event_type in ("email.complained", "email.spam_complaint", "complained"):
                    signal = "spam_complaint"
                else:
                    # Unknown events: 200 + log, never error the provider.
                    if tenant:
                        runtime.queue._log(tenant, provider_id, f"RESEND_EVENT:{event_type or 'unknown'}")
                    self._send_json(200, {"received": True, "event": event_type, "handled": False})
                    return
                if not tenant:
                    # No send_handed_off row => cannot attribute. Log and ack.
                    self._send_json(200, {"received": True, "event": event_type, "handled": False, "reason": "tenant_unresolved"})
                    return
                try:
                    runtime.authority.record_complaint_signal(
                        tenant_id=tenant,
                        agent_id=agent_id,
                        signal=signal,
                        actor="webhook",
                        item_id=provider_id,
                        detail=f"Resend webhook {event_type} for provider_id={provider_id}",
                    )
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc)})
                    return
                runtime.queue._log(tenant, provider_id, f"COMPLAINT_SIGNAL:{signal}")
                self._send_json(200, {"received": True, "event": event_type, "handled": True, "signal": signal})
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
                    dbmod.save_admin_session(runtime.db_path, admin_token, runtime.admin_sessions[admin_token])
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
                    tid = self._admin_tenant(tid)
                    purge_tenant_everywhere(runtime, tid)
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
                tid = self._admin_tenant(tid)
                reason = data.get("reason", "updated")
                plan = (data.get("plan") or "pro").strip()
                resp: Dict[str, Any] = {}
                # Trial clock / free-for-few first-class paths.
                if plan == "trial" or data.get("start_trial"):
                    days = data.get("trial_days", TRIAL_DAYS)
                    try:
                        days = int(days)
                    except (TypeError, ValueError):
                        days = TRIAL_DAYS
                    st = runtime.kill_switch.start_trial(tid, days)
                    reason = reason if reason != "updated" else "trial"
                    resp = {
                        "status": "updated",
                        "tenant_id": tid,
                        "active": True,
                        "plan": "trial",
                        "reason": st.reason,
                        "trial_expires_at": st.trial_expires_at,
                        "trial_days_left": st.trial_days_left(),
                    }
                elif plan == "free" or data.get("free_tier"):
                    seats = data.get("seats", 1)
                    try:
                        seats = int(seats)
                    except (TypeError, ValueError):
                        seats = 1
                    st = runtime.kill_switch.set_free_tier(tid, seats)
                    reason = reason if reason != "updated" else "free_tier"
                    resp = {
                        "status": "updated",
                        "tenant_id": tid,
                        "active": True,
                        "plan": "free",
                        "reason": st.reason,
                        "seats": st.seats,
                        "free_seat_cap": FREE_MAX_SEATS,
                    }
                else:
                    expires_at = None
                    grant_days = data.get("grant_days")
                    if grant_days is not None:
                        try:
                            days = int(grant_days)
                            expires_at = time.time() + days * 86400 if days > 0 else None
                        except (TypeError, ValueError):
                            expires_at = None
                    trial_expires_at = None
                    if data.get("trial_expires_at") is not None:
                        try:
                            trial_expires_at = float(data.get("trial_expires_at"))
                        except (TypeError, ValueError):
                            trial_expires_at = None
                    runtime.kill_switch.set_status(
                        tid,
                        bool(data.get("active")),
                        plan,
                        reason,
                        expires_at=expires_at,
                        role=(data.get("role") or "").strip() or None,
                        trial_expires_at=trial_expires_at,
                        seats=data.get("seats"),
                        flags=format_flags(parse_flags(data["flags"])) if data.get("flags") is not None else None,
                        sso_required=bool(data["sso_required"]) if data.get("sso_required") is not None else None,
                        two_factor_required=bool(data["two_factor_required"]) if data.get("two_factor_required") is not None else None,
                    )
                    resp = {
                        "status": "updated",
                        "tenant_id": tid,
                        "active": bool(data.get("active")),
                        "reason": reason,
                        "expires_at": expires_at,
                        "trial_expires_at": trial_expires_at,
                        "plan": plan,
                    }
                if data.get("flags") is not None and plan not in ("trial", "free"):
                    pass  # already applied in set_status
                elif data.get("flags") is not None:
                    runtime.kill_switch.set_flags(tid, data.get("flags"))
                if data.get("role"):
                    runtime.kill_switch.set_role(tid, data.get("role"))
                    target_member = (data.get("tenant_id") or "").strip().lower()
                    if not looks_like_email(target_member):
                        target_member = runtime.orgs.email_for_org(tid)
                    try:
                        runtime.orgs.set_member_role(tid, target_member, data.get("role"))
                    except Exception:
                        pass
                    resp["role"] = runtime.kill_switch.get_role(tid)
                # Tenant API key is issued (shown once) on first /billing/api_key fetch.
                if reason == "owner_override" and data.get("mint_override", True):
                    code = "HNDL-" + secrets.token_urlsafe(8).upper()[:12]
                    bind_email = (data.get("tenant_id") or "").strip().lower() if looks_like_email(data.get("tenant_id") or "") else (runtime.orgs.email_for_org(tid) or tid)
                    runtime.override_codes[code] = {"email": bind_email, "expires_at": time.time() + 86400}
                    dbmod.save_override_code(runtime.db_path, code, bind_email, time.time() + 86400)
                    resp["override_code"] = code
                runtime.queue._log("admin", tid, f"ENTITLEMENT_SET:{reason}:{('days=' + str(data.get('grant_days'))) if data.get('grant_days') else 'open'}")
                runtime.queue._log(tid, "entitlement", f"ADMIN_ENTITLEMENT_SET:{reason}")
                self._send_json(200, resp)
                return

            if self.path == "/admin/sandbox":
                if not self._require_admin():
                    self._send_unauthorized()
                    return
                data = self._read_json()
                tid = (data.get("tenant_id") or "").strip().lower()
                if not tid:
                    self._send_json(400, {"error": "tenant_required"})
                    return
                tid = self._admin_tenant(tid)
                enabled = bool(data.get("sandbox"))
                runtime.kill_switch.set_sandbox(tid, enabled)
                runtime.queue._log(tid, "sandbox", "ADMIN_SANDBOX_ON" if enabled else "ADMIN_SANDBOX_OFF")
                self._send_json(200, {"tenant_id": tid, "sandbox": enabled})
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
                if not email or len(password) < MIN_PASSWORD_LENGTH:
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

            if self.path.split("?")[0].startswith("/intake"):
                # Public intake never takes credentials from the URL (?key= leaks via
                # logs, history, and Referer) and never accepts handl_pub_* Bearer keys.
                url_cred = self._intake_url_credentials()
                if url_cred:
                    self._send_json(400, {
                        "error": "credentials_in_url_not_allowed",
                        "message": "Do not pass keys in the URL. Send the site token in the POST body as site_token.",
                    })
                    return

            if self.path.split("?")[0] == "/intake":
                if not self._origin_allowed():
                    self._send_json(403, {"error": "origin_not_allowed", "message": "Cross-origin requests are not permitted."})
                    return
                if not runtime.rate.allow("intake:" + self._client_key(), 20, 60):
                    self._send_json(429, {"error": "rate_limited", "message": "Too many intake submissions."})
                    return
                try:
                    data = self._read_json()
                except ValueError:
                    self._send_json(400, {"error": "invalid_request", "message": "Invalid or oversized body."})
                    return
                name = (data.get("name") or "").strip()
                email = (data.get("email") or "").strip()
                if not name or not email or "@" not in email:
                    self._send_json(400, {"error": "invalid_request", "message": "name and a valid email are required."})
                    return
                if data.get("api_key"):
                    self._send_json(400, {
                        "error": "api_key_not_accepted",
                        "message": "handl_pub_* API keys are Authorization-only and are not accepted for intake. Use site_token in the request body.",
                    })
                    return
                intake_tenant = self._intake_tenant(data)
                if not intake_tenant:
                    self._send_json(401, {"error": "sign_in_required", "message": "Sign in or send a site token in the request body."})
                    return
                lead = runtime.add_lead(
                    intake_tenant,
                    name,
                    email,
                    phone=(data.get("phone") or "").strip(),
                    notes=(data.get("notes") or "").strip(),
                    source=(data.get("source") or "intake").strip() or "intake",
                )
                enrollment = None
                created = []
                wants_enroll = bool(data.get("auto_enroll") or data.get("sequence_id"))
                # Sequences + generated drafts are Handl Pro/trial; free tier is a bare lead.
                upgrade_reason = runtime.kill_switch.requires_upgrade(intake_tenant, "sequences") if wants_enroll else None
                if wants_enroll and upgrade_reason:
                    self._send_json(200, {
                        "ok": True,
                        "lead": lead,
                        "enrollment": None,
                        "created": [],
                        "sandbox": runtime.sandbox_on(intake_tenant),
                        "enroll_skipped": upgrade_reason,
                        "message": "Lead saved. Follow-up sequences are a Handl Pro feature — upgrade to enroll.",
                    })
                    return
                if wants_enroll:
                    seq_id = (data.get("sequence_id") or "").strip()
                    if seq_id:
                        seq = runtime.sequences.get_sequence(intake_tenant, seq_id)
                        if not seq:
                            self._send_json(404, {"error": "sequence_not_found"})
                            return
                    else:
                        seq_id = runtime.sequences.default_sequence_id(intake_tenant)
                    enrollment = runtime.sequences.enroll(
                        intake_tenant,
                        seq_id,
                        lead["opportunity_id"],
                        contact_email=email,
                        trigger="form",
                        sandbox=runtime.sandbox_on(intake_tenant),
                    )
                    created = runtime.sequences.advance(
                        intake_tenant,
                        queue=runtime.queue,
                        draft_fn=lambda task_type, ctx: runtime.generate_draft(intake_tenant, task_type, ctx),
                    )
                self._send_json(200, {
                    "ok": True,
                    "lead": lead,
                    "enrollment": enrollment,
                    "created": created,
                    "sandbox": runtime.sandbox_on(intake_tenant),
                })
                return

            # Phase C — light virtual intake agent: book a survey slot or escalate.
            if self.path.split("?")[0] == "/intake/agent":
                if not self._origin_allowed():
                    self._send_json(403, {"error": "origin_not_allowed", "message": "Cross-origin requests are not permitted."})
                    return
                if not runtime.rate.allow("intake-agent:" + self._client_key(), 20, 60):
                    self._send_json(429, {"error": "rate_limited", "message": "Too many intake submissions."})
                    return
                try:
                    data = self._read_json()
                except ValueError:
                    self._send_json(400, {"error": "invalid_request", "message": "Invalid or oversized body."})
                    return
                if data.get("api_key"):
                    self._send_json(400, {
                        "error": "api_key_not_accepted",
                        "message": "handl_pub_* API keys are Authorization-only and are not accepted for intake. Use site_token in the request body.",
                    })
                    return
                agent_tenant = self._intake_tenant(data)
                if not agent_tenant:
                    self._send_json(401, {"error": "sign_in_required", "message": "Sign in or send a site token in the request body."})
                    return
                sandbox = runtime.sandbox_on(agent_tenant)

                # Survey booking + confirmation drafts are Handl Pro/trial; free tier is a bare lead.
                agent_upgrade = runtime.kill_switch.requires_upgrade(agent_tenant, "sequences")
                if agent_upgrade:
                    lead_name = (data.get("name") or "").strip()
                    lead_email = (data.get("email") or "").strip()
                    if not lead_name or not lead_email or "@" not in lead_email:
                        self._send_json(400, {"error": "invalid_request", "message": "name and a valid email are required."})
                        return
                    lead = runtime.add_lead(
                        agent_tenant,
                        lead_name,
                        lead_email,
                        phone=(data.get("phone") or "").strip(),
                        notes=(data.get("notes") or "").strip(),
                        source=(data.get("source") or "virtual-intake").strip() or "virtual-intake",
                    )
                    self._send_json(200, {
                        "status": "lead_only",
                        "ok": True,
                        "lead": lead,
                        "upgrade_required": agent_upgrade,
                        "message": "Lead saved. Survey booking and follow-up drafts are Handl Pro features — upgrade to use virtual intake.",
                    })
                    return

                def _create_lead(payload: Dict[str, Any]) -> Dict[str, Any]:
                    return runtime.add_lead(
                        agent_tenant,
                        (payload.get("name") or "").strip(),
                        (payload.get("email") or "").strip(),
                        phone=(payload.get("phone") or "").strip(),
                        notes=(payload.get("notes") or "").strip(),
                        source=(payload.get("source") or "virtual-intake").strip() or "virtual-intake",
                    )

                def _book_survey(book_opp: str, survey_date: str, survey_time: str, payload: Dict[str, Any]) -> Dict[str, Any]:
                    deal = self._find_deal(agent_tenant, book_opp)
                    if deal is not None:
                        deal["survey_date"] = survey_date
                        deal["survey_time"] = survey_time
                        deal["service_type"] = (payload.get("service_type") or "").strip()
                        deal["zip"] = (payload.get("zip") or "").strip()
                        return {"stored_on_deal": True}
                    return {"stored_on_deal": False}

                result = runtime.intake_agent.handle(
                    agent_tenant,
                    data,
                    sandbox=sandbox,
                    draft_fn=lambda task_type, ctx: runtime.generate_draft(agent_tenant, task_type, ctx),
                    create_lead=_create_lead,
                    book_survey=_book_survey,
                )
                self._send_json(200 if result.get("status") == "booked" else 202, result)
                return

            if not (tenant or "").strip():
                self._send_json(401, {"error": "sign_in_required", "message": "Sign in to continue."})
                return
            try:
                runtime.kill_switch.assert_active(tenant)
            except PermissionError as exc:
                self._send_json(402, {"error": str(exc)})
                return

            # Phase B2 plan/role gates: free-for-few is read + limited triage;
            # agent live mode, scope changes, billing keys need owner/manager.
            _path = self.path
            if _path == "/triage/csv":
                # Limited triage on the free tier (Pro/trial uncapped).
                if runtime.kill_switch.is_free(tenant) and not runtime.kill_switch.consume_free_triage(tenant):
                    budget = runtime.kill_switch.free_triage_budget(tenant)
                    self._send_json(402, {
                        "error": "free_triage_limit",
                        "message": (
                            f"Free for few includes {budget['limit']} triage runs per day "
                            f"(used {budget['used']}). Upgrade to Handl Pro for unlimited triage."
                        ),
                        "plan_tier": "free",
                        "checkout_url": checkout_url_for(tenant),
                    })
                    return
            elif _path in ("/helper/ask",):
                if not self._require_pro("relay"):
                    return
            elif _path in ("/voice/analyze",):
                if not self._require_pro("voice"):
                    return
            elif _path in ("/miner/run",):
                if not self._require_pro("miner"):
                    return
            elif _path == "/queue/approve_all" or (
                _path.startswith("/queue/") and _path.endswith(("/send", "/send_sms", "/approve", "/reject", "/edit"))
            ):
                if not self._require_pro("queue_write"):
                    return
            elif _path in ("/intake/media", "/template/fill", "/style", "/style/learn"):
                if not self._require_pro("queue_write"):
                    return
            elif _path.startswith("/proposal-followup"):
                if not self._require_pro("queue_write"):
                    return
            elif _path == "/sequences" or _path.startswith("/sequences/") or _path == "/pipeline/stage" or _path == "/second-chance/enroll":
                if not self._require_pro("sequences"):
                    return
            elif _path in ("/import/page", "/integrations/import", "/crm/sync"):
                if not self._require_pro("import"):
                    return
            elif _path == "/account/scope" or (
                _path.startswith("/agents/") and _path.endswith(("/pause", "/dry_run"))
            ):
                if not self._require_role("owner", "manager"):
                    return
            elif _path in ("/authority/freeze", "/authority/policy", "/authority/rung/raise", "/authority/template/approve", "/authority/template/revoke"):
                if not self._require_role("owner"):
                    return
            elif _path == "/authority/complaint":
                if not self._require_role("owner", "manager"):
                    return

            if self.path == "/helper/ask":
                data = self._read_json()
                if not runtime.agents.is_paused(tenant, "relay"):
                    runtime.agents.log_action(tenant, "relay", "ANSWERED", (data.get("question") or "")[:120])
                    runtime.agents.record_run(tenant, "relay", "ok", "answered")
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
                elif "stale" in q or "stuck" in q:
                    ans = runtime.stale_answer(tenant, data)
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
                from ai_client import default_model as _default_model
                model_id = data.get("model_id") or _default_model(provider) or provider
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

            if self.path == "/crm/sync":
                data = self._read_json()
                provider = (data.get("provider") or "").strip().lower()
                results = runtime.run_crm_sync(tenant, provider)
                synced = sum(1 for r in results if r.get("ok"))
                rows = sum(int(r.get("rows") or 0) for r in results if r.get("ok"))
                self._send_json(200, {"synced": synced, "rows": rows, "results": results})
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
                # Voice rating is not a real feature: no speech analysis exists.
                self._send_json(501, {"error": "not_available", "message": "Voice coaching is not available."})
                return

            if self.path == "/miner/run":
                data = self._read_json()
                stages = data.get("target_stages")
                if stages is None and data.get("target_stage"):
                    stages = [data["target_stage"]]
                csv_str = data.get("csv") or runtime.pipeline_state(tenant).get("csv", "")
                if not csv_str:
                    self._send_json(400, {"error": "csv_required", "message": "Paste a Salesforce CSV export or run Sync & Run Pipeline first."})
                    return
                scope = runtime.kill_switch.get_agent_scope(tenant)
                if scope == "read-only":
                    self._send_json(403, {"error": "scope_read_only", "message": "Agent scope is read-only. Raise it on Account to let Miner draft outreach."})
                    return
                if runtime.agents.is_paused(tenant, "miner"):
                    self._send_json(200, {"mined_count": 0, "mined": [], "paused": True, "message": "Miner is paused."})
                    return
                dry_run = bool(data.get("dry_run")) or runtime.agents.is_dry_run(tenant, "miner")
                res = mine_opportunities(
                    csv_str,
                    int(data.get("min_days", 14)),
                    stages,
                )
                lang = data.get("language", "en")
                sandbox = runtime.sandbox_on(tenant)
                auto_ok = scope in ("write-with-approve", "write-live")
                enqueued = 0
                proposals: List[Dict[str, Any]] = []
                for opp in res["mined"]:
                    draft = runtime.generate_draft(tenant, "proposal_recap", {"customer_name": opp["name"]}, language=lang)
                    follow = runtime.generate_draft(tenant, "followup_touch", {"customer_name": opp["name"]}, language=lang)
                    if dry_run:
                        # Simulate: compute the proposals, log them, never enqueue or write.
                        proposals.append({
                            "opportunity_id": opp.get("opportunity_id", ""),
                            "name": opp.get("name", ""),
                            "task_type": "miner_reengagement",
                            "draft_text": draft,
                        })
                        proposals.append({
                            "opportunity_id": opp.get("opportunity_id", ""),
                            "name": opp.get("name", ""),
                            "task_type": "followup_touch",
                            "draft_text": follow,
                        })
                        runtime.agents.log_proposal(tenant, "miner", f"miner_reengagement:{opp.get('opportunity_id', '')}")
                        runtime.agents.log_proposal(tenant, "miner", f"followup_touch:{opp.get('opportunity_id', '')}")
                        continue
                    if auto_ok:
                        runtime.queue.enqueue_autonomous(tenant, opp["opportunity_id"], "miner_reengagement", draft, sandbox=sandbox)
                        runtime.queue.enqueue_autonomous(tenant, opp["opportunity_id"], "followup_touch", follow, to_email=opp.get("email") or "", sandbox=sandbox)
                    else:
                        runtime.queue.enqueue(tenant, opp["opportunity_id"], "miner_reengagement", draft, sandbox=sandbox)
                        runtime.queue.enqueue(tenant, opp["opportunity_id"], "followup_touch", follow, to_email=opp.get("email") or "", sandbox=sandbox)
                    enqueued += 2
                    runtime.agents.log_action(tenant, "miner", "ENQUEUED_REENGAGEMENT", opp.get("opportunity_id", ""))
                if dry_run:
                    runtime.agents.record_run(tenant, "miner", "simulate", f"proposed {len(proposals)} writes")
                    self._send_json(200, {
                        **res,
                        "dry_run": True,
                        "proposals": proposals,
                        "enqueued": 0,
                        "sandbox": sandbox,
                    })
                    return
                if not sandbox:
                    runtime.kill_switch.consume_credits(tenant, max(1, enqueued))
                runtime.agents.record_run(tenant, "miner", "ok", f"mined {res.get('mined_count', 0)}")
                self._send_json(200, {**res, "dry_run": False, "enqueued": enqueued, "sandbox": sandbox})
                return

            if self.path == "/stale-pipeline/presets":
                if not self._require_pro("stale_pipeline_presets"):
                    return
                data = self._read_json()
                try:
                    preset = runtime.stale.save_preset(tenant, data.get("name") or "", data.get("filters") or {})
                except ValueError as exc:
                    self._send_json(400, {"error": "invalid_preset", "message": str(exc)})
                    return
                self._send_json(200, {"preset": preset, "presets": runtime.stale.list_presets(tenant), "read_only": True})
                return

            if self.path == "/stale-pipeline/presets/delete":
                if not self._require_pro("stale_pipeline_presets"):
                    return
                data = self._read_json()
                deleted = runtime.stale.delete_preset(tenant, data.get("id") or "")
                if not deleted:
                    self._send_json(404, {"error": "preset_not_found", "message": "Saved preset not found."})
                    return
                self._send_json(200, {"deleted": True, "presets": runtime.stale.list_presets(tenant)})
                return

            if self.path == "/stale-pipeline/report":
                if not self._require_pro("stale_pipeline_report"):
                    return
                try:
                    data = self._read_json()
                except ValueError:
                    self._send_json(400, {"error": "invalid_request", "message": "Invalid or oversized body."})
                    return
                last_report = runtime.stale_reports.get(tenant) or {}
                preset_id = (data.get("preset_id") or "").strip()
                base_filters: Dict[str, Any] = {}
                preset = runtime.stale.get_preset(tenant, preset_id) if preset_id else None
                if preset:
                    base_filters = dict(preset.get("filters") or {})
                elif preset_id:
                    self._send_json(404, {"error": "preset_not_found", "message": "That saved preset was not found."})
                    return
                if isinstance(data.get("filters"), dict):
                    base_filters.update(data["filters"])
                elif not base_filters and last_report.get("filters") and data.get("utterance"):
                    base_filters = dict(last_report.get("filters") or {})
                utterance = (data.get("utterance") or data.get("voice_text") or "").strip()
                voice_changes: List[str] = []
                if utterance:
                    base_filters, voice_changes = apply_voice_changes(utterance, base_filters)
                csv_str = data.get("csv") or runtime.stale_csvs.get(tenant, "")
                if not (csv_str or "").strip():
                    self._send_json(400, {
                        "error": "csv_required",
                        "message": "Paste or upload a Salesforce opportunity CSV, then generate the stale report.",
                    })
                    return
                contacts_csv = data.get("contacts_csv")
                if contacts_csv is None:
                    contacts_csv = runtime.stale_contacts.get(tenant, "")
                contacts_csv = contacts_csv or ""
                try:
                    report = build_stale_report(
                        csv_str,
                        filters=base_filters,
                        contacts_csv=contacts_csv,
                        as_of=data.get("as_of") or None,
                    )
                except Exception:
                    self._send_json(400, {"error": "report_failed", "message": "Could not read that CSV. Use a Salesforce opportunity export with a header row."})
                    return
                report["voice_changes"] = voice_changes
                report["preset_id"] = preset_id
                report["preset_name"] = (preset or {}).get("name", "")
                runtime.stale_reports[tenant] = report
                runtime.stale_csvs[tenant] = csv_str
                runtime.stale_contacts[tenant] = contacts_csv
                # Stale re-engagement auto-enroll (rung 2): flagged deals feed the
                # re-engagement sequence + first follow-up draft with no manual step.
                # Policy-send only with template pin + send_policy scope; else needs-you.
                # No CRM writes. Caps respected. Every action audited.
                auto_enroll: Dict[str, Any] = {
                    "source": "stale_reengage",
                    "sequence_id": "",
                    "enrolled": 0,
                    "drafted": 0,
                    "sent": 0,
                    "draft_only": True,
                    "auto_send": False,
                    "stale": [],
                    "blank_activity": [],
                    "items": [],
                }
                closer_paused = runtime.agents.is_paused(tenant, "closer")
                dry_run = runtime.agents.is_dry_run(tenant, "closer") or runtime.agents.is_dry_run(tenant, "triage")
                if not closer_paused and not dry_run:
                    try:
                        seq_id = runtime.sequences.stale_reengage_sequence_id(tenant)
                        auto_enroll = auto_enroll_stale_report(
                            tenant_id=tenant,
                            report=report,
                            generate_draft=lambda task_type, ctx, language="en": runtime.generate_draft(
                                tenant, task_type, ctx, language=language
                            ),
                            enqueue=runtime.queue.enqueue,
                            enroll=runtime.sequences.enroll,
                            sequence_id=seq_id,
                            language=data.get("language") or "en",
                            sandbox=runtime.sandbox_on(tenant),
                            agent_id="closer",
                            evaluate_send=runtime.authority.evaluate_send_policy,
                            attempt_send=self._send_outreach,
                            mark_sent=runtime.queue.mark_sent,
                            reserve_enroll_cap=runtime.authority.check_and_reserve_enroll_cap,
                            reserve_send_cap=runtime.authority.check_and_reserve_send_caps,
                            audit=runtime.authority.append_audit,
                            include_blank_activity=True,
                        )
                        auto_enroll["sequence_name"] = "Stale re-engage"
                        if auto_enroll.get("enrolled") or auto_enroll.get("drafted"):
                            runtime.agents.log_action(
                                tenant, "closer", "STALE_REENGAGE_AUTO_ENROLL",
                                f"{auto_enroll.get('enrolled', 0)} enrolled, "
                                f"{auto_enroll.get('drafted', 0)} drafted, "
                                f"{auto_enroll.get('sent', 0)} policy-sent",
                            )
                        # Stamp report rows so Movement shows them as moving.
                        enrolled_ids = {
                            r.get("opportunity_id") for r in (auto_enroll.get("items") or []) if r.get("enrolled")
                        }
                        for row in report.get("rows") or []:
                            if row.get("opportunity_id") in enrolled_ids:
                                row["auto_enrolled"] = True
                                row["auto_enroll_source"] = "stale_reengage"
                        for row in report.get("blank_activity") or []:
                            if row.get("opportunity_id") in enrolled_ids:
                                row["auto_enrolled"] = True
                                row["auto_enroll_source"] = "stale_reengage"
                    except Exception:
                        auto_enroll = {
                            "source": "stale_reengage",
                            "sequence_id": "",
                            "enrolled": 0,
                            "drafted": 0,
                            "sent": 0,
                            "draft_only": True,
                            "auto_send": False,
                            "stale": [],
                            "blank_activity": [],
                            "items": [],
                            "error": "auto_enroll_failed",
                        }
                report["autopilot"] = auto_enroll
                report["auto_enroll"] = auto_enroll
                self._send_json(200, report)
                return

            if self.path == "/stale-pipeline/handoff":
                if not self._require_pro("stale_pipeline_handoff"):
                    return
                try:
                    data = self._read_json()
                except ValueError:
                    self._send_json(400, {"error": "invalid_request", "message": "Invalid or oversized body."})
                    return
                report = runtime.stale_reports.get(tenant)
                if not report:
                    self._send_json(409, {
                        "error": "stale_report_required",
                        "message": "Generate a stale pipeline report before handing it to outreach.",
                    })
                    return
                rep = (data.get("rep") or "").strip()
                stale_rows, blank_rows = report_rows_for_rep(report, rep)
                include_blank = bool(data.get("include_blank_activity", True))
                selected = stale_rows + (blank_rows if include_blank else [])
                wanted_raw = data.get("opportunity_ids") or []
                if isinstance(wanted_raw, str):
                    wanted_raw = [x for x in wanted_raw.replace("\n", ",").split(",")]
                wanted = {str(x).strip() for x in (wanted_raw or []) if str(x).strip()}
                if wanted:
                    selected = [
                        row for row in selected
                        if (row.get("opportunity_id") in wanted)
                        or any(oid in wanted for oid in (row.get("merged_opportunity_ids") or []))
                    ]
                sequence_id = (data.get("sequence_id") or "").strip()
                sequence = runtime.sequences.get_sequence(tenant, sequence_id) if sequence_id else None
                if sequence_id and not sequence:
                    self._send_json(404, {"error": "sequence_not_found", "message": "That outreach sequence was not found."})
                    return
                language = data.get("language") or "en"
                sandbox = runtime.sandbox_on(tenant)
                drafted: List[Dict[str, Any]] = []
                enrollments: List[Dict[str, Any]] = []
                for row in selected:
                    opp_id = (row.get("opportunity_id") or "").strip()
                    if not opp_id:
                        continue
                    contact_name = row.get("contact_name") or row.get("name") or "there"
                    draft = runtime.generate_draft(tenant, "followup_touch", {"customer_name": contact_name}, language=language)
                    item = runtime.queue.enqueue(
                        tenant,
                        opp_id,
                        "stale_pipeline_followup",
                        draft,
                        to_email=row.get("contact_email") or "",
                        sandbox=sandbox,
                        owner_email=row.get("owner_email") or "",
                    )
                    drafted.append({
                        "queue_item_id": item.id,
                        "opportunity_id": opp_id,
                        "owner": row.get("owner", ""),
                        "contact": contact_name,
                        "status": item.status,
                        "to_email": row.get("contact_email") or "",
                    })
                    runtime.agents.log_action(tenant, "closer", "STALE_DRAFT_QUEUED", opp_id)
                    if sequence:
                        try:
                            enrollments.append(runtime.sequences.enroll(
                                tenant,
                                sequence_id,
                                opp_id,
                                contact_email=row.get("contact_email") or "",
                                trigger="stale_pipeline",
                                sandbox=sandbox,
                            ))
                        except (KeyError, ValueError):
                            continue
                if drafted:
                    runtime.agents.record_run(tenant, "closer", "ok", f"stale drafts {len(drafted)} (draft-only)")
                self._send_json(200, {
                    "drafted": len(drafted),
                    "sent": 0,
                    "auto_send": False,
                    "draft_only": True,
                    "read_only_crm": True,
                    "sandbox": sandbox,
                    "queue_items": drafted,
                    "enrollments": enrollments,
                    "sequence_id": sequence_id,
                    "message": "Drafts only. Nothing was sent; review each draft in the Sign-Off Queue.",
                })
                return

            if self.path == "/triage/csv":
                data = self._read_json()
                csv_str = data.get("csv", "")
                brief = triage_pipeline_csv(csv_str)
                lang = data.get("language", "en")
                scope = runtime.kill_switch.get_agent_scope(tenant)
                triage_paused = runtime.agents.is_paused(tenant, "triage")
                closer_paused = runtime.agents.is_paused(tenant, "closer")
                sandbox = runtime.sandbox_on(tenant)
                # Simulate vs Live: dry-run agents propose and log only — zero writes.
                dry_run = bool(data.get("dry_run")) or runtime.agents.is_dry_run(tenant, "closer") or runtime.agents.is_dry_run(tenant, "triage")
                auto_ok = scope in ("write-with-approve", "write-live") and not closer_paused
                can_draft = scope != "read-only" and not closer_paused
                if not dry_run:
                    runtime.store_pipeline(
                        tenant,
                        csv_str,
                        brief["do_first"],
                        {
                            "total_opportunities": brief["total_opportunities"],
                            "do_first_count": brief["do_first_count"],
                        },
                    )
                if not triage_paused:
                    runtime.agents.record_run(
                        tenant,
                        "triage",
                        "simulate" if dry_run else "ok",
                        f"do_first {brief['do_first_count']}" + (" (simulated)" if dry_run else ""),
                    )
                proposals: List[Dict[str, Any]] = []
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
                    if not can_draft and not dry_run:
                        continue
                    draft = runtime.generate_draft(tenant, 
                        task_type,
                        {"customer_name": opp["name"]},
                        language=lang,
                    )
                    follow = runtime.generate_draft(tenant, "followup_touch", {"customer_name": opp["name"]}, language=lang)
                    if dry_run:
                        proposals.append({
                            "opportunity_id": opp.get("opportunity_id", ""),
                            "name": opp.get("name", ""),
                            "task_type": task_type,
                            "draft_text": draft,
                        })
                        proposals.append({
                            "opportunity_id": opp.get("opportunity_id", ""),
                            "name": opp.get("name", ""),
                            "task_type": "followup_touch",
                            "draft_text": follow,
                        })
                        runtime.agents.log_proposal(tenant, "closer", f"{task_type}:{opp.get('opportunity_id','')}")
                        runtime.agents.log_proposal(tenant, "closer", f"followup_touch:{opp.get('opportunity_id','')}")
                        continue
                    if auto_ok:
                        runtime.queue.enqueue_autonomous(tenant, opp["opportunity_id"], task_type, draft, to_email=opp.get("email") or "", sandbox=sandbox)
                        runtime.queue.enqueue_autonomous(tenant, opp["opportunity_id"], "followup_touch", follow, to_email=opp.get("email") or "", sandbox=sandbox)
                    else:
                        runtime.queue.enqueue(tenant, opp["opportunity_id"], task_type, draft, to_email=opp.get("email") or "", sandbox=sandbox)
                        runtime.queue.enqueue(tenant, opp["opportunity_id"], "followup_touch", follow, to_email=opp.get("email") or "", sandbox=sandbox)
                    runtime.agents.log_action(tenant, "closer", "ENQUEUED_DRAFT", f"{opp.get('opportunity_id','')}:{task_type}")
                if dry_run:
                    runtime.agents.record_run(tenant, "closer", "simulate", f"proposed {len(proposals)} writes")
                    self._send_json(200, {
                        **brief,
                        "dry_run": True,
                        "proposals": proposals,
                        "sandbox": sandbox,
                    })
                    return
                if can_draft:
                    if not sandbox:
                        runtime.kill_switch.consume_credits(tenant, max(1, brief["do_first_count"] * 2))
                    runtime.agents.record_run(tenant, "closer", "ok", f"drafted for {brief['do_first_count']} deals")
                # Hygiene surfaces cold/stalled cues (read-only)
                if not runtime.agents.is_paused(tenant, "hygiene") and brief.get("cold_stalled"):
                    runtime.agents.log_action(tenant, "hygiene", "FLAGGED_COLD_STALLED", str(len(brief["cold_stalled"])))
                    runtime.agents.record_run(tenant, "hygiene", "ok", f"{len(brief['cold_stalled'])} cold/stalled")
                self._send_json(200, {**brief, "dry_run": False, "sandbox": sandbox})
                return

            if self.path.startswith("/queue/") and self.path.endswith("/send"):
                # Policy-gated send (Step 1: send authority OFF). No silent fallback to send.
                item_id = self.path.split("/")[2]
                data = self._read_json() if self.headers.get("Content-Length") else {}
                to_email = (data.get("to_email") or "").strip()
                try:
                    item = runtime.queue._get(tenant, item_id)
                except KeyError:
                    self._send_json(404, {"error": "not_found", "message": "Draft not found."})
                    return
                # Caller may supply template_id; default to task_type (templates-only rung).
                template_id = (data.get("template_id") or item.task_type or "").strip()
                to_email = to_email or (item.to_email or "").strip()
                opportunity = self._find_deal(tenant, item.opportunity_id)
                agent_id = (data.get("agent_id") or "closer").strip() or "closer"
                item_payload = {
                    "id": item.id,
                    "task_type": item.task_type,
                    "draft_text": item.draft_text,
                    "to_email": to_email,
                    "opportunity_id": item.opportunity_id,
                    "template_id": template_id,
                    "channel": "email",
                    "status": item.status,
                }
                # SEND-TIME policy evaluation (TOCTOU: re-evaluates contact/opportunity/template/caps now).
                decision = runtime.authority.evaluate_send_policy(
                    tenant_id=tenant, agent_id=agent_id, item=item_payload, opportunity=opportunity,
                )
                if not decision.allowed:
                    runtime.authority.note_send_blocked(
                        tenant_id=tenant, agent_id=agent_id, item=item_payload, decision=decision, actor=tenant,
                    )
                    status = 400 if "recipient_missing" in decision.failed_clauses else 409
                    self._send_json(status, {
                        "error": "send_blocked_by_policy",
                        "message": "Send blocked by policy. Draft remains in needs-you state; no message was sent.",
                        "authority_state": decision.authority_state,
                        "reason": decision.reason,
                        "failed_clauses": decision.failed_clauses,
                        "matched_clauses": decision.matched_clauses,
                        "send_authority_enabled": SEND_AUTHORITY_ENABLED,
                    })
                    return

                # Defense in depth: even if a future config bug returns allowed, Step 1 hard gate.
                if not SEND_AUTHORITY_ENABLED:
                    decision.failed_clauses.append("send_authority_disabled")
                    runtime.authority.note_send_blocked(
                        tenant_id=tenant, agent_id=agent_id, item=item_payload, decision=decision, actor=tenant,
                    )
                    self._send_json(409, {
                        "error": "send_authority_disabled",
                        "message": "Send authority is disabled. No message was sent.",
                        "authority_state": AUTH_GATED,
                    })
                    return

                # Reserve caps at send time (persisted). Unknown state => fail closed.
                caps_ok, cap_failures, cap_snapshot = runtime.authority.check_and_reserve_send_caps(tenant, agent_id)
                if not caps_ok:
                    cap_decision = decision
                    cap_decision.allowed = False
                    cap_decision.failed_clauses = cap_failures
                    cap_decision.authority_state = AUTH_GATED
                    cap_decision.reason = cap_failures[0] if cap_failures else "cap_denied"
                    runtime.authority.note_send_blocked(
                        tenant_id=tenant, agent_id=agent_id, item=item_payload, decision=cap_decision, actor=tenant,
                    )
                    self._send_json(409, {
                        "error": "send_blocked_by_caps",
                        "message": "Send blocked by caps. No message was sent.",
                        "authority_state": AUTH_GATED,
                        "failed_clauses": cap_failures,
                    })
                    return

                # Handoff: mark started (reversible until provider accepts).
                handoff_audit = runtime.authority.record_send_handoff_started(
                    tenant_id=tenant, agent_id=agent_id, item=item_payload, decision=decision, actor=tenant,
                    authority_state=decision.authority_state,
                )
                sent = self._send_outreach(tenant, to_email, item.draft_text)
                if not sent.get("ok"):
                    runtime.authority.record_send_provider_failure(
                        tenant_id=tenant, agent_id=agent_id, item_id=item.id, to_email=to_email,
                        error=sent.get("error") or "send_failed", actor=tenant,
                    )
                    self._send_json(502, {"error": "send_failed", "message": "Could not deliver this message. Try again or open it in Mail."})
                    return
                # Provider accepted => NOT reversible after handoff.
                item = runtime.queue.mark_sent(tenant, item_id, to_email)
                runtime.authority.record_send_handed_off(
                    tenant_id=tenant, agent_id=agent_id, item_id=item.id, to_email=item.to_email,
                    provider=sent.get("provider") or "resend", provider_id=sent.get("provider_id") or "", actor=tenant,
                    authority_state=decision.authority_state,
                )
                from delivery_providers import test_mode_fields as _tmf
                self._send_json(200, {"id": item.id, "status": item.status, "to_email": item.to_email, "authority_state": "auto", "reversible": False,
                                      "provider": sent.get("provider") or "",
                                      **_tmf(sent.get("provider") or "")})
                return

            if self.path == "/movement/act":
                # One-push approve / edit / reject from a Movement item.
                data = self._read_json()
                raw_id = (data.get("id") or data.get("recommended_action_id") or "").strip()
                action = (data.get("action") or "").strip().lower()
                # recommended_action_id forms: approve:<qid> / send:<qid> / queue:<qid> / bare qid
                item_id = raw_id
                for prefix in ("approve:", "send:", "reject:", "queue:", "draft:"):
                    if item_id.startswith(prefix):
                        item_id = item_id.split(":", 1)[1]
                        break
                if action.startswith("approve"):
                    action = "approve"
                elif action.startswith("reject"):
                    action = "reject"
                elif action.startswith("edit"):
                    action = "edit"
                if not item_id or action not in ("approve", "reject", "edit"):
                    self._send_json(400, {"error": "invalid_request", "message": "id and action (approve|edit|reject) are required."})
                    return
                try:
                    if action == "approve":
                        item = runtime.queue.approve(tenant, item_id)
                        self._after_human_approve(tenant, item)
                    elif action == "reject":
                        item = runtime.queue.reject(tenant, item_id)
                    else:
                        item = runtime.queue.update_draft(tenant, item_id, data.get("draft_text") or "")
                except KeyError as exc:
                    self._send_json(404, {"error": str(exc)})
                    return
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc)})
                    return
                self._send_json(200, {
                    "id": item.id,
                    "status": item.status,
                    "action": action,
                    "movement": runtime.movement_payload(tenant),
                })
                return

            if self.path == "/digest/veto":
                # Dismiss/snooze a digest item out of the prompt lane. Audited.
                # A veto NEVER sends — it only changes the digest prompt surface.
                data = self._read_json()
                raw_id = (data.get("item_id") or data.get("id") or "").strip()
                action = (data.get("action") or "").strip().lower()
                reason = (data.get("reason") or "").strip()
                # Veto key is the Movement item id (e.g. queue:q1, pf:abc, triage:OPP-1).
                item_id = raw_id
                if action not in VALID_VETO_ACTIONS:
                    self._send_json(400, {
                        "error": "invalid_request",
                        "message": "action must be dismiss or snooze.",
                    })
                    return
                if not item_id:
                    self._send_json(400, {"error": "invalid_request", "message": "item_id is required."})
                    return
                hours = data.get("hours")
                try:
                    rec = runtime.digest_vetoes.veto(
                        tenant, item_id, action,
                        actor=tenant, hours=hours, reason=reason,
                    )
                except ValueError as exc:
                    self._send_json(400, {"error": "invalid_veto", "message": str(exc)})
                    return
                # Authority audit: the item stays needs-you; only the prompt lane moves.
                runtime.authority.append_audit(
                    tenant_id=tenant,
                    agent_id="",
                    action=f"digest_veto_{action}",
                    authority_state=AUTH_NEEDS_YOU,
                    policy_clause="digest_veto_no_send",
                    before={"item_id": item_id, "prompt_lane": True},
                    after={
                        "item_id": item_id,
                        "prompt_lane": False,
                        "veto": rec,
                        "sent": False,
                    },
                    reversibility="reversible",
                    reversible=True,
                    actor=tenant,
                    detail=(
                        "Digest veto "
                        + action
                        + ": item left the prompt lane. No send."
                    ),
                )
                runtime.queue._log(tenant, item_id, "DIGEST_VETO_" + action.upper())
                dwrap = runtime.digest_payload(tenant)
                self._send_json(200, {
                    "veto": rec,
                    "sent": False,
                    "digest": dwrap.get("digest") or {},
                    "digest_payload": dwrap,
                    "movement": runtime.movement_payload(tenant),
                })
                return

            if self.path == "/digest/mode":
                # Exception-only Movement surface toggle (owner-gated, audited).
                if not self._require_role("owner"):
                    return
                data = self._read_json()
                raw = data.get("exception_only", data.get("enabled"))
                if raw is None:
                    self._send_json(400, {"error": "invalid_request", "message": "exception_only is required."})
                    return
                enabled = bool(raw) if not isinstance(raw, str) else raw.strip().lower() in ("1", "true", "on", "yes")
                try:
                    cfg = runtime.authority.set_policy_config(
                        tenant, {"exception_only_mode": 1 if enabled else 0}, actor=tenant
                    )
                except (ValueError, TypeError) as exc:
                    self._send_json(400, {"error": "invalid_policy_config", "message": str(exc)})
                    return
                self._send_json(200, {
                    "exception_only": bool(int(cfg.get("exception_only_mode") or 0)),
                    "config": cfg,
                    "digest": runtime.digest_payload(tenant),
                    "movement": runtime.movement_payload(tenant),
                })
                return

            if self.path == "/queue/approve_all":
                approved_ids = []
                for item in runtime.queue.list_items(tenant):
                    if item["status"] == "PENDING_APPROVAL":
                        try:
                            approved = runtime.queue.approve(tenant, item["id"])
                            self._after_human_approve(tenant, approved)
                            approved_ids.append(item["id"])
                        except ValueError:
                            pass
                self._send_json(200, {"approved_count": len(approved_ids), "approved_ids": approved_ids})
                return

            if self.path.startswith("/queue/") and self.path.endswith("/approve"):
                item_id = self.path.split("/")[2]
                try:
                    item = runtime.queue.approve(tenant, item_id)
                    extra = self._after_human_approve(tenant, item)
                    self._send_json(200, {"id": item.id, "status": item.status, "next": extra.get("chained"), "style_learned": extra.get("style_learned")})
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

            if self.path.startswith("/queue/") and self.path.endswith("/edit"):
                item_id = self.path.split("/")[2]
                data = self._read_json()
                try:
                    existing = runtime.queue._get(tenant, item_id)
                except KeyError:
                    existing = None
                try:
                    item = runtime.queue.update_draft(tenant, item_id, data.get("draft_text") or "")
                    # Template edit invalidates pinned approval until re-approved (Step 1).
                    template_id = (item.task_type or (existing.task_type if existing else "") or "").strip()
                    if template_id:
                        runtime.authority.revoke_template_pins(
                            tenant, template_id, actor=tenant, reason="draft_edited_reapproval_required",
                        )
                    self._send_json(200, {"id": item.id, "status": item.status, "draft_text": item.draft_text, "template_pin_invalidated": bool(template_id)})
                except KeyError as exc:
                    self._send_json(404, {"error": str(exc)})
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc)})
                return

            # ---- Vision end-scope POST: intake / style / template / human SMS ----
            if self.path == "/intake/media":
                data = self._read_json()
                kind = (data.get("kind") or "").strip().lower()
                body = data.get("text") or data.get("transcript") or data.get("ocr_text") or data.get("body") or ""
                filename = data.get("filename") or data.get("name") or ""
                # Accept base64 media: sealed at rest (media_sealed). Extract from companion text.
                media_b64 = data.get("media_base64") or data.get("image_base64") or data.get("audio_base64") or ""
                if media_b64 and not body:
                    # No ASR/OCR in-process: keep sealed bytes + ask for text via a later pass.
                    body = ""
                try:
                    record = runtime.media_intake.accept(
                        tenant_id=tenant,
                        kind=kind,
                        filename=filename,
                        body=body,
                        media_b64=media_b64 or "",
                        task_type=data.get("task_type") or "",
                        opportunity_id=data.get("opportunity_id") or "",
                        meta={
                            "media_bytes": len(media_b64) if media_b64 else 0,
                            "has_media": bool(media_b64),
                            "source": data.get("source") or kind,
                        },
                        extract=True,
                    )
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc)})
                    return
                # Intake lands as drafts (never silent CRM writes).
                ctx = record.get("context") or {}
                fields = context_to_draft_fields(ctx)
                opportunity_id = record.get("opportunity_id") or ""
                task_type = (data.get("task_type") or "").strip()
                draft_text = ""
                draft_error = ""
                chained = None
                proposal_followup_id = ""
                if body and (opportunity_id or fields.get("contact_email") or fields.get("contact_name")):
                    if not opportunity_id:
                        opportunity_id = "INTAKE-" + record["id"][-8:].upper()
                    if kind == KIND_TEMPLATE or task_type in ("proposal", "proposal_recap", "estimate"):
                        # Proposal/template intake: compose the playbook email in
                        # the proposal_followup store (facts-only builder), so the
                        # Movement card opens the Review-email modal. Not a raw
                        # template dump into the generic queue.
                        from proposal_followup import extract_quote_facts, parse_proposal_filename
                        ctx_all = record.get("context") or {}
                        quote_facts = extract_quote_facts(body)
                        emails = list(ctx_all.get("emails") or [])
                        contact_email = fields.get("contact_email") or (emails[0] if emails else "")
                        # Customer name from intake facts (never the "there" default).
                        cust = (fields.get("customer_name") or ctx_all.get("contact_name") or "").strip()
                        if cust.lower() == "there":
                            cust = ""
                        cust = cust or (data.get("customer_name") or "").strip()
                        recipients = []
                        seen_emails = set()
                        if contact_email:
                            recipients.append({"email": contact_email, "name": cust})
                            seen_emails.add(contact_email.lower())
                        for em in emails:
                            if em.lower() not in seen_emails:
                                recipients.append({"email": em, "name": "", "relation": "family"})
                                seen_emails.add(em.lower())
                        lowered_body = (body or "").lower()
                        spanish_pref = ("spanish" in lowered_body) or ("español" in lowered_body)
                        attachment = None
                        att_in = data.get("attachment") or {}
                        media_b64 = data.get("media_base64") or data.get("image_base64") or data.get("audio_base64") or ""
                        if isinstance(att_in, dict) and (att_in.get("content_base64") or att_in.get("data_b64")):
                            attachment = att_in
                        elif isinstance(att_in, dict) and (att_in.get("filename") or att_in.get("name")):
                            # Filename-only attachment record (bytes may ride separately).
                            attachment = att_in
                        elif media_b64 and (filename or "").lower().endswith(".pdf"):
                            attachment = {
                                "filename": filename or "proposal.pdf",
                                "content_base64": media_b64,
                            }
                        if attachment is None:
                            parsed_pdf = parse_proposal_filename(body)
                            if parsed_pdf:
                                attachment = {"filename": parsed_pdf}
                        if attachment is None and (filename or "").strip().lower().endswith(".pdf"):
                            # The intake artifact itself is the proposal PDF —
                            # keep it as a filename-only record (content pending),
                            # never silently dropped from the draft.
                            attachment = {"filename": (filename or "").strip()}
                        pf_payload = {
                            "opportunity_id": opportunity_id,
                            "customer_name": cust,
                            "recipients": recipients,
                            "quote": quote_facts,
                            "language_preference": "es" if spanish_pref else "en",
                            "spanish_close": bool(spanish_pref),
                            "attachment": attachment,
                            "task_type": "proposal_followup",
                            "send_mode": "one",
                        }
                        # Company from intake facts (e.g. "Company: Acme Solar") —
                        # fills the profile path when it knows no company.
                        intake_company = (ctx_all.get("company_name") or fields.get("company_name") or "").strip()
                        if intake_company:
                            pf_payload["company_name"] = intake_company
                        if isinstance(data.get("company_profile"), dict) and data.get("company_profile"):
                            pf_payload["company_profile"] = data.get("company_profile")
                        if isinstance(data.get("signature"), dict) and data.get("signature"):
                            pf_payload["signature"] = data.get("signature")
                        try:
                            style = runtime.style_profiles.profile(tenant)
                            pf_result = runtime.proposal_followups.create(
                                tenant,
                                pf_payload,
                                style_sign_off=(style.get("sign_off") or ""),
                                sandbox=runtime.sandbox_on(tenant),
                            )
                            pf_drafts = pf_result.get("drafts") or []
                            if pf_drafts:
                                proposal_followup_id = pf_drafts[0].get("id") or ""
                                draft_text = pf_drafts[0].get("body") or ""
                                record["proposal_followup_id"] = proposal_followup_id
                                record["proposal_followup_ids"] = [d.get("id") for d in pf_drafts]
                                record["missing_facts"] = pf_result.get("missing_facts") or []
                                record["draft_text_preview"] = (draft_text or "")[:160]
                                record["recommended_action"] = f"Review proposal email for {opportunity_id}"
                                record["recommended_action_id"] = f"pf_review:{proposal_followup_id}"
                        except Exception as exc:
                            draft_error = str(exc)
                        task_type = task_type or "proposal_followup"
                    else:
                        task_type = task_type or "followup_touch"
                        try:
                            draft_text = runtime.generate_draft(tenant, task_type, fields, "en")
                            draft_text = apply_style(draft_text, runtime.style_profiles.profile(tenant), task_type=task_type)
                        except Exception as exc:
                            draft_error = str(exc)
                    if draft_text and not draft_error and not proposal_followup_id:
                        try:
                            from autopilot import assert_guardrails
                            assert_guardrails(draft_text, task_type)
                            item = runtime.queue.enqueue(
                                tenant, opportunity_id, task_type, draft_text,
                                to_email=fields.get("contact_email") or "",
                                sandbox=runtime.sandbox_on(tenant),
                            )
                            record["queue_item_id"] = item.id
                            record["draft_text_preview"] = (draft_text or "")[:160]
                            # Recommended next action for the movement item.
                            record["recommended_action"] = f"Review and approve {task_type.replace('_', ' ')} for {opportunity_id}"
                            record["recommended_action_id"] = f"approve:{item.id}"
                        except ValueError as exc:
                            draft_error = str(exc)
                record["draft_error"] = draft_error
                self._send_json(200, {
                    "intake": record,
                    "context": record.get("context") or {},
                    "queue_item_id": record.get("queue_item_id"),
                    "proposal_followup_id": proposal_followup_id,
                    "proposal_followup_ids": record.get("proposal_followup_ids") or [],
                    "movement": runtime.movement_payload(tenant),
                })
                return

            if self.path == "/style/learn":
                data = self._read_json()
                text = data.get("draft_text") or data.get("text") or ""
                try:
                    out = runtime.style_profiles.learn_from_draft(
                        tenant, text,
                        task_type=data.get("task_type") or "",
                        source=data.get("source") or "approved",
                    )
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc)})
                    return
                self._send_json(200, {**out, "summary": style_summary(out.get("profile"))})
                return

            if self.path == "/intake/retention":
                # Per-tenant retention days for intake media/PII (owner-gated, audited).
                if not self._require_role("owner"):
                    return
                data = self._read_json()
                try:
                    days = runtime.media_intake.set_retention_days(
                        tenant,
                        audio_days=data.get("audio_days"),
                        photo_days=data.get("photo_days"),
                        template_days=data.get("template_days"),
                    )
                except (ValueError, TypeError) as exc:
                    self._send_json(400, {"error": str(exc)})
                    return
                self._send_json(200, {"retention": days, "tenant_id": tenant})
                return

            if self.path == "/template/fill":
                data = self._read_json()
                template_body = data.get("template_body") or data.get("body") or ""
                context = data.get("context") or {}
                task_type = data.get("task_type") or "proposal"
                if not template_body.strip():
                    # Fall back to built-in proposal skeleton from context.
                    filled = builtin_proposal(context, language=data.get("language") or "en")
                else:
                    filled = fill_and_guard(template_body, context, language=data.get("language") or "en", task_type=task_type)
                out = {
                    **filled,
                    "task_type": task_type,
                    "disclaimer_locked": is_proposal_task(task_type),
                    "send_authority_enabled": SEND_AUTHORITY_ENABLED,
                }
                # Optional: enqueue as PENDING_APPROVAL draft.
                if filled.get("ok") and data.get("enqueue"):
                    opp = data.get("opportunity_id") or ""
                    if not opp:
                        self._send_json(400, {"error": "opportunity_id_required_to_enqueue"})
                        return
                    try:
                        item = runtime.queue.enqueue(
                            tenant, opp, task_type, filled.get("draft_text") or "",
                            to_email=(context.get("contact_email") or data.get("to_email") or ""),
                            sandbox=runtime.sandbox_on(tenant),
                        )
                        out["queue_item_id"] = item.id
                        out["status"] = item.status
                    except ValueError as exc:
                        self._send_json(400, {"error": str(exc)})
                        return
                self._send_json(200, out)
                return

            if self.path.startswith("/queue/") and self.path.endswith("/send_sms"):
                # Human one-push approve → send (SMS). NOT policy auto-send.
                item_id = self.path.split("/")[2]
                data = self._read_json() if self.headers.get("Content-Length") else {}
                to_phone = data.get("to_phone") or data.get("phone") or ""
                actor = (data.get("actor") or tenant or "").strip()
                if not actor:
                    actor = tenant

                def _rate_ok(key: str) -> bool:
                    return runtime.rate.allow(key, 20, 3600)

                def _chain(tid: str, sent_item: Any) -> Any:
                    from autopilot import chain_next_after_approve
                    return chain_next_after_approve(
                        tenant_id=tid,
                        queue_item=sent_item,
                        generate_draft=lambda tt, ctx, lang="en": runtime.generate_draft(tid, tt, ctx, lang),
                        enqueue=runtime.queue.enqueue,
                        language="en",
                        sandbox=runtime.sandbox_on(tid),
                    )

                try:
                    result = one_push_approve_send_sms(
                        tenant_id=tenant,
                        queue=runtime.queue,
                        authority=runtime.authority,
                        item_id=item_id,
                        actor=actor,
                        to_phone=to_phone,
                        provider=runtime.active_sms_provider(),
                        agent_id=(data.get("agent_id") or "closer"),
                        rate_allow=_rate_ok,
                        chain_next=_chain,
                    )
                except HumanSendError as exc:
                    code = 404 if exc.code == "not_found" else (429 if exc.code == "rate_limited" else 400)
                    self._send_json(code, exc.to_dict())
                    return
                # Style-learn from the human-approved body.
                try:
                    item = runtime.queue._get(tenant, item_id)
                    runtime.style_profiles.learn_from_draft(tenant, item.draft_text, task_type=item.task_type, source="sent")
                except Exception:
                    pass
                self._send_json(200, {**result, "movement": runtime.movement_payload(tenant)})
                return

            if self.path == "/style":
                # POST /style with draft_text = learn; GET /style returns profile.
                data = self._read_json()
                text = data.get("draft_text") or data.get("text") or ""
                if not text.strip():
                    self._send_json(400, {"error": "draft_text_required"})
                    return
                try:
                    out = runtime.style_profiles.learn_from_draft(tenant, text, task_type=data.get("task_type") or "", source="approved")
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc)})
                    return
                self._send_json(200, out)
                return

            if self.path == "/account/scope":
                data = self._read_json()
                # New: per-agent capability grant/revoke (owner-gated, audited). Send caps not grantable.
                if data.get("agent_id") or data.get("capability"):
                    if not self._require_role("owner"):
                        return
                    agent_id = (data.get("agent_id") or "").strip()
                    capability = (data.get("capability") or "").strip()
                    op = (data.get("op") or "grant").strip().lower()
                    if not agent_id or not capability:
                        self._send_json(400, {"error": "invalid_request", "message": "agent_id and capability are required."})
                        return
                    try:
                        if op == "revoke":
                            result = runtime.authority.revoke_scope(tenant, agent_id, capability, actor=tenant)
                        else:
                            result = runtime.authority.grant_scope(tenant, agent_id, capability, actor=tenant)
                        # Keep legacy visible scope label in sync for existing UI.
                        caps = set(result.get("scopes") or [])
                        legacy = "draft"
                        if "crm_write" in caps or "enroll_sequence" in caps or "spend" in caps:
                            legacy = "write-with-approve"
                        if "draft" in caps and len(caps) == 1:
                            legacy = "draft"
                        runtime.kill_switch.set_agent_scope(tenant, legacy if legacy in VALID_AGENT_SCOPES else "draft")
                        runtime.queue._log(tenant, agent_id, f"SCOPE_{op.upper()}:{capability}")
                        self._send_json(200, {
                            "agent_id": agent_id,
                            "scopes": result.get("scopes", []),
                            "scope": runtime.kill_switch.get_agent_scope(tenant),
                            "grantable_capabilities": list(GRANTABLE_CAPABILITIES),
                            "send_authority_enabled": SEND_AUTHORITY_ENABLED,
                        })
                    except ValueError as exc:
                        self._send_json(400, {"error": str(exc)})
                    return
                # Legacy path: coarse scope string (kept for backward compat).
                if not self._require_role("owner", "manager"):
                    return
                scope = (data.get("scope") or "").strip()
                try:
                    saved = runtime.kill_switch.set_agent_scope(tenant, scope)
                    runtime.queue._log(tenant, "scope", f"AGENT_SCOPE_SET:{saved}")
                    runtime.authority.append_audit(
                        tenant_id=tenant, agent_id="", action="legacy_scope_set", authority_state=AUTH_GATED,
                        policy_clause="owner_gated_legacy_scope",
                        before={}, after={"scope": saved}, reversibility="reversible", reversible=True,
                        actor=tenant, detail=f"Legacy scope set to {saved}",
                    )
                    self._send_json(200, {"scope": saved, "valid_scopes": list(VALID_AGENT_SCOPES), "send_authority_enabled": SEND_AUTHORITY_ENABLED})
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc)})
                return

            if self.path == "/authority/freeze":
                if not self._require_role("owner"):
                    return
                data = self._read_json()
                agent_id = (data.get("agent_id") or "").strip()
                frozen = bool(data.get("frozen"))
                reason = (data.get("reason") or "").strip()
                if not agent_id:
                    self._send_json(400, {"error": "invalid_request", "message": "agent_id is required."})
                    return
                rec = runtime.authority.set_freeze(tenant, agent_id, frozen=frozen, actor=tenant, reason=reason)
                runtime.queue._log(tenant, agent_id, "AGENT_FROZEN" if frozen else "AGENT_UNFROZEN")
                self._send_json(200, rec)
                return
            if self.path == "/authority/policy":
                if not self._require_role("owner"):
                    return
                data = self._read_json()
                try:
                    cfg = runtime.authority.set_policy_config(tenant, data.get("config") or data, actor=tenant)
                except (ValueError, TypeError) as exc:
                    self._send_json(400, {"error": "invalid_policy_config", "message": str(exc)})
                    return
                runtime.queue._log(tenant, "policy", "AUTH_POLICY_CONFIG_SET")
                self._send_json(200, {"config": cfg, "send_authority_enabled": SEND_AUTHORITY_ENABLED})
                return
            if self.path == "/authority/rung/raise":
                if not self._require_role("owner"):
                    return
                data = self._read_json()
                agent_id = (data.get("agent_id") or "").strip()
                rung = (data.get("rung") or "draft_only").strip()
                reason = (data.get("reason") or "").strip()
                if not agent_id:
                    self._send_json(400, {"error": "invalid_request", "message": "agent_id is required."})
                    return
                try:
                    rec = runtime.authority.raise_rung(tenant, agent_id, rung=rung, actor=tenant, reason=reason)
                except ValueError as exc:
                    self._send_json(400, {"error": "rung_denied", "message": str(exc)})
                    return
                runtime.queue._log(tenant, agent_id, f"RUNG_RAISED:{rung}")
                self._send_json(200, {**rec, "send_authority_enabled": SEND_AUTHORITY_ENABLED})
                return
            if self.path == "/authority/template/approve":
                if not self._require_role("owner"):
                    return
                data = self._read_json()
                template_id = (data.get("template_id") or data.get("task_type") or "").strip()
                task_type = (data.get("task_type") or template_id).strip()
                draft_text = data.get("draft_text") or ""
                if not template_id or not draft_text:
                    self._send_json(400, {"error": "invalid_request", "message": "template_id (or task_type) and draft_text are required."})
                    return
                rec = runtime.authority.approve_template_pin(tenant, template_id, task_type, draft_text, actor=tenant)
                runtime.queue._log(tenant, template_id, "TEMPLATE_PIN_APPROVED")
                self._send_json(200, rec)
                return
            if self.path == "/authority/template/revoke":
                if not self._require_role("owner"):
                    return
                data = self._read_json()
                template_id = (data.get("template_id") or "").strip()
                reason = (data.get("reason") or "revoked").strip()
                if not template_id:
                    self._send_json(400, {"error": "invalid_request", "message": "template_id is required."})
                    return
                count = runtime.authority.revoke_template_pins(tenant, template_id, actor=tenant, reason=reason)
                runtime.queue._log(tenant, template_id, f"TEMPLATE_PIN_REVOKED:{count}")
                self._send_json(200, {"template_id": template_id, "revoked": count})
                return
            if self.path == "/authority/complaint":
                # Concrete complaint signal (hard bounce/spam complaint/bad send mark). Owner/manager can mark.
                if not self._require_role("owner", "manager"):
                    return
                data = self._read_json()
                agent_id = (data.get("agent_id") or "closer").strip() or "closer"
                signal = (data.get("signal") or "").strip().lower()
                item_id = (data.get("item_id") or "").strip()
                detail = (data.get("detail") or "").strip()
                if signal not in COMPLAINT_SIGNALS:
                    self._send_json(400, {"error": "invalid_signal", "message": f"signal must be one of: {sorted(COMPLAINT_SIGNALS)}"})
                    return
                try:
                    rec = runtime.authority.record_complaint_signal(
                        tenant_id=tenant, agent_id=agent_id, signal=signal, actor=tenant, item_id=item_id, detail=detail,
                    )
                except ValueError as exc:
                    self._send_json(400, {"error": "invalid_request", "message": str(exc)})
                    return
                runtime.queue._log(tenant, item_id or agent_id, f"COMPLAINT_SIGNAL:{signal}")
                self._send_json(200, {"ok": True, "demotion": rec, "signal": signal})
                return
            if self.path == "/account/flags":
                if not self._require_role("owner"):
                    return
                data = self._read_json()
                flags = data.get("flags")
                try:
                    saved = runtime.kill_switch.set_flags(tenant, flags)
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc)})
                    return
                runtime.queue._log(tenant, "flags", f"FLAGS_SET:{format_flags(saved)}")
                self._send_json(200, {
                    "flags": saved,
                    "known_flags": list(KNOWN_FLAGS),
                    "global_flags": runtime.kill_switch.global_flags(),
                })
                return

            if self.path == "/account/security":
                if not self._require_role("owner"):
                    return
                data = self._read_json()
                sso_required = data.get("sso_required")
                two_factor_required = data.get("two_factor_required")
                try:
                    saved = runtime.kill_switch.set_security_flags(
                        tenant,
                        sso_required=bool(sso_required) if sso_required is not None else None,
                        two_factor_required=bool(two_factor_required) if two_factor_required is not None else None,
                    )
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc)})
                    return
                runtime.queue._log(tenant, "security", f"SECURITY_FLAGS:{saved}")
                sec = runtime.kill_switch.security_flags(tenant)
                self._send_json(200, {
                    **saved,
                    **sec,
                    "message": (
                        "sso_required is a rollout gate, not an IdP. "
                        "two_factor_required records intent; TOTP is not implemented in this build."
                    ),
                })
                return

            if self.path == "/org/pack":
                # Owner-gated industry pack setting (audited).
                if not self._require_role("owner"):
                    return
                data = self._read_json()
                pack = (data.get("pack") or data.get("industry_pack") or "").strip()
                try:
                    out = runtime.orgs.set_industry_pack(tenant, pack, actor=self._session_context().get("user_email", ""))
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc)})
                    return
                runtime.queue._log(tenant, "org", f"ORG_PACK_SET:{out['industry_pack']}")
                self._send_json(200, out)
                return

            if self.path == "/org/invites":
                # Owner/manager invites by email (verification-code style token).
                if not self._require_role("owner", "manager"):
                    return
                data = self._read_json()
                email = (data.get("email") or "").strip().lower()
                role = (data.get("role") or "rep").strip()
                st = runtime.kill_switch.check(tenant)
                try:
                    invite = runtime.orgs.create_invite(
                        tenant, email, role=role,
                        invited_by=self._session_context().get("user_email", ""),
                    )
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc), "message": str(exc)})
                    return
                if not runtime.orgs.has_open_seat(tenant, st.plan, st.seats):
                    self._send_json(409, {
                        "error": "seat_limit_reached",
                        "message": "No open seats left on this plan. Upgrade or remove a member first.",
                        "seat_limit": runtime.orgs.seat_limit(st.plan, st.seats),
                    })
                    return
                runtime.queue._log(tenant, "org", f"ORG_INVITE:{email}:{role}")
                delivered = self._deliver_verify_code(email, f"join:{invite['token']}")
                self._send_json(200, {
                    "invite": {
                        "email": invite["email"],
                        "role": invite["role"],
                        "expires_at": invite["expires_at"],
                        "org_id": invite["org_id"],
                    },
                    "token": invite["token"],
                    "join_link": f"/join?token={invite['token']}",
                    "delivery": delivered,
                })
                return

            if self.path == "/org/invites/accept":
                # Invitee signs up/in first, then accepts with the one-shot token.
                if not (tenant or "").strip():
                    self._send_json(401, {"error": "sign_in_required", "message": "Sign in, then accept the invite."})
                    return
                data = self._read_json()
                token = (data.get("token") or "").strip()
                if not token:
                    self._send_json(400, {"error": "token_required"})
                    return
                ctx = self._session_context()
                user_email = ctx.get("user_email", "")
                st = runtime.kill_switch.check(tenant)
                try:
                    result = runtime.orgs.accept_invite(token, user_email, plan=st.plan, seats=st.seats)
                except PermissionError as exc:
                    code = "invite_email_mismatch" if "mismatch" in str(exc) else "seat_limit_reached"
                    self._send_json(403, {"error": code, "message": str(exc)})
                    return
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc), "message": str(exc)})
                    return
                runtime.queue._log(result["org_id"], "org", f"ORG_INVITE_ACCEPTED:{user_email}")
                self._send_json(200, result)
                return

            if self.path == "/account/role":
                # Owner can set the workspace role: owner|manager|rep|field-tech.
                if not self._require_role("owner"):
                    return
                data = self._read_json()
                role = (data.get("role") or "").strip()
                if role not in VALID_ROLES:
                    self._send_json(400, {
                        "error": "invalid_role",
                        "message": f"role must be one of: {', '.join(VALID_ROLES)}",
                    })
                    return
                ctx = self._session_context()
                target_email = (data.get("email") or ctx.get("user_email") or "").strip().lower()
                # Self-lockout guard: last owner cannot demote themselves.
                try:
                    saved = runtime.orgs.set_member_role(tenant, target_email, role, actor=ctx.get("user_email", ""))
                except PermissionError:
                    self._send_json(409, {
                        "error": "last_owner_cannot_demote",
                        "message": "You are the last owner. Promote another member to owner before changing your role.",
                    })
                    return
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc)})
                    return
                runtime.kill_switch.set_role(tenant, saved)
                if target_email:
                    runtime.auth.set_user_role(target_email, saved)
                runtime.queue._log(tenant, "role", f"ROLE_SET:{saved}")
                self._send_json(200, {"role": saved, "valid_roles": list(VALID_ROLES)})
                return

            if self.path.startswith("/agents/") and self.path.endswith("/pause"):
                parts = self.path.split("/")
                agent_id = parts[2] if len(parts) > 3 else ""
                data = self._read_json()
                paused = bool(data.get("paused"))
                try:
                    agent = runtime.agents.set_paused(tenant, agent_id, paused)
                    runtime.queue._log(tenant, agent_id, "AGENT_PAUSED" if paused else "AGENT_RESUMED")
                    self._send_json(200, {"agent": agent})
                except KeyError as exc:
                    self._send_json(404, {"error": str(exc)})
                return

            if self.path.startswith("/agents/") and self.path.endswith("/dry_run"):
                parts = self.path.split("/")
                agent_id = parts[2] if len(parts) > 3 else ""
                data = self._read_json()
                dry = bool(data.get("dry_run"))
                try:
                    agent = runtime.agents.set_dry_run(tenant, agent_id, dry)
                    self._send_json(200, {"agent": agent})
                except KeyError as exc:
                    self._send_json(404, {"error": str(exc)})
                return

            if self.path == "/sequences":
                data = self._read_json()
                try:
                    seq = runtime.sequences.create_sequence(
                        tenant,
                        data.get("name") or "Untitled sequence",
                        steps=data.get("steps"),
                        stop_on_reply=bool(data.get("stop_on_reply", True)),
                        trigger_stage=data.get("trigger_stage") or "",
                    )
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc)})
                    return
                self._send_json(200, {"sequence": seq})
                return

            if self.path == "/sequences/reply":
                data = self._read_json()
                try:
                    res = runtime.sequences.mark_reply(
                        tenant,
                        opportunity_id=data.get("opportunity_id") or "",
                        enrollment_id=data.get("enrollment_id") or "",
                    )
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc)})
                    return
                self._send_json(200, res)
                return

            if self.path == "/sequences/advance":
                created = runtime.sequences.advance(
                    tenant,
                    queue=runtime.queue,
                    draft_fn=lambda task_type, ctx: runtime.generate_draft(tenant, task_type, ctx),
                )
                self._send_json(200, {"created": created, "count": len(created)})
                return

            if self.path.startswith("/sequences/") and self.path.endswith("/enroll"):
                seq_id = self.path.split("/")[2]
                data = self._read_json()
                try:
                    enr = runtime.sequences.enroll(
                        tenant,
                        seq_id,
                        data.get("opportunity_id") or "",
                        contact_email=data.get("contact_email") or "",
                        trigger=data.get("trigger") or "manual",
                        sandbox=runtime.sandbox_on(tenant),
                    )
                except KeyError as exc:
                    self._send_json(404, {"error": str(exc)})
                    return
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc)})
                    return
                created = runtime.sequences.advance(
                    tenant,
                    queue=runtime.queue,
                    draft_fn=lambda task_type, ctx: runtime.generate_draft(tenant, task_type, ctx),
                )
                self._send_json(200, {"enrollment": enr, "created": created})
                return

            if self.path == "/pipeline/stage":
                data = self._read_json()
                opp = (data.get("opportunity_id") or "").strip()
                stage = (data.get("stage") or "").strip()
                if not opp or not stage:
                    self._send_json(400, {"error": "invalid_request", "message": "opportunity_id and stage are required."})
                    return
                sandbox = runtime.sandbox_on(tenant)
                enrolled = runtime.sequences.enroll_on_stage(
                    tenant,
                    opp,
                    stage,
                    contact_email=data.get("contact_email") or "",
                    sandbox=sandbox,
                )
                created = []
                if enrolled:
                    created = runtime.sequences.advance(
                        tenant,
                        queue=runtime.queue,
                        draft_fn=lambda task_type, ctx: runtime.generate_draft(tenant, task_type, ctx),
                    )
                # Phase C: Won transition opens the delivery handoff checklist.
                delivery = None
                if is_won_stage(stage):
                    delivery = runtime.delivery.create_for_won(tenant, opp, stage=stage, sandbox=sandbox)
                deal = self._find_deal(tenant, opp)
                if deal is not None:
                    deal["stage"] = stage
                    if is_won_stage(stage):
                        deal["is_won"] = True
                self._send_json(200, {
                    "opportunity_id": opp,
                    "stage": stage,
                    "enrolled": enrolled,
                    "created": created,
                    "delivery": delivery,
                    "won": is_won_stage(stage),
                })
                return

            if self.path == "/delivery/step":
                data = self._read_json()
                opp = (data.get("opportunity_id") or "").strip()
                step = (data.get("step") or data.get("code") or "").strip()
                if not opp or not step:
                    self._send_json(400, {"error": "invalid_request", "message": "opportunity_id and step are required."})
                    return
                done = data.get("done")
                note = (data.get("note") or "").strip()
                try:
                    updated = runtime.delivery.toggle_step(
                        tenant,
                        opp,
                        step,
                        done=None if done is None else bool(done),
                        mode=runtime.queue_mode(tenant),
                        note=note,
                    )
                except ValueError as exc:
                    self._send_json(400, {"error": "invalid_request", "message": str(exc)})
                    return
                except KeyError as exc:
                    self._send_json(404, {"error": "not_found", "message": str(exc)})
                    return
                self._send_json(200, {
                    "checklist": updated,
                    "progress": runtime.delivery.progress(tenant, opp, mode=runtime.queue_mode(tenant)),
                })
                return

            if self.path == "/second-chance/enroll":
                data = self._read_json()
                opp = (data.get("opportunity_id") or "").strip()
                if not opp:
                    self._send_json(400, {"error": "invalid_request", "message": "opportunity_id is required."})
                    return
                seq_id = (data.get("sequence_id") or "").strip()
                if seq_id:
                    seq = runtime.sequences.get_sequence(tenant, seq_id)
                    if not seq:
                        self._send_json(404, {"error": "sequence_not_found"})
                        return
                else:
                    seq_id = runtime.sequences.reengage_sequence_id(tenant)
                deal = self._find_deal(tenant, opp)
                contact_email = (data.get("contact_email") or (deal or {}).get("email") or "").strip()
                enrollment = runtime.sequences.enroll(
                    tenant,
                    seq_id,
                    opp,
                    contact_email=contact_email,
                    trigger="second-chance",
                    sandbox=runtime.sandbox_on(tenant),
                )
                created = runtime.sequences.advance(
                    tenant,
                    queue=runtime.queue,
                    draft_fn=lambda task_type, ctx: runtime.generate_draft(tenant, task_type, ctx),
                )
                if deal is not None:
                    deal["second_chance_enrolled"] = True
                self._send_json(200, {
                    "enrollment": enrollment,
                    "created": created,
                    "sequence_id": seq_id,
                    "opportunity_id": opp,
                })
                return

            # ---- Proposal follow-up out-of-box flow (draft-only, human one-push) ----
            if self.path == "/proposal-followup/draft":
                data = self._read_json()
                # Prefill from deal data (read-only CRM); the user's corrections win.
                opp_id = (data.get("opportunity_id") or "").strip()
                deal = self._find_deal(tenant, opp_id) if opp_id else None
                if deal:
                    data.setdefault("customer_name", deal.get("name") or deal.get("customer_name") or "")
                    if not data.get("recipients"):
                        deal_email = (deal.get("email") or deal.get("contact_email") or "").strip()
                        if deal_email:
                            data["recipients"] = [{"email": deal_email, "name": data.get("customer_name") or ""}]
                    if not data.get("quote"):
                        quote = dict(deal.get("quote") or {}) if isinstance(deal.get("quote"), dict) else {}
                        for key in ("monthly_payment", "system_size", "annual_kwh", "financing_product",
                                    "rate", "escalator", "expiration", "quote_number"):
                            if deal.get(key) and not quote.get(key):
                                quote[key] = deal.get(key)
                        if quote:
                            data["quote"] = quote
                    if not data.get("language") and not data.get("language_preference"):
                        notes = f"{deal.get('notes') or ''} {deal.get('language_preference') or ''}".lower()
                        if "spanish" in notes or "español" in notes:
                            data["language_preference"] = "es"
                try:
                    style = runtime.style_profiles.profile(tenant)
                    result = runtime.proposal_followups.create(
                        tenant,
                        data,
                        style_sign_off=(style.get("sign_off") or ""),
                        sandbox=runtime.sandbox_on(tenant),
                    )
                except ProposalFollowupError as exc:
                    self._send_json(400, exc.to_dict())
                    return
                self._send_json(200, {
                    **result,
                    "screens": [proposal_screen(d) for d in result.get("drafts") or []],
                    "send_authority_enabled": SEND_AUTHORITY_ENABLED,
                })
                return

            if self.path.startswith("/proposal-followup/"):
                parts = [p for p in self.path.split("?")[0].split("/") if p]
                if len(parts) == 2 and parts[1] == "company":
                    data = self._read_json()
                    prof = runtime.proposal_followups.save_company_profile(tenant, data.get("company_profile") or data)
                    self._send_json(200, {"company_profile": prof})
                    return

                def _pf_chain(tid: str, sent_rec: Any) -> Any:
                    return runtime.proposal_followups.chain_nudge(
                        tid, sent_rec, sandbox=runtime.sandbox_on(tid),
                    )

                def _pf_send(item_id: str, data: Dict[str, Any], require_preapproval: bool) -> None:
                    try:
                        result = one_push_approve_send_email(
                            tenant_id=tenant,
                            store=runtime.proposal_followups,
                            authority=runtime.authority,
                            item_id=item_id,
                            actor=(data.get("actor") or tenant or "").strip() or tenant,
                            provider=runtime.active_email_provider(),
                            agent_id=(data.get("agent_id") or "closer"),
                            rate_allow=lambda key: runtime.rate.allow(key, 20, 3600),
                            chain_next=_pf_chain,
                            require_preapproval=require_preapproval,
                            sandbox=runtime.sandbox_on(tenant),
                        )
                    except ProposalFollowupError as exc:
                        code = 404 if exc.code == "not_found" else (429 if exc.code == "rate_limited" else 400)
                        self._send_json(code, exc.to_dict())
                        return
                    try:
                        sent_rec = runtime.proposal_followups.get(tenant, item_id)
                        runtime.style_profiles.learn_from_draft(
                            tenant, sent_rec.get("body") or "",
                            task_type=sent_rec.get("task_type") or "", source="sent",
                        )
                    except Exception:
                        pass
                    self._send_json(200, {**result, "movement": runtime.movement_payload(tenant)})

                if len(parts) == 3:
                    item_id, action = parts[1], parts[2]
                    data = self._read_json() if self.headers.get("Content-Length") else {}
                    if action == "approve_send":
                        _pf_send(item_id, data, require_preapproval=False)
                        return
                    if action == "send":
                        # Send only when this exact email (recipients+body+attachment) is approved.
                        _pf_send(item_id, data, require_preapproval=True)
                        return
                    try:
                        if action == "edit":
                            rec = runtime.proposal_followups.update(tenant, item_id, data)
                        elif action == "approve":
                            rec = runtime.proposal_followups.approve(
                                tenant, item_id, actor=(data.get("actor") or tenant or "").strip() or tenant,
                            )
                        elif action == "mark_sent":
                            rec = runtime.proposal_followups.mark_sent(
                                tenant, item_id,
                                actor=(data.get("actor") or tenant or "").strip() or tenant,
                                provider=(data.get("provider") or "manual"),
                                provider_id=(data.get("provider_id") or ""),
                            )
                            chained = _pf_chain(tenant, rec)
                            self._send_json(200, {
                                "item": rec,
                                "chained": chained,
                                "movement": runtime.movement_payload(tenant),
                            })
                            return
                        else:
                            self._send_json(404, {"error": "not_found"})
                            return
                    except ProposalFollowupError as exc:
                        self._send_json(400, exc.to_dict())
                        return
                    except KeyError as exc:
                        self._send_json(404, {"error": "not_found", "message": str(exc)})
                        return
                    self._send_json(200, {"item": rec, "screen": proposal_screen(rec)})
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


def require_writable_data_dir() -> None:
    """Refuse to boot when HANDL_DATA_DIR / the data dir is not writable (volume mis-mount)."""
    d = data_dir()
    try:
        d.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise SystemExit(f"Refusing to start: data dir {d} is not usable: {exc}")
    probe = d / ".handl-write-probe"
    try:
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
    except OSError as exc:
        raise SystemExit(
            f"Refusing to start: data dir {d} is not writable ({exc}). "
            "Mount a Railway volume at this path and set HANDL_DATA_DIR to it."
        )


def run_server(host: str = "", port: int = 0) -> None:
    bind_host = host or os.environ.get("HOST", "0.0.0.0" if os.environ.get("PORT") else "127.0.0.1")
    bind_port = port or int(os.environ.get("PORT", "8080"))
    config = HandlConfig.from_env()
    config.validate()
    require_writable_data_dir()
    harden_data_dir()
    runtime = HandlRuntime(config=config)
    schedule_daily_backup()
    # Startup + periodic retention sweep: deletes expired media/PII and audits.
    schedule_media_purge(runtime.media_intake)
    # Phase 5: scheduler daemon — due sequence steps, daily digest email, nudge chain.
    from scheduler import Scheduler
    Scheduler.from_runtime(runtime).start()
    server = ThreadingHTTPServer((bind_host, bind_port), create_handler(runtime))
    server.daemon_threads = True
    print(f"Handl headless backend listening on http://{bind_host}:{bind_port}")
    server.serve_forever()


if __name__ == "__main__":
    run_server()
