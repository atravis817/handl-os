"""Subscription entitlement and backend kill switch with SQLite persistence."""

import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Dict

from auth_store import data_dir


@dataclass
class SubscriptionStatus:
    tenant_id: str
    active: bool
    plan: str
    reason: str = "active"


class EntitlementKillSwitch:
    """Centralized gate that suspends autonomous execution when unpaid."""

    def __init__(self, db_path: str = "") -> None:
        self.db_path = Path(db_path) if db_path else data_dir() / "handl.db"
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS tenants (tenant_id TEXT PRIMARY KEY, active INTEGER, plan TEXT, reason TEXT)"
        )
        self._conn.commit()
        self._tenants: Dict[str, SubscriptionStatus] = {}
        for row in self._conn.execute("SELECT tenant_id, active, plan, reason FROM tenants"):
            self._tenants[row[0]] = SubscriptionStatus(row[0], bool(row[1]), row[2], row[3])

    def set_status(self, tenant_id: str, active: bool, plan: str = "pro", reason: str = "active") -> None:
        tid = tenant_id.strip().lower()
        if not tid:
            return
        self._tenants[tid] = SubscriptionStatus(tid, active, plan, reason)
        self._conn.execute(
            "INSERT OR REPLACE INTO tenants (tenant_id, active, plan, reason) VALUES (?, ?, ?, ?)",
            (tid, int(active), plan, reason),
        )
        self._conn.commit()

    def check(self, tenant_id: str) -> SubscriptionStatus:
        status = self._tenants.get(tenant_id)
        if not status:
            return SubscriptionStatus(tenant_id, False, "none", "subscription_not_found")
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

    def list_all(self) -> list:
        return [
            {"tenant_id": s.tenant_id, "active": s.active, "plan": s.plan, "reason": s.reason}
            for s in self._tenants.values()
        ]
