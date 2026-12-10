"""Subscription entitlement and backend kill switch with SQLite persistence."""

import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Optional

from auth_store import data_dir


@dataclass
class SubscriptionStatus:
    tenant_id: str
    active: bool
    plan: str
    reason: str = "active"
    created_at: float = 0.0
    expires_at: Optional[float] = None
    role: str = "member"


class EntitlementKillSwitch:
    """Centralized gate that suspends autonomous execution when unpaid."""

    def __init__(self, db_path: str = "") -> None:
        self.db_path = Path(db_path) if db_path else data_dir() / "handl.db"
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS tenants (tenant_id TEXT PRIMARY KEY, active INTEGER, plan TEXT, reason TEXT, created_at REAL DEFAULT 0, expires_at REAL, role TEXT DEFAULT 'member')"
        )
        self._ensure_cols()
        self._conn.commit()
        self._tenants: Dict[str, SubscriptionStatus] = {}
        for row in self._conn.execute("SELECT tenant_id, active, plan, reason, created_at, expires_at, role FROM tenants"):
            self._tenants[row[0]] = SubscriptionStatus(row[0], bool(row[1]), row[2], row[3], row[4] or 0.0, row[5], row[6] or "member")

    def _ensure_cols(self) -> None:
        cols = {r[1] for r in self._conn.execute("PRAGMA table_info(tenants)")}
        if "created_at" not in cols:
            self._conn.execute("ALTER TABLE tenants ADD COLUMN created_at REAL DEFAULT 0")
        if "expires_at" not in cols:
            self._conn.execute("ALTER TABLE tenants ADD COLUMN expires_at REAL")
        if "role" not in cols:
            self._conn.execute("ALTER TABLE tenants ADD COLUMN role TEXT DEFAULT 'member'")

    def set_status(
        self,
        tenant_id: str,
        active: bool,
        plan: str = "pro",
        reason: str = "active",
        expires_at: Optional[float] = None,
        role: Optional[str] = None,
    ) -> None:
        tid = tenant_id.strip().lower()
        if not tid:
            return
        existing = self._tenants.get(tid)
        created_at = existing.created_at if existing and existing.created_at else time.time()
        role_val = role or (existing.role if existing else "member") or "member"
        self._tenants[tid] = SubscriptionStatus(tid, active, plan, reason, created_at, expires_at, role_val)
        self._conn.execute(
            "INSERT OR REPLACE INTO tenants (tenant_id, active, plan, reason, created_at, expires_at, role) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (tid, int(active), plan, reason, created_at, expires_at, role_val),
        )
        self._conn.commit()

    def check(self, tenant_id: str) -> SubscriptionStatus:
        tid = (tenant_id or "").strip().lower()
        status = self._tenants.get(tid) or self._tenants.get(tenant_id)
        if not status:
            return SubscriptionStatus(tenant_id, False, "none", "subscription_not_found")
        if status.active and status.expires_at and status.expires_at < time.time():
            status = SubscriptionStatus(status.tenant_id, False, status.plan, "expired", status.created_at, status.expires_at)
            self.set_status(status.tenant_id, False, status.plan, "expired", status.expires_at)
        return status

    def assert_active(self, tenant_id: str) -> None:
        status = self.check(tenant_id)
        if not status.active:
            raise PermissionError(f"KILL_SWITCH_ACTIVE: Tenant '{tenant_id}' blocked ({status.reason}).")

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

    def issue_api_key(self, tenant_id: str) -> str:
        tid = (tenant_id or "").strip().lower()
        if not tid:
            return ""
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS tenant_api_keys (tenant_id TEXT PRIMARY KEY, api_key TEXT)"
        )
        row = self._conn.execute("SELECT api_key FROM tenant_api_keys WHERE tenant_id = ?", (tid,)).fetchone()
        if row and row[0]:
            return row[0]
        import secrets
        key = "handl_pub_" + secrets.token_urlsafe(24)
        self._conn.execute(
            "INSERT OR REPLACE INTO tenant_api_keys (tenant_id, api_key) VALUES (?, ?)",
            (tid, key),
        )
        self._conn.commit()
        return key

    def rotate_api_key(self, tenant_id: str) -> str:
        tid = (tenant_id or "").strip().lower()
        if not tid:
            return ""
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS tenant_api_keys (tenant_id TEXT PRIMARY KEY, api_key TEXT)"
        )
        import secrets
        key = "handl_pub_" + secrets.token_urlsafe(24)
        self._conn.execute(
            "INSERT OR REPLACE INTO tenant_api_keys (tenant_id, api_key) VALUES (?, ?)",
            (tid, key),
        )
        self._conn.commit()
        return key

    def tenant_for_api_key(self, api_key: str) -> str:
        if not api_key:
            return ""
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS tenant_api_keys (tenant_id TEXT PRIMARY KEY, api_key TEXT)"
        )
        row = self._conn.execute("SELECT tenant_id FROM tenant_api_keys WHERE api_key = ?", (api_key,)).fetchone()
        return row[0] if row else ""

    def list_all(self) -> list:
        now = time.time()
        out = []
        for s in self._tenants.values():
            days = int((now - s.created_at) // 86400) if s.created_at else 0
            out.append({
                "tenant_id": s.tenant_id,
                "active": s.active,
                "plan": s.plan,
                "reason": s.reason,
                "member_days": days,
                "created_at": s.created_at,
                "expires_at": s.expires_at,
                "role": getattr(s, "role", "member") or "member",
            })
        out.sort(key=lambda r: r.get("member_days", 0), reverse=True)
        return out
