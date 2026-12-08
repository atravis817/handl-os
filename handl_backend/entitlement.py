"""Subscription entitlement and backend kill switch for Handl."""

from dataclasses import dataclass
from typing import Dict


@dataclass
class SubscriptionStatus:
    tenant_id: str
    active: bool
    plan: str
    reason: str = "active"


class EntitlementKillSwitch:
    """Centralized gate that suspends autonomous execution when unpaid."""

    def __init__(self) -> None:
        self._tenants: Dict[str, SubscriptionStatus] = {
            "demo-active": SubscriptionStatus("demo-active", True, "pro"),
        }

    def set_status(self, tenant_id: str, active: bool, plan: str = "pro", reason: str = "active") -> None:
        self._tenants[tenant_id] = SubscriptionStatus(tenant_id, active, plan, reason)

    def check(self, tenant_id: str) -> SubscriptionStatus:
        status = self._tenants.get(tenant_id)
        if not status:
            return SubscriptionStatus(tenant_id, False, "none", "subscription_not_found")
        return status

    def assert_active(self, tenant_id: str) -> None:
        status = self.check(tenant_id)
        if not status.active:
            raise PermissionError(f"KILL_SWITCH_ACTIVE: Tenant '{tenant_id}' blocked ({status.reason}).")

    def list_all(self) -> list:
        return [
            {"tenant_id": s.tenant_id, "active": s.active, "plan": s.plan, "reason": s.reason}
            for s in self._tenants.values()
        ]
