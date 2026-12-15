"""Plugin registry, login state, and data-retention manager for Handl.

Catalog definitions are shared. Connection state and API keys are per-tenant so
one subscriber cannot read or clobber another's integrations.
"""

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
    owner: str = ""


class IntegrationManager:
    """Persists plugin connection states and retention policies locally.

    Mutable connection state and API keys are namespaced by tenant. The plugin
    catalog (id/name/category) is shared.
    """

    def __init__(self, store_path: str = "") -> None:
        self.store_path = Path(store_path) if store_path else data_dir() / "connections.json"
        self.store_path.parent.mkdir(parents=True, exist_ok=True)
        self.keys_path = self.store_path.parent / "integration_keys.json"
        self._plugins: Dict[str, PluginConnection] = {}
        self._state: Dict[str, Dict[str, Dict]] = {}
        self._keys: Dict[str, Dict[str, str]] = {}
        self._load()
        self._load_keys()

    @staticmethod
    def _norm_tenant(tenant: str) -> str:
        return (tenant or "").strip().lower()

    @staticmethod
    def _seal_key(value: str) -> str:
        from token_seal import seal
        return seal(value or "")

    @staticmethod
    def _unseal_key(stored: str) -> str:
        from token_seal import unseal
        return unseal(stored or "")

    def _load_keys(self) -> None:
        if not self.keys_path.exists():
            return
        try:
            raw = json.loads(self.keys_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            raw = {}
        if not isinstance(raw, dict):
            raw = {}
        # Nested {tenant: {plugin_id: key}} is current. Flat {plugin_id: key} is legacy.
        if raw and all(isinstance(v, str) for v in raw.values()):
            self._keys = {"__legacy__": dict(raw)}
        else:
            nested: Dict[str, Dict[str, str]] = {}
            for tenant, plugins in raw.items():
                if isinstance(plugins, dict):
                    nested[str(tenant)] = {str(k): str(v) for k, v in plugins.items() if isinstance(v, str)}
            self._keys = nested
        if self._migrate_keys_to_sealed():
            self._save_keys()

    def _migrate_keys_to_sealed(self) -> bool:
        """Seal any legacy plaintext values in memory. Returns True when something changed."""
        changed = False
        for tenant, plugins in self._keys.items():
            for pid, val in list(plugins.items()):
                if val and not val.startswith("seal1:"):
                    plugins[pid] = self._seal_key(val)
                    changed = True
        return changed

    def _save_keys(self) -> None:
        # Persist sealed values only (at-rest encryption via token_seal).
        sealed = {
            tenant: {pid: (val if (not val or val.startswith("seal1:")) else self._seal_key(val))
                     for pid, val in plugins.items()}
            for tenant, plugins in self._keys.items()
        }
        tmp = self.keys_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(sealed), encoding="utf-8")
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
                    owner = str(item.get("owner") or "")
                    self._plugins[item["id"]] = PluginConnection(**{**item, "owner": owner})
                except (KeyError, TypeError):
                    continue
            self._load_state()
            if not self._plugins:
                self._seed_defaults()
        else:
            self._seed_defaults()

    def _load_state(self) -> None:
        state_path = self.store_path.parent / "connections_state.json"
        if not state_path.exists():
            return
        try:
            raw = json.loads(state_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return
        if isinstance(raw, dict):
            self._state = {
                str(t): {str(p): dict(st) for p, st in plugins.items() if isinstance(st, dict)}
                for t, plugins in raw.items()
                if isinstance(plugins, dict)
            }

    def _save_state(self) -> None:
        state_path = self.store_path.parent / "connections_state.json"
        tmp = state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._state), encoding="utf-8")
        os.replace(tmp, state_path)
        try:
            os.chmod(state_path, 0o600)
        except OSError:
            pass

    def _seed_defaults(self) -> None:
        now = datetime.now(timezone.utc).isoformat()
        for item in DEFAULT_PLUGINS:
            self._plugins[item["id"]] = PluginConnection(**item, updated_at=now, owner="")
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

    def _visible_plugin_ids(self, tenant: str) -> List[str]:
        t = self._norm_tenant(tenant)
        ids = []
        for pid, p in self._plugins.items():
            if not p.owner or p.owner == t:
                ids.append(pid)
        return ids

    def _merged(self, plugin: PluginConnection, tenant: str) -> Dict:
        t = self._norm_tenant(tenant)
        row = asdict(plugin)
        overlay = self._state.get(t, {}).get(plugin.id) or {}
        for field in ("connected", "needs_reauth", "last_import", "updated_at"):
            if field in overlay:
                row[field] = overlay[field]
        row.pop("owner", None)
        return row

    def _set_overlay(self, plugin_id: str, tenant: str, **fields) -> None:
        t = self._norm_tenant(tenant)
        if not t:
            return
        self._state.setdefault(t, {}).setdefault(plugin_id, {}).update(fields)
        self._save_state()

    def _require_tenant(self, tenant: str) -> str:
        t = self._norm_tenant(tenant)
        if not t:
            raise PermissionError("tenant_required")
        return t

    def list_plugins(self, tenant: str = "") -> List[Dict]:
        self._refresh_health(tenant)
        return [self._merged(self._plugins[pid], tenant) for pid in self._visible_plugin_ids(tenant)]

    def _refresh_health(self, tenant: str = "") -> None:
        """Mark connected portals Needs re-auth when the retained session goes stale."""
        now = datetime.now(timezone.utc)
        t = self._norm_tenant(tenant)
        touched = []
        for pid in self._visible_plugin_ids(t):
            merged = self._merged(self._plugins[pid], t)
            if not merged.get("connected") or merged.get("needs_reauth"):
                continue
            try:
                seen = datetime.fromisoformat(str(merged.get("updated_at", "")).replace("Z", "+00:00")) if merged.get("updated_at") else None
            except ValueError:
                seen = None
            if seen and (now - seen).days >= SESSION_STALE_DAYS:
                self._set_overlay(pid, t, needs_reauth=True)
                touched.append(pid)
        if touched:
            self._save_state()

    def mark_reauth_needed(self, plugin_id: str, tenant: str = "") -> Dict:
        t = self._require_tenant(tenant)
        if plugin_id not in self._plugins or self._plugins[plugin_id].owner not in ("", t):
            raise KeyError(f"Plugin '{plugin_id}' not found.")
        now = datetime.now(timezone.utc).isoformat()
        self._set_overlay(plugin_id, t, needs_reauth=True, updated_at=now)
        return self._merged(self._plugins[plugin_id], t)

    def health_summary(self, tenant: str = "") -> Dict:
        self._refresh_health(tenant)
        connected = []
        reauth = []
        for pid in self._visible_plugin_ids(tenant):
            merged = self._merged(self._plugins[pid], tenant)
            if merged.get("needs_reauth"):
                reauth.append(pid)
            elif merged.get("connected"):
                connected.append(pid)
        return {
            "connected": len(connected),
            "needs_reauth": len(reauth),
            "needs_reauth_ids": reauth,
        }

    def update_plugin(self, plugin_id: str, connected: bool, retention_days: int, tenant: str = "") -> Dict:
        t = self._require_tenant(tenant)
        p = self._plugins.get(plugin_id)
        if not p or p.owner not in ("", t):
            raise KeyError(f"Plugin '{plugin_id}' not found.")
        now = datetime.now(timezone.utc).isoformat()
        self._set_overlay(
            plugin_id,
            t,
            connected=bool(connected),
            needs_reauth=False if connected else self._merged(p, t).get("needs_reauth", False),
            updated_at=now,
        )
        if p.owner == t:
            p.connected = bool(connected)
            p.retention_days = max(0, int(retention_days))
            p.needs_reauth = False if connected else p.needs_reauth
            p.updated_at = now
            self._save()
        return self._merged(p, t)

    def set_api_key(self, plugin_id: str, api_key: str, tenant: str = "") -> Dict:
        t = self._require_tenant(tenant)
        p = self._plugins.get(plugin_id)
        if not p or p.owner not in ("", t):
            raise KeyError(f"Plugin '{plugin_id}' not found.")
        keys = self._keys.setdefault(t, {})
        if api_key:
            keys[plugin_id] = self._seal_key(api_key)
        else:
            keys.pop(plugin_id, None)
        self._save_keys()
        now = datetime.now(timezone.utc).isoformat()
        fields = {"updated_at": now}
        if api_key:
            fields.update({"connected": True, "needs_reauth": False})
        self._set_overlay(plugin_id, t, **fields)
        return self._merged(p, t)

    def has_api_key(self, plugin_id: str, tenant: str = "") -> bool:
        t = self._norm_tenant(tenant)
        return plugin_id in self._keys.get(t, {})

    def get_api_key(self, plugin_id: str, tenant: str = "") -> str:
        t = self._norm_tenant(tenant)
        return self._unseal_key(self._keys.get(t, {}).get(plugin_id, ""))

    def mark_imported(self, plugin_id: str, tenant: str = "") -> Dict:
        t = self._require_tenant(tenant)
        p = self._plugins.get(plugin_id)
        if not p or p.owner not in ("", t):
            raise KeyError(f"Plugin '{plugin_id}' not found.")
        now = datetime.now(timezone.utc).isoformat()
        self._set_overlay(plugin_id, t, connected=True, needs_reauth=False, last_import=now, updated_at=now)
        return self._merged(p, t)

    def register_plugin(
        self,
        plugin_id: str,
        name: str,
        category: str = "Custom",
        auth_mode: str = "No API key · portal + import",
        retention_days: int = 7,
        owner: str = "",
    ) -> Dict:
        t = self._norm_tenant(owner)
        p = PluginConnection(
            id=plugin_id,
            name=name,
            category=category,
            auth_mode=auth_mode,
            retention_days=max(0, int(retention_days)),
            connected=True,
            updated_at=datetime.now(timezone.utc).isoformat(),
            owner=t,
        )
        self._plugins[plugin_id] = p
        self._save()
        return self._merged(p, t)
