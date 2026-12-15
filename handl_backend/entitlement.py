"""Subscription entitlement, trial clock, free-for-few, feature flags, and backend kill switch."""

import db as dbmod
import hmac
import json
import os
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

from auth_store import data_dir


VALID_AGENT_SCOPES = ("read-only", "draft", "write-with-approve", "write-live")
DEFAULT_AGENT_SCOPE = "write-with-approve"
DEFAULT_AI_CREDITS = 1000


class CreditExhaustedError(PermissionError):
    """A platform-key LLM call was blocked at zero AI credits."""


def platform_ai_key() -> str:
    """The platform's own OpenAI key. Empty means bring-your-own AI."""
    return (os.environ.get("HANDL_PLATFORM_OPENAI_KEY") or "").strip()


def platform_ai_enabled() -> bool:
    """True when the platform pays for LLM calls and enforces the credit meter."""
    return bool(platform_ai_key())

# Roles (Phase B2). Rank is used for "at least" checks on sensitive routes.
VALID_ROLES = ("owner", "manager", "rep", "field-tech")
ROLE_RANK = {"field-tech": 1, "rep": 2, "manager": 3, "owner": 4}
DEFAULT_ROLE = "owner"
# Legacy "member" predates the role model; treat a sole-account member as owner.
LEGACY_ROLE_ALIASES = {"member": "owner"}

TRIAL_DAYS = 14
FREE_MAX_SEATS = 3
FREE_TRIAGE_DAILY_LIMIT = 5

# Staged-rollout flags (global HANDL_FLAGS env and/or per-tenant entitlement flags).
KNOWN_FLAGS = (
    "adoption_coach",
    "free_tier",
    "roles_visibility",
    "sso_copy",
    "trial_banner",
    "voice_coach",
    "whats_new",
)


def normalize_role(role: Optional[str]) -> str:
    raw = (role or "").strip().lower()
    raw = LEGACY_ROLE_ALIASES.get(raw, raw)
    return raw if raw in VALID_ROLES else DEFAULT_ROLE


def role_allows(role: Optional[str], minimum: str = "owner") -> bool:
    """True when `role` is at least as privileged as `minimum`."""
    return ROLE_RANK.get(normalize_role(role), 0) >= ROLE_RANK.get(minimum, 99)


def filter_visible(role: Optional[str], user_email: str, items: List[Dict[str, Any]], owner_key: str = "owner_email") -> List[Dict[str, Any]]:
    """Visibility groups: rep/field-tech see own (or unassigned) deals; manager/owner see all.

    Unassigned (`owner_email` empty) stays visible to everyone so shared work is not lost.
    An owner that is not an email (legacy org_id keys) is treated as unassigned.
    """
    normalized = normalize_role(role)
    if normalized in ("owner", "manager"):
        return list(items or [])
    user = (user_email or "").strip().lower()
    out = []
    for item in items or []:
        owner = (item.get(owner_key) or "").strip().lower()
        if not owner or owner == user or ("@" not in owner):
            out.append(item)
    return out


def parse_flags(raw: Optional[str]) -> List[str]:
    if not raw:
        return []
    out: List[str] = []
    for part in str(raw).replace(",", " ").split():
        flag = part.strip().lower()
        if flag and flag not in out:
            out.append(flag)
    return out


def format_flags(flags: Optional[List[str]]) -> str:
    return ",".join(sorted(set(flags or [])))


@dataclass
class SubscriptionStatus:
    tenant_id: str
    active: bool
    plan: str
    reason: str = "active"
    created_at: float = 0.0
    expires_at: Optional[float] = None
    role: str = "owner"
    trial_expires_at: Optional[float] = None
    seats: int = 1
    flags: str = ""
    sso_required: bool = False
    two_factor_required: bool = False

    @property
    def effective_role(self) -> str:
        return normalize_role(self.role)

    def trial_days_left(self, now: Optional[float] = None) -> Optional[int]:
        if not self.trial_expires_at:
            return None
        now = time.time() if now is None else now
        if self.trial_expires_at <= now:
            return 0
        return int((self.trial_expires_at - now) // 86400) + (1 if (self.trial_expires_at - now) % 86400 else 0)

    def plan_tier(self) -> str:
        """Billing tier label: pro | trial | free | none."""
        if self.active and self.plan == "trial":
            return "trial"
        if self.active and self.plan == "free":
            return "free"
        if self.active and self.plan in ("pro", "enterprise"):
            return "pro"
        return "none"


class EntitlementKillSwitch:
    """Centralized gate that suspends autonomous execution when unpaid."""

    def __init__(self, db_path: str = "") -> None:
        self.db_path = Path(db_path) if db_path else data_dir() / "handl.db"
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = dbmod.connection(self.db_path)
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS tenants (tenant_id TEXT PRIMARY KEY, active INTEGER, plan TEXT, reason TEXT, created_at REAL DEFAULT 0, expires_at REAL, role TEXT DEFAULT 'owner')"
        )
        self._ensure_cols()
        self._conn.commit()
        dbmod.ensure_schema(str(self.db_path))
        self._tenants: Dict[str, SubscriptionStatus] = {}
        for row in self._conn.execute(
            "SELECT tenant_id, active, plan, reason, created_at, expires_at, role, trial_expires_at, seats, flags, sso_required, two_factor_required FROM tenants"
        ):
            self._tenants[row[0]] = SubscriptionStatus(
                row[0], bool(row[1]), row[2], row[3], row[4] or 0.0, row[5],
                row[6] or DEFAULT_ROLE, row[7], int(row[8] or 1), row[9] or "",
                bool(row[10]), bool(row[11]),
            )

    def _ensure_cols(self) -> None:
        cols = {r[1] for r in self._conn.execute("PRAGMA table_info(tenants)")}
        if "created_at" not in cols:
            self._conn.execute("ALTER TABLE tenants ADD COLUMN created_at REAL DEFAULT 0")
        if "expires_at" not in cols:
            self._conn.execute("ALTER TABLE tenants ADD COLUMN expires_at REAL")
        if "role" not in cols:
            self._conn.execute("ALTER TABLE tenants ADD COLUMN role TEXT DEFAULT 'owner'")
        if "agent_scope" not in cols:
            self._conn.execute("ALTER TABLE tenants ADD COLUMN agent_scope TEXT DEFAULT 'write-with-approve'")
        if "ai_credits_total" not in cols:
            self._conn.execute("ALTER TABLE tenants ADD COLUMN ai_credits_total INTEGER DEFAULT 1000")
        if "ai_credits_used" not in cols:
            self._conn.execute("ALTER TABLE tenants ADD COLUMN ai_credits_used INTEGER DEFAULT 0")
        if "sandbox" not in cols:
            self._conn.execute("ALTER TABLE tenants ADD COLUMN sandbox INTEGER DEFAULT 0")
        if "trial_expires_at" not in cols:
            self._conn.execute("ALTER TABLE tenants ADD COLUMN trial_expires_at REAL")
        if "seats" not in cols:
            self._conn.execute("ALTER TABLE tenants ADD COLUMN seats INTEGER DEFAULT 1")
        if "flags" not in cols:
            self._conn.execute("ALTER TABLE tenants ADD COLUMN flags TEXT DEFAULT ''")
        if "blocked_domains" not in cols:
            self._conn.execute("ALTER TABLE tenants ADD COLUMN blocked_domains TEXT DEFAULT ''")
        if "sso_required" not in cols:
            self._conn.execute("ALTER TABLE tenants ADD COLUMN sso_required INTEGER DEFAULT 0")
        if "two_factor_required" not in cols:
            self._conn.execute("ALTER TABLE tenants ADD COLUMN two_factor_required INTEGER DEFAULT 0")
        if "sandbox_used" not in cols:
            self._conn.execute("ALTER TABLE tenants ADD COLUMN sandbox_used INTEGER DEFAULT 0")
        if "free_triage_day" not in cols:
            self._conn.execute("ALTER TABLE tenants ADD COLUMN free_triage_day TEXT DEFAULT ''")
        if "free_triage_used" not in cols:
            self._conn.execute("ALTER TABLE tenants ADD COLUMN free_triage_used INTEGER DEFAULT 0")
        if "setup_score" not in cols:
            self._conn.execute("ALTER TABLE tenants ADD COLUMN setup_score INTEGER DEFAULT 0")
        if "setup_state" not in cols:
            self._conn.execute("ALTER TABLE tenants ADD COLUMN setup_state TEXT DEFAULT '{}'")
        if "setup_updated_at" not in cols:
            self._conn.execute("ALTER TABLE tenants ADD COLUMN setup_updated_at REAL DEFAULT 0")

    def _row(self, tenant_id: str) -> Optional[tuple]:
        tid = (tenant_id or "").strip().lower()
        if not tid:
            return None
        return self._conn.execute(
            "SELECT tenant_id, active, plan, reason, created_at, expires_at, role, trial_expires_at, seats, flags, sso_required, two_factor_required FROM tenants WHERE tenant_id = ?",
            (tid,),
        ).fetchone()

    def _cache_from_row(self, row: tuple) -> SubscriptionStatus:
        return SubscriptionStatus(
            row[0], bool(row[1]), row[2], row[3], row[4] or 0.0, row[5],
            row[6] or DEFAULT_ROLE, row[7], int(row[8] or 1), row[9] or "",
            bool(row[10]), bool(row[11]),
        )

    def set_status(
        self,
        tenant_id: str,
        active: bool,
        plan: str = "pro",
        reason: str = "active",
        expires_at: Optional[float] = None,
        role: Optional[str] = None,
        trial_expires_at: Optional[float] = None,
        seats: Optional[int] = None,
        flags: Optional[str] = None,
        sso_required: Optional[bool] = None,
        two_factor_required: Optional[bool] = None,
    ) -> None:
        tid = tenant_id.strip().lower()
        if not tid:
            return
        existing = self._tenants.get(tid)
        created_at = existing.created_at if existing and existing.created_at else time.time()
        role_val = normalize_role(role or (existing.role if existing else None))
        trial_val = trial_expires_at if trial_expires_at is not None else (existing.trial_expires_at if existing else None)
        seats_val = seats if seats is not None else (existing.seats if existing else 1)
        flags_val = flags if flags is not None else (existing.flags if existing else "")
        sso_val = (sso_required if sso_required is not None else (existing.sso_required if existing else False))
        tfa_val = (two_factor_required if two_factor_required is not None else (existing.two_factor_required if existing else False))
        # Free tier is capped at 1–3 seats (free-for-few beachhead).
        if plan == "free":
            seats_val = max(1, min(FREE_MAX_SEATS, int(seats_val or 1)))
        self._tenants[tid] = SubscriptionStatus(
            tid, active, plan, reason, created_at, expires_at, role_val,
            trial_val, int(seats_val or 1), flags_val or "", bool(sso_val), bool(tfa_val),
        )
        self._conn.execute(
            """INSERT INTO tenants (tenant_id, active, plan, reason, created_at, expires_at, role, trial_expires_at, seats, flags, sso_required, two_factor_required)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(tenant_id) DO UPDATE SET
                 active = excluded.active, plan = excluded.plan, reason = excluded.reason,
                 created_at = excluded.created_at, expires_at = excluded.expires_at, role = excluded.role,
                 trial_expires_at = excluded.trial_expires_at, seats = excluded.seats, flags = excluded.flags,
                 sso_required = excluded.sso_required, two_factor_required = excluded.two_factor_required""",
            (
                tid, int(active), plan, reason, created_at, expires_at, role_val,
                trial_val, int(seats_val or 1), flags_val or "", int(bool(sso_val)), int(bool(tfa_val)),
            ),
        )
        self._conn.commit()

    def start_trial(self, tenant_id: str, days: int = TRIAL_DAYS) -> SubscriptionStatus:
        """14-day Pro preview. After expiry, Pro actions gate to Stripe again."""
        tid = (tenant_id or "").strip().lower()
        if not tid:
            raise ValueError("INVALID_TENANT")
        days = max(1, int(days))
        trial_expires = time.time() + days * 86400
        existing = self._tenants.get(tid)
        role_val = normalize_role(existing.role if existing else DEFAULT_ROLE)
        self.set_status(
            tid,
            True,
            "trial",
            "trial",
            expires_at=None,
            role=role_val,
            trial_expires_at=trial_expires,
        )
        return self.check(tid)

    def end_trial(self, tenant_id: str, reason: str = "trial_expired") -> SubscriptionStatus:
        tid = (tenant_id or "").strip().lower()
        existing = self._tenants.get(tid)
        plan = existing.plan if existing else "trial"
        trial_exp = existing.trial_expires_at if existing else None
        self.set_status(tid, False, plan, reason, expires_at=None, trial_expires_at=trial_exp)
        return self.check(tid)

    def set_free_tier(self, tenant_id: str, seats: int = 1) -> SubscriptionStatus:
        """Optional free-for-few: 1–3 seats with limited triage (read + capped triage)."""
        tid = (tenant_id or "").strip().lower()
        if not tid:
            raise ValueError("INVALID_TENANT")
        seats = max(1, min(FREE_MAX_SEATS, int(seats or 1)))
        existing = self._tenants.get(tid)
        role_val = normalize_role(existing.role if existing else DEFAULT_ROLE)
        self.set_status(tid, True, "free", "free_tier", expires_at=None, role=role_val, seats=seats, trial_expires_at=None)
        return self.check(tid)

    def check(self, tenant_id: str) -> SubscriptionStatus:
        tid = (tenant_id or "").strip().lower()
        status = self._tenants.get(tid) or self._tenants.get(tenant_id)
        if not status:
            # Read-through: never trust the cache alone (another writer / restart).
            row = self._row(tid)
            if row:
                status = self._cache_from_row(row)
                self._tenants[tid] = status
        if not status:
            return SubscriptionStatus(tenant_id, False, "none", "subscription_not_found")
        now = time.time()
        if status.active and status.expires_at and status.expires_at < now:
            status = SubscriptionStatus(
                status.tenant_id, False, status.plan, "expired", status.created_at, status.expires_at,
                status.role, status.trial_expires_at, status.seats, status.flags,
                status.sso_required, status.two_factor_required,
            )
            self.set_status(status.tenant_id, False, status.plan, "expired", status.expires_at, trial_expires_at=status.trial_expires_at)
            return status
        # Trial clock: Pro preview ends at trial_expires_at, then gate to Stripe.
        if status.active and status.plan == "trial" and status.trial_expires_at and status.trial_expires_at < now:
            self.set_status(
                status.tenant_id, False, status.plan, "trial_expired", status.expires_at,
                trial_expires_at=status.trial_expires_at,
            )
            status = SubscriptionStatus(
                status.tenant_id, False, status.plan, "trial_expired", status.created_at, status.expires_at,
                status.role, status.trial_expires_at, status.seats, status.flags,
                status.sso_required, status.two_factor_required,
            )
        return status

    def assert_active(self, tenant_id: str) -> None:
        status = self.check(tenant_id)
        if not status.active:
            raise PermissionError(f"KILL_SWITCH_ACTIVE: Tenant '{tenant_id}' blocked ({status.reason}).")

    def is_free(self, tenant_id: str) -> bool:
        st = self.check(tenant_id)
        return bool(st.active and st.plan == "free")

    def requires_upgrade(self, tenant_id: str, action: str = "") -> Optional[str]:
        """Return a reason string when `action` needs Pro (trial not counting), else None.

        Free-for-few allows read + limited triage. Everything else is Pro.
        """
        st = self.check(tenant_id)
        if not st.active:
            return st.reason or "subscription_not_found"
        if st.plan == "free":
            if action in ("read", "triage", "triage_summary", "feedback"):
                return None
            return "free_tier_limited"
        # trial and pro allow everything the plan gate covers
        return None

    def free_triage_budget(self, tenant_id: str) -> Dict[str, int]:
        """Daily limited-triage counter for the free tier."""
        tid = self._ensure_tenant_row(tenant_id)
        row = self._conn.execute(
            "SELECT free_triage_day, free_triage_used FROM tenants WHERE tenant_id = ?", (tid,)
        ).fetchone() if tid else None
        today = time.strftime("%Y-%m-%d", time.gmtime())
        used = 0
        if row:
            if (row[0] or "") != today:
                self._conn.execute(
                    "UPDATE tenants SET free_triage_day = ?, free_triage_used = 0 WHERE tenant_id = ?",
                    (today, tid),
                )
                self._conn.commit()
            else:
                used = int(row[1] or 0)
        return {
            "limit": FREE_TRIAGE_DAILY_LIMIT,
            "used": used,
            "remaining": max(0, FREE_TRIAGE_DAILY_LIMIT - used),
            "day": today,
        }

    def consume_free_triage(self, tenant_id: str) -> bool:
        """Spend one free-tier triage run. False when the daily cap is exhausted."""
        tid = self._ensure_tenant_row(tenant_id)
        if not tid:
            return False
        budget = self.free_triage_budget(tid)
        if budget["remaining"] <= 0:
            return False
        self._conn.execute(
            "UPDATE tenants SET free_triage_used = ? WHERE tenant_id = ?",
            (budget["used"] + 1, tid),
        )
        self._conn.commit()
        return True

    def delete_tenant(self, tenant_id: str) -> bool:
        tid = (tenant_id or "").strip().lower()
        if not tid:
            return False
        existed = tid in self._tenants or self._conn.execute(
            "SELECT 1 FROM tenants WHERE tenant_id = ?", (tid,)
        ).fetchone()
        self._tenants.pop(tid, None)
        self._conn.execute("DELETE FROM tenants WHERE tenant_id = ?", (tid,))
        self._conn.commit()
        return bool(existed)

    # ---- hashed API / site tokens (raw shown once at creation) ----

    @staticmethod
    def _hash_token(token: str) -> str:
        import hashlib
        return hashlib.sha256((token or "").encode("utf-8")).hexdigest()

    @staticmethod
    def _token_fp(token_or_hash: str) -> str:
        """Stable 4-char fingerprint for masked display (never the raw secret)."""
        return (token_or_hash or "")[:4]

    def _ensure_api_key_table(self) -> None:
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS tenant_api_keys (tenant_id TEXT PRIMARY KEY, api_key TEXT)"
        )

    def _migrate_token_column(self, table: str, column: str, raw_prefix: str) -> int:
        """Hash any legacy plaintext tokens still stored in `table`.`column`."""
        migrated = 0
        rows = self._conn.execute(f"SELECT tenant_id, {column} FROM {table}").fetchall()
        for tid, stored in rows:
            if not stored:
                continue
            already_hash = (not stored.startswith(raw_prefix)) and len(stored) == 64 and all(
                c in "0123456789abcdef" for c in stored
            )
            if already_hash:
                continue
            # Legacy raw token (prefix or otherwise) -> store only its hash.
            self._conn.execute(
                f"UPDATE {table} SET {column} = ? WHERE tenant_id = ?",
                (self._hash_token(stored), tid),
            )
            migrated += 1
        if migrated:
            self._conn.commit()
        return migrated

    def migrate_token_tables(self) -> int:
        """Hash legacy plaintext API/site tokens on boot. Returns count migrated."""
        try:
            self._ensure_api_key_table()
            self._ensure_site_token_table()
            n = self._migrate_token_column("tenant_api_keys", "api_key", "handl_pub_")
            n += self._migrate_token_column("tenant_site_tokens", "site_token", "handl_site_")
            return n
        except Exception:
            return 0

    def issue_api_key(self, tenant_id: str) -> str:
        """Create the tenant public API key if missing.

        Returns the raw token ONLY on first creation (shown once). When a key
        already exists (hash at rest) the raw is not recoverable — rotate instead.
        """
        tid = (tenant_id or "").strip().lower()
        if not tid:
            return ""
        self._ensure_api_key_table()
        self._migrate_token_column("tenant_api_keys", "api_key", "handl_pub_")
        row = self._conn.execute("SELECT api_key FROM tenant_api_keys WHERE tenant_id = ?", (tid,)).fetchone()
        if row and row[0]:
            return ""
        import secrets
        key = "handl_pub_" + secrets.token_urlsafe(24)
        self._conn.execute(
            "INSERT OR REPLACE INTO tenant_api_keys (tenant_id, api_key) VALUES (?, ?)",
            (tid, self._hash_token(key)),
        )
        self._conn.commit()
        return key

    def rotate_api_key(self, tenant_id: str) -> str:
        tid = (tenant_id or "").strip().lower()
        if not tid:
            return ""
        self._ensure_api_key_table()
        self._migrate_token_column("tenant_api_keys", "api_key", "handl_pub_")
        import secrets
        key = "handl_pub_" + secrets.token_urlsafe(24)
        self._conn.execute(
            "INSERT OR REPLACE INTO tenant_api_keys (tenant_id, api_key) VALUES (?, ?)",
            (tid, self._hash_token(key)),
        )
        self._conn.commit()
        return key

    def has_api_key(self, tenant_id: str) -> bool:
        tid = (tenant_id or "").strip().lower()
        if not tid:
            return False
        self._ensure_api_key_table()
        row = self._conn.execute("SELECT api_key FROM tenant_api_keys WHERE tenant_id = ?", (tid,)).fetchone()
        return bool(row and row[0])

    def api_key_masked(self, tenant_id: str) -> str:
        tid = (tenant_id or "").strip().lower()
        if not tid:
            return ""
        self._ensure_api_key_table()
        row = self._conn.execute("SELECT api_key FROM tenant_api_keys WHERE tenant_id = ?", (tid,)).fetchone()
        if not row or not row[0]:
            return ""
        return "handl_pub_\u2022\u2022\u2022\u2022" + self._token_fp(row[0])

    def tenant_for_api_key(self, api_key: str) -> str:
        if not api_key:
            return ""
        self._ensure_api_key_table()
        self._migrate_token_column("tenant_api_keys", "api_key", "handl_pub_")
        want = self._hash_token(api_key)
        rows = self._conn.execute("SELECT tenant_id, api_key FROM tenant_api_keys").fetchall()
        for tid, stored in rows:
            if stored and hmac.compare_digest(stored, want):
                return tid
        return ""

    def _ensure_site_token_table(self) -> None:
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS tenant_site_tokens (tenant_id TEXT PRIMARY KEY, site_token TEXT)"
        )

    def issue_site_token(self, tenant_id: str) -> str:
        """Issue the tenant intake/site token if missing (raw shown once).

        Non-Bearer credential scoped to create-lead/intake only. Not accepted
        on data-plane routes and never sent as a query parameter.
        """
        tid = (tenant_id or "").strip().lower()
        if not tid:
            return ""
        self._ensure_site_token_table()
        self._migrate_token_column("tenant_site_tokens", "site_token", "handl_site_")
        row = self._conn.execute(
            "SELECT site_token FROM tenant_site_tokens WHERE tenant_id = ?", (tid,)
        ).fetchone()
        if row and row[0]:
            return ""
        import secrets
        token = "handl_site_" + secrets.token_urlsafe(24)
        self._conn.execute(
            "INSERT OR REPLACE INTO tenant_site_tokens (tenant_id, site_token) VALUES (?, ?)",
            (tid, self._hash_token(token)),
        )
        self._conn.commit()
        return token

    def rotate_site_token(self, tenant_id: str) -> str:
        """Replace the tenant's site token; the previous value stops working."""
        tid = (tenant_id or "").strip().lower()
        if not tid:
            return ""
        self._ensure_site_token_table()
        self._migrate_token_column("tenant_site_tokens", "site_token", "handl_site_")
        import secrets
        token = "handl_site_" + secrets.token_urlsafe(24)
        self._conn.execute(
            "INSERT OR REPLACE INTO tenant_site_tokens (tenant_id, site_token) VALUES (?, ?)",
            (tid, self._hash_token(token)),
        )
        self._conn.commit()
        return token

    def has_site_token(self, tenant_id: str) -> bool:
        tid = (tenant_id or "").strip().lower()
        if not tid:
            return False
        self._ensure_site_token_table()
        row = self._conn.execute(
            "SELECT site_token FROM tenant_site_tokens WHERE tenant_id = ?", (tid,)
        ).fetchone()
        return bool(row and row[0])

    def site_token_masked(self, tenant_id: str) -> str:
        tid = (tenant_id or "").strip().lower()
        if not tid:
            return ""
        self._ensure_site_token_table()
        row = self._conn.execute(
            "SELECT site_token FROM tenant_site_tokens WHERE tenant_id = ?", (tid,)
        ).fetchone()
        if not row or not row[0]:
            return ""
        return "handl_site_\u2022\u2022\u2022\u2022" + self._token_fp(row[0])

    def tenant_for_site_token(self, site_token: str) -> str:
        if not site_token:
            return ""
        self._ensure_site_token_table()
        self._migrate_token_column("tenant_site_tokens", "site_token", "handl_site_")
        want = self._hash_token(site_token)
        rows = self._conn.execute("SELECT tenant_id, site_token FROM tenant_site_tokens").fetchall()
        for tid, stored in rows:
            if stored and hmac.compare_digest(stored, want):
                return tid
        return ""

    def list_all(self) -> list:
        now = time.time()
        out = []
        for tid in list(self._tenants.keys()):
            s = self.check(tid)
            days = int((now - s.created_at) // 86400) if s.created_at else 0
            out.append({
                "tenant_id": s.tenant_id,
                "active": s.active,
                "plan": s.plan,
                "reason": s.reason,
                "member_days": days,
                "created_at": s.created_at,
                "expires_at": s.expires_at,
                "role": s.effective_role,
                "sandbox": self.is_sandbox(s.tenant_id),
                "trial_expires_at": s.trial_expires_at,
                "trial_days_left": s.trial_days_left(now),
                "seats": s.seats,
                "flags": parse_flags(s.flags),
                "plan_tier": s.plan_tier(),
                "setup_score": self.load_setup_state(s.tenant_id).get("setup_score", 0),
            })
        out.sort(key=lambda r: r.get("member_days", 0), reverse=True)
        return out

    def _ensure_tenant_row(self, tenant_id: str) -> str:
        tid = (tenant_id or "").strip().lower()
        if not tid:
            return ""
        if not self._conn.execute("SELECT 1 FROM tenants WHERE tenant_id = ?", (tid,)).fetchone():
            self._conn.execute(
                "INSERT OR IGNORE INTO tenants (tenant_id, active, plan, reason, created_at, expires_at, role, agent_scope, ai_credits_total, ai_credits_used) VALUES (?, 0, 'none', 'subscription_not_found', ?, NULL, ?, ?, ?, 0)",
                (tid, time.time(), DEFAULT_ROLE, DEFAULT_AGENT_SCOPE, DEFAULT_AI_CREDITS),
            )
            self._conn.commit()
        if tid not in self._tenants:
            row = self._row(tid)
            if row:
                self._tenants[tid] = self._cache_from_row(row)
        return tid

    def get_agent_scope(self, tenant_id: str) -> str:
        tid = (tenant_id or "").strip().lower()
        if not tid:
            return DEFAULT_AGENT_SCOPE
        row = self._conn.execute("SELECT agent_scope FROM tenants WHERE tenant_id = ?", (tid,)).fetchone()
        scope = (row[0] if row and row[0] else DEFAULT_AGENT_SCOPE) or DEFAULT_AGENT_SCOPE
        return scope if scope in VALID_AGENT_SCOPES else DEFAULT_AGENT_SCOPE

    def set_agent_scope(self, tenant_id: str, scope: str) -> str:
        if scope not in VALID_AGENT_SCOPES:
            raise ValueError(f"INVALID_SCOPE: expected one of {', '.join(VALID_AGENT_SCOPES)}")
        tid = self._ensure_tenant_row(tenant_id)
        if not tid:
            raise ValueError("INVALID_TENANT")
        self._conn.execute("UPDATE tenants SET agent_scope = ? WHERE tenant_id = ?", (scope, tid))
        self._conn.commit()
        return scope

    def is_sandbox(self, tenant_id: str) -> bool:
        """True when this tenant's writes are isolated to sandbox (shadow) storage."""
        tid = (tenant_id or "").strip().lower()
        if not tid:
            return False
        row = self._conn.execute("SELECT sandbox FROM tenants WHERE tenant_id = ?", (tid,)).fetchone()
        return bool(row[0]) if row else False

    def set_sandbox(self, tenant_id: str, enabled: bool) -> bool:
        """Admin toggle: isolate this tenant's writes from live pipeline/mail/billing."""
        tid = self._ensure_tenant_row(tenant_id)
        if not tid:
            raise ValueError("INVALID_TENANT")
        self._conn.execute(
            "UPDATE tenants SET sandbox = ? WHERE tenant_id = ?",
            (1 if enabled else 0, tid),
        )
        if enabled:
            self._conn.execute("UPDATE tenants SET sandbox_used = 1 WHERE tenant_id = ?", (tid,))
        self._conn.commit()
        return bool(enabled)

    def sandbox_used(self, tenant_id: str) -> bool:
        tid = (tenant_id or "").strip().lower()
        if not tid:
            return False
        row = self._conn.execute("SELECT sandbox_used FROM tenants WHERE tenant_id = ?", (tid,)).fetchone()
        return bool(row[0]) if row else False

    def credit_summary(self, tenant_id: str) -> dict:
        tid = self._ensure_tenant_row(tenant_id)
        row = self._conn.execute(
            "SELECT ai_credits_total, ai_credits_used, plan FROM tenants WHERE tenant_id = ?", (tid,)
        ).fetchone() if tid else None
        total = int(row[0]) if row and row[0] is not None else DEFAULT_AI_CREDITS
        used = int(row[1]) if row and row[1] is not None else 0
        plan = row[2] if row else "none"
        enforced = platform_ai_enabled()
        return {
            "total": total,
            "used": used,
            "remaining": max(0, total - used),
            "plan": plan,
            "stub": False,
            "enforced": enforced,
            "mode": "enforced" if enforced else "byok",
        }

    def consume_credits(self, tenant_id: str, amount: int = 1) -> dict:
        """Decrement the visible AI credit pool (capped at total, never negative)."""
        tid = self._ensure_tenant_row(tenant_id)
        amount = max(0, int(amount or 0))
        if not tid:
            return self.credit_summary("")
        summary = self.credit_summary(tid)
        used = min(summary["total"], summary["used"] + amount)
        self._conn.execute("UPDATE tenants SET ai_credits_used = ? WHERE tenant_id = ?", (used, tid))
        self._conn.commit()
        return self.credit_summary(tid)

    def try_spend_ai_credit(self, tenant_id: str, amount: int = 1) -> dict:
        """Charge one platform-key LLM call. Blocks at zero when enforcement is on.

        BYO mode (no HANDL_PLATFORM_OPENAI_KEY): the user's own key pays the
        provider directly, so nothing is drawn from the visible pool.
        """
        if not platform_ai_enabled():
            summary = self.credit_summary(tenant_id)
            summary["charged"] = False
            return summary
        tid = self._ensure_tenant_row(tenant_id)
        summary = self.credit_summary(tid)
        want = max(1, int(amount or 1))
        if summary["remaining"] < want:
            raise CreditExhaustedError(
                "AI credits exhausted. Add credits or bring your own AI key."
            )
        self.consume_credits(tid, want)
        out = self.credit_summary(tid)
        out["charged"] = True
        return out

    # ---- roles ----

    def get_role(self, tenant_id: str) -> str:
        tid = (tenant_id or "").strip().lower()
        if not tid:
            return DEFAULT_ROLE
        row = self._conn.execute("SELECT role FROM tenants WHERE tenant_id = ?", (tid,)).fetchone()
        return normalize_role(row[0] if row else DEFAULT_ROLE)

    def set_role(self, tenant_id: str, role: str) -> str:
        normalized = normalize_role(role)
        tid = self._ensure_tenant_row(tenant_id)
        if not tid:
            raise ValueError("INVALID_TENANT")
        self._conn.execute("UPDATE tenants SET role = ? WHERE tenant_id = ?", (normalized, tid))
        if tid in self._tenants:
            self._tenants[tid].role = normalized
        self._conn.commit()
        return normalized

    def require_role(self, tenant_id: str, *allowed: str) -> str:
        """Raise PermissionError when the tenant role is not in `allowed` (or at least min)."""
        role = self.get_role(tenant_id)
        if allowed and role not in {normalize_role(a) for a in allowed}:
            # also accept any role at or above the highest allowed rank
            min_rank = max(ROLE_RANK.get(normalize_role(a), 99) for a in allowed)
            if ROLE_RANK.get(role, 0) < min_rank:
                raise PermissionError(f"ROLE_DENIED: '{role}' cannot perform this action (needs {', '.join(allowed)}).")
        return role

    # ---- feature flags ----

    def global_flags(self) -> List[str]:
        return parse_flags(os.environ.get("HANDL_FLAGS", ""))

    def tenant_flags(self, tenant_id: str) -> List[str]:
        tid = (tenant_id or "").strip().lower()
        if not tid:
            return []
        row = self._conn.execute("SELECT flags FROM tenants WHERE tenant_id = ?", (tid,)).fetchone()
        return parse_flags(row[0] if row else "")

    def enabled_flags(self, tenant_id: str = "") -> List[str]:
        merged = set(self.global_flags())
        if tenant_id:
            merged.update(self.tenant_flags(tenant_id))
        return sorted(merged)

    def feature_enabled(self, tenant_id: str, flag: str) -> bool:
        return (flag or "").strip().lower() in self.enabled_flags(tenant_id)

    # ---- per-tenant blocked domains (denylist; merged with HANDL_BLOCKED_DOMAINS) ----

    def tenant_blocked_domains(self, tenant_id: str) -> List[str]:
        tid = (tenant_id or "").strip().lower()
        if not tid:
            return []
        row = self._conn.execute(
            "SELECT blocked_domains FROM tenants WHERE tenant_id = ?", (tid,)
        ).fetchone()
        raw = (row[0] if row else "") or ""
        return [p.strip().lower() for p in raw.split(",") if p.strip()]

    def set_blocked_domains(self, tenant_id: str, domains) -> List[str]:
        tid = self._ensure_tenant_row(tenant_id)
        if not tid:
            raise ValueError("INVALID_TENANT")
        if isinstance(domains, str):
            parsed = [p.strip().lower() for p in domains.split(",") if p.strip()]
        else:
            parsed = []
            for d in domains or []:
                p = (d or "").strip().lower()
                if p and p not in parsed:
                    parsed.append(p)
        self._conn.execute(
            "UPDATE tenants SET blocked_domains = ? WHERE tenant_id = ?",
            (",".join(parsed), tid),
        )
        self._conn.commit()
        return self.tenant_blocked_domains(tid)

    def set_flags(self, tenant_id: str, flags) -> List[str]:
        tid = self._ensure_tenant_row(tenant_id)
        if not tid:
            raise ValueError("INVALID_TENANT")
        if isinstance(flags, str):
            parsed = parse_flags(flags)
        else:
            parsed = parse_flags(format_flags(list(flags or [])))
        self._conn.execute("UPDATE tenants SET flags = ? WHERE tenant_id = ?", (format_flags(parsed), tid))
        if tid in self._tenants:
            self._tenants[tid].flags = format_flags(parsed)
        self._conn.commit()
        return self.tenant_flags(tid)

    # ---- security posture flags (SSO / 2FA) ----

    def set_security_flags(self, tenant_id: str, sso_required: Optional[bool] = None, two_factor_required: Optional[bool] = None) -> Dict[str, bool]:
        tid = self._ensure_tenant_row(tenant_id)
        if not tid:
            raise ValueError("INVALID_TENANT")
        row = self._conn.execute(
            "SELECT sso_required, two_factor_required FROM tenants WHERE tenant_id = ?", (tid,)
        ).fetchone()
        sso = bool(row[0]) if row else False
        tfa = bool(row[1]) if row else False
        if sso_required is not None:
            sso = bool(sso_required)
        if two_factor_required is not None:
            tfa = bool(two_factor_required)
        self._conn.execute(
            "UPDATE tenants SET sso_required = ?, two_factor_required = ? WHERE tenant_id = ?",
            (int(sso), int(tfa), tid),
        )
        if tid in self._tenants:
            self._tenants[tid].sso_required = sso
            self._tenants[tid].two_factor_required = tfa
        self._conn.commit()
        return {"sso_required": sso, "two_factor_required": tfa}

    def security_flags(self, tenant_id: str) -> Dict[str, Any]:
        tid = (tenant_id or "").strip().lower()
        row = self._conn.execute(
            "SELECT sso_required, two_factor_required FROM tenants WHERE tenant_id = ?", (tid,)
        ).fetchone() if tid else None
        return {
            "sso_required": bool(row[0]) if row else False,
            "two_factor_required": bool(row[1]) if row else False,
            "sso": {
                "status": "integration_point",
                "enabled": False,
                "protocol": None,
                "note": (
                    "SAML/OIDC SSO is not implemented in this zero-dependency backend. "
                    "The sso_required flag is a rollout gate: set it to refuse non-SSO production access "
                    "and wire your IdP before go-live. Handl never pretends to be an IdP."
                ),
            },
            "two_factor": {
                "status": "not_implemented",
                "enabled": False,
                "note": (
                    "TOTP/second factor is not implemented here (no authenticator dependency). "
                    "Session controls and failed-login lockout are real; a second factor is a documented "
                    "integration point, not a stub that pretends to verify codes."
                ),
            },
        }

    # ---- adoption coach persistence ----

    def save_setup_state(self, tenant_id: str, done: Dict[str, bool], score: int) -> Dict[str, Any]:
        tid = self._ensure_tenant_row(tenant_id)
        if not tid:
            return {"setup_score": int(score or 0), "setup_updated_at": time.time(), "done": dict(done or {})}
        now = time.time()
        payload = json.dumps({k: bool(v) for k, v in (done or {}).items()})
        self._conn.execute(
            "UPDATE tenants SET setup_score = ?, setup_state = ?, setup_updated_at = ? WHERE tenant_id = ?",
            (int(score or 0), payload, now, tid),
        )
        self._conn.commit()
        return {"setup_score": int(score or 0), "setup_updated_at": now, "done": dict(done or {})}

    def load_setup_state(self, tenant_id: str) -> Dict[str, Any]:
        tid = (tenant_id or "").strip().lower()
        if not tid:
            return {"setup_score": 0, "setup_updated_at": 0, "done": {}}
        row = self._conn.execute(
            "SELECT setup_score, setup_state, setup_updated_at FROM tenants WHERE tenant_id = ?", (tid,)
        ).fetchone()
        if not row:
            return {"setup_score": 0, "setup_updated_at": 0, "done": {}}
        try:
            done = json.loads(row[1] or "{}")
            if not isinstance(done, dict):
                done = {}
        except ValueError:
            done = {}
        return {
            "setup_score": int(row[0] or 0),
            "setup_updated_at": float(row[2] or 0),
            "done": {k: bool(v) for k, v in done.items()},
        }

    def billing_snapshot(self, tenant_id: str) -> Dict[str, Any]:
        """Everything Account/Mission needs to label plan, trial clock, free tier, and flags."""
        st = self.check(tenant_id)
        now = time.time()
        tier = st.plan_tier()
        snap = {
            "tenant_id": st.tenant_id,
            "active": st.active,
            "plan": st.plan,
            "plan_tier": tier,
            "reason": st.reason,
            "role": st.effective_role,
            "expires_at": st.expires_at,
            "trial_expires_at": st.trial_expires_at,
            "trial_days_left": st.trial_days_left(now),
            "trial_active": bool(tier == "trial" and st.active),
            "seats": st.seats,
            "free_tier": tier == "free",
            "free_seat_cap": FREE_MAX_SEATS,
            "flags": self.enabled_flags(tenant_id),
            "known_flags": list(KNOWN_FLAGS),
        }
        if tier == "free":
            snap["free_triage"] = self.free_triage_budget(tenant_id)
        snap.update(self.security_flags(tenant_id))
        return snap
