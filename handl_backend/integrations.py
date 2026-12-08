"""Plugin registry, login state, and data-retention manager for Handl."""

import json
import os
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List


DEFAULT_PLUGINS = [
    {"id": "salesforce", "name": "Salesforce (REDACTED_CLIENT Org)", "category": "CRM", "auth_mode": "User SSO (Read-Only)", "retention_days": 7, "connected": False},
    {"id": "outlook", "name": "Microsoft Outlook", "category": "Email", "auth_mode": "OAuth / Draft Handoff", "retention_days": 7, "connected": False},
    {"id": "sms_whatsapp", "name": "SMS / iMessage / WhatsApp", "category": "Messaging", "auth_mode": "Device / Sanctioned Gateway", "retention_days": 30, "connected": False},
    {"id": "onedraw", "name": "OneDRAW & Proposal Gen", "category": "Design", "auth_mode": "Portal Session", "retention_days": 14, "connected": False},
    {"id": "finance", "name": "LightReach / Sunnova / Enfin", "category": "Financing", "auth_mode": "Portal Session", "retention_days": 14, "connected": False},
    {"id": "utilities", "name": "Utilities & NYSERDA / Tesla", "category": "Utility", "auth_mode": "Portal / Public", "retention_days": 30, "connected": True},
    {"id": "agentic_model", "name": "Agentic Model Adapter", "category": "AI Runtime", "auth_mode": "Pluggable (Any Model)", "retention_days": 1, "connected": True},
]


@dataclass
class PluginConnection:
    id: str
    name: str
    category: str
    auth_mode: str
    retention_days: int
    connected: bool
    updated_at: str = ""


class IntegrationManager:
    """Persists plugin connection states and retention policies locally."""

    def __init__(self, store_path: str = "") -> None:
        default_path = Path.home() / ".handl" / "connections.json"
        self.store_path = Path(store_path) if store_path else default_path
        self.store_path.parent.mkdir(parents=True, exist_ok=True)
        self._plugins: Dict[str, PluginConnection] = {}
        self._load()

    def _load(self) -> None:
        if self.store_path.exists():
            raw = json.loads(self.store_path.read_text(encoding="utf-8"))
            for item in raw:
                self._plugins[item["id"]] = PluginConnection(**item)
        else:
            now = datetime.now(timezone.utc).isoformat()
            for item in DEFAULT_PLUGINS:
                self._plugins[item["id"]] = PluginConnection(**item, updated_at=now)
            self._save()

    def _save(self) -> None:
        data = [asdict(p) for p in self._plugins.values()]
        self.store_path.write_text(json.dumps(data, indent=2), encoding="utf-8")

    def list_plugins(self) -> List[Dict]:
        return [asdict(p) for p in self._plugins.values()]

    def update_plugin(self, plugin_id: str, connected: bool, retention_days: int) -> Dict:
        if plugin_id not in self._plugins:
            raise KeyError(f"Plugin '{plugin_id}' not found.")
        p = self._plugins[plugin_id]
        p.connected = connected
        p.retention_days = max(0, int(retention_days))
        p.updated_at = datetime.now(timezone.utc).isoformat()
        self._save()
        return asdict(p)

    def register_plugin(self, plugin_id: str, name: str, category: str = "Custom", auth_mode: str = "API / Webhook", retention_days: int = 7) -> Dict:
        p = PluginConnection(
            id=plugin_id,
            name=name,
            category=category,
            auth_mode=auth_mode,
            retention_days=max(0, int(retention_days)),
            connected=True,
            updated_at=datetime.now(timezone.utc).isoformat(),
        )
        self._plugins[plugin_id] = p
        self._save()
        return asdict(p)
