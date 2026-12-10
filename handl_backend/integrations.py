"""Plugin registry, login state, and data-retention manager for Handl."""

import json
import os
import tempfile
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List

from auth_store import data_dir


DEFAULT_PLUGINS = [
    {"id": "salesforce", "name": "Salesforce", "category": "CRM", "auth_mode": "No API key · portal + import", "retention_days": 365, "connected": False},
    {"id": "hubspot", "name": "HubSpot", "category": "CRM", "auth_mode": "No API key · portal + import", "retention_days": 365, "connected": False},
    {"id": "servicetitan", "name": "ServiceTitan", "category": "Home Services FSM", "auth_mode": "No API key · portal + import", "retention_days": 365, "connected": False},
    {"id": "jobnimbus", "name": "JobNimbus / AccuLynx", "category": "Roofing CRM", "auth_mode": "No API key · portal + import", "retention_days": 365, "connected": False},
    {"id": "roofr", "name": "Roofr", "category": "Roofing Proposals", "auth_mode": "No API key · portal + import", "retention_days": 365, "connected": False},
    {"id": "aurora_onedraw", "name": "Aurora / OneDRAW", "category": "Design & Proposals", "auth_mode": "No API key · portal + import", "retention_days": 365, "connected": False},
    {"id": "outlook", "name": "Microsoft Outlook / Gmail", "category": "Email", "auth_mode": "No API key · portal + import", "retention_days": 365, "connected": False},
    {"id": "sms_whatsapp", "name": "SMS / iMessage / WhatsApp", "category": "Messaging", "auth_mode": "No API key · device / paste", "retention_days": 365, "connected": False},
    {"id": "finance", "name": "LightReach / GoodLeap / Sunnova", "category": "Financing", "auth_mode": "No API key · portal + import", "retention_days": 365, "connected": False},
    {"id": "utilities", "name": "Utilities & State Incentives", "category": "Utility", "auth_mode": "No API key · portal + import", "retention_days": 365, "connected": True},
    {"id": "agentic_model", "name": "Agentic Model Adapter", "category": "AI Runtime", "auth_mode": "Your model key · optional", "retention_days": 365, "connected": True},
]


SESSION_STALE_DAYS = 14


@dataclass
class PluginConnection:
    id: str
    name: str
    category: str
    auth_mode: str
    retention_days: int
    connected: bool
    updated_at: str = ""
    last_import: str = ""
    needs_reauth: bool = False


class IntegrationManager:
    """Persists plugin connection states and retention policies locally."""

    def __init__(self, store_path: str = "") -> None:
        self.store_path = Path(store_path) if store_path else data_dir() / "connections.json"
        self.store_path.parent.mkdir(parents=True, exist_ok=True)
        self.keys_path = self.store_path.parent / "integration_keys.json"
        self._plugins: Dict[str, PluginConnection] = {}
        self._keys: Dict[str, str] = {}
        self._load()
        self._load_keys()

    def _load_keys(self) -> None:
        if not self.keys_path.exists():
            return
        try:
            self._keys = json.loads(self.keys_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            self._keys = {}

    def _save_keys(self) -> None:
        tmp = self.keys_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._keys), encoding="utf-8")
        os.replace(tmp, self.keys_path)
        try:
            os.chmod(self.keys_path, 0o600)
        except OSError:
            pass

    def _load(self) -> None:
        if self.store_path.exists():
            try:
                raw = json.loads(self.store_path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                raw = []
            for item in raw:
                try:
                    self._plugins[item["id"]] = PluginConnection(**item)
                except (KeyError, TypeError):
                    continue
            if not self._plugins:
                self._seed_defaults()
        else:
            self._seed_defaults()

    def _seed_defaults(self) -> None:
        now = datetime.now(timezone.utc).isoformat()
        for item in DEFAULT_PLUGINS:
            self._plugins[item["id"]] = PluginConnection(**item, updated_at=now)
        self._save()

    def _save(self) -> None:
        data = [asdict(p) for p in self._plugins.values()]
        tmp_fd, tmp_name = tempfile.mkstemp(dir=str(self.store_path.parent), prefix="connections.", suffix=".tmp")
        try:
            with os.fdopen(tmp_fd, "w", encoding="utf-8") as handle:
                json.dump(data, handle, indent=2)
            os.replace(tmp_name, str(self.store_path))
        except OSError:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def list_plugins(self) -> List[Dict]:
        self._refresh_health()
        return [asdict(p) for p in self._plugins.values()]

    def _refresh_health(self) -> None:
        """Mark connected portals Needs re-auth when the retained session goes stale."""
        now = datetime.now(timezone.utc)
        changed = False
        for p in self._plugins.values():
            if not p.connected or p.needs_reauth:
                continue
            try:
                seen = datetime.fromisoformat(p.updated_at.replace("Z", "+00:00")) if p.updated_at else None
            except ValueError:
                seen = None
            if seen and (now - seen).days >= SESSION_STALE_DAYS:
                p.needs_reauth = True
                changed = True
        if changed:
            self._save()

    def mark_reauth_needed(self, plugin_id: str) -> Dict:
        if plugin_id not in self._plugins:
            raise KeyError(f"Plugin '{plugin_id}' not found.")
        p = self._plugins[plugin_id]
        p.needs_reauth = True
        p.updated_at = datetime.now(timezone.utc).isoformat()
        self._save()
        return asdict(p)

    def health_summary(self) -> Dict:
        self._refresh_health()
        connected = [p for p in self._plugins.values() if p.connected and not p.needs_reauth]
        reauth = [p for p in self._plugins.values() if p.needs_reauth]
        return {
            "connected": len(connected),
            "needs_reauth": len(reauth),
            "needs_reauth_ids": [p.id for p in reauth],
        }

    def update_plugin(self, plugin_id: str, connected: bool, retention_days: int) -> Dict:
        if plugin_id not in self._plugins:
            raise KeyError(f"Plugin '{plugin_id}' not found.")
        p = self._plugins[plugin_id]
        p.connected = connected
        p.retention_days = max(0, int(retention_days))
        p.needs_reauth = False if connected else p.needs_reauth
        p.updated_at = datetime.now(timezone.utc).isoformat()
        self._save()
        return asdict(p)

    def set_api_key(self, plugin_id: str, api_key: str) -> Dict:
        if plugin_id not in self._plugins:
            raise KeyError(f"Plugin '{plugin_id}' not found.")
        if api_key:
            self._keys[plugin_id] = api_key
        else:
            self._keys.pop(plugin_id, None)
        self._save_keys()
        p = self._plugins[plugin_id]
        if api_key:
            p.connected = True
            p.needs_reauth = False
        p.updated_at = datetime.now(timezone.utc).isoformat()
        self._save()
        return asdict(p)

    def has_api_key(self, plugin_id: str) -> bool:
        return plugin_id in self._keys

    def get_api_key(self, plugin_id: str) -> str:
        return self._keys.get(plugin_id, "")

    def mark_imported(self, plugin_id: str) -> Dict:
        if plugin_id not in self._plugins:
            raise KeyError(f"Plugin '{plugin_id}' not found.")
        p = self._plugins[plugin_id]
        p.connected = True
        p.last_import = datetime.now(timezone.utc).isoformat()
        p.updated_at = p.last_import
        self._save()
        return asdict(p)

    def register_plugin(self, plugin_id: str, name: str, category: str = "Custom", auth_mode: str = "No API key · portal + import", retention_days: int = 7) -> Dict:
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
