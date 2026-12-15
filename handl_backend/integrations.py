"""Plugin registry, login state, and data-retention manager for Handl.

Catalog definitions are shared. Connection state and API keys are per-tenant so
one subscriber cannot read or clobber another's integrations.

Persistence is SQLite (integration_plugins / integration_state / integration_keys).
Legacy JSON sidecars (connections.json, connections_state.json, integration_keys.json)
are imported once on first use and left in place.
"""

import json
import os
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import db as dbmod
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
    """Persists plugin connection states and retention policies in SQLite.

    Mutable connection state and API keys are namespaced by tenant. The plugin
    catalog (id/name/category) is shared. Legacy JSON sidecars are imported
    once on first use.
    """

    def __init__(self, db_path: str = "", store_path: str = "") -> None:
        self.db_path = db_path
        self._legacy_dir = Path(store_path).parent if store_path else data_dir()
        self.store_path = Path(store_path) if store_path else data_dir() / "connections.json"
        self.keys_path = self._legacy_dir / "integration_keys.json"
        self._plugins: Dict[str, PluginConnection] = {}
        self._load()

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

    # -- SQLite persistence ------------------------------------------------

    def _load(self) -> None:
        self._ensure_imported()
        self._load_plugins()
        if not self._plugins:
            self._seed_defaults()

    def _ensure_imported(self) -> None:
        """One-time import from legacy JSON sidecars into SQLite."""
        with dbmod.read(self.db_path) as conn:
            row = conn.execute(
                "SELECT 1 FROM integration_plugins LIMIT 1"
            ).fetchone()
            has_rows = row is not None
            marker = conn.execute(
                "SELECT 1 FROM integration_state WHERE tenant_id='__meta__' AND plugin_id='__imported__'"
            ).fetchone()
        if has_rows or marker:
            return
        self._import_legacy_json()
        with dbmod.write(self.db_path) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO integration_state (tenant_id, plugin_id, state_json) VALUES ('__meta__', '__imported__', '{}')"
            )

    def _import_legacy_json(self) -> None:
        """Import connections.json, connections_state.json, integration_keys.json."""
        now = datetime.now(timezone.utc).isoformat()
        plugins_raw: List[Dict] = []
        if self.store_path.exists():
            try:
                raw = json.loads(self.store_path.read_text(encoding="utf-8"))
                if isinstance(raw, list):
                    plugins_raw = [item for item in raw if isinstance(item, dict)]
            except (json.JSONDecodeError, OSError):
                plugins_raw = []
        state_raw: Dict[str, Dict[str, Dict]] = {}
        state_path = self._legacy_dir / "connections_state.json"
        if state_path.exists():
            try:
                raw = json.loads(state_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    state_raw = {
                        str(t): {str(p): dict(st) for p, st in plugins.items() if isinstance(st, dict)}
                        for t, plugins in raw.items()
                        if isinstance(plugins, dict)
                    }
            except (json.JSONDecodeError, OSError):
                state_raw = {}
        keys_raw: Dict[str, Dict[str, str]] = {}
        if self.keys_path.exists():
            try:
                raw = json.loads(self.keys_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    if raw and all(isinstance(v, str) for v in raw.values()):
                        keys_raw = {"__legacy__": dict(raw)}
                    else:
                        keys_raw = {
                            str(t): {str(k): str(v) for k, v in plugins.items() if isinstance(v, str)}
                            for t, plugins in raw.items()
                            if isinstance(plugins, dict)
                        }
            except (json.JSONDecodeError, OSError):
                keys_raw = {}
        with dbmod.write(self.db_path) as conn:
            for item in plugins_raw:
                try:
                    pid = str(item.get("id") or "")
                    if not pid:
                        continue
                    conn.execute(
                        """INSERT OR REPLACE INTO integration_plugins
                           (id, name, category, auth_mode, retention_days, connected, updated_at, last_import, needs_reauth, owner)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (
                            pid,
                            str(item.get("name") or pid),
                            str(item.get("category") or ""),
                            str(item.get("auth_mode") or ""),
                            int(item.get("retention_days") or 365),
                            1 if item.get("connected") else 0,
                            str(item.get("updated_at") or now),
                            str(item.get("last_import") or ""),
                            1 if item.get("needs_reauth") else 0,
                            str(item.get("owner") or ""),
                        ),
                    )
                except (KeyError, TypeError, ValueError):
                    continue
            for tenant, plugins in state_raw.items():
                for pid, st in plugins.items():
                    conn.execute(
                        "INSERT OR REPLACE INTO integration_state (tenant_id, plugin_id, state_json) VALUES (?, ?, ?)",
                        (tenant, pid, json.dumps(st)),
                    )
            for tenant, plugins in keys_raw.items():
                for pid, val in plugins.items():
                    sealed = val if (not val or val.startswith("seal1:")) else self._seal_key(val)
                    conn.execute(
                        "INSERT OR REPLACE INTO integration_keys (tenant_id, plugin_id, key_sealed) VALUES (?, ?, ?)",
                        (tenant, pid, sealed),
                    )
        if self.keys_path.exists():
            try:
                raw = json.loads(self.keys_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    changed = False
                    if raw and all(isinstance(v, str) for v in raw.values()):
                        for k, v in list(raw.items()):
                            if v and not str(v).startswith("seal1:"):
                                raw[k] = self._seal_key(str(v))
                                changed = True
                    else:
                        for t, plugins in raw.items():
                            if isinstance(plugins, dict):
                                for k, v in list(plugins.items()):
                                    if isinstance(v, str) and v and not v.startswith("seal1:"):
                                        plugins[k] = self._seal_key(v)
                                        changed = True
                    if changed:
                        self.keys_path.write_text(json.dumps(raw), encoding="utf-8")
                        try:
                            os.chmod(self.keys_path, 0o600)
                        except OSError:
                            pass
            except (json.JSONDecodeError, OSError):
                pass

    def _load_plugins(self) -> None:
        self._plugins = {}
        with dbmod.read(self.db_path) as conn:
            rows = conn.execute(
                "SELECT id, name, category, auth_mode, retention_days, connected, updated_at, last_import, needs_reauth, owner FROM integration_plugins"
            ).fetchall()
        for r in rows:
            self._plugins[str(r[0])] = PluginConnection(
                id=str(r[0]),
                name=str(r[1] or r[0]),
                category=str(r[2] or ""),
                auth_mode=str(r[3] or ""),
                retention_days=int(r[4] or 365),
                connected=bool(r[5]),
                updated_at=str(r[6] or ""),
                last_import=str(r[7] or ""),
                needs_reauth=bool(r[8]),
                owner=str(r[9] or ""),
            )

    def _save_plugin(self, p: PluginConnection) -> None:
        with dbmod.write(self.db_path) as conn:
            conn.execute(
                """INSERT OR REPLACE INTO integration_plugins
                   (id, name, category, auth_mode, retention_days, connected, updated_at, last_import, needs_reauth, owner)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    p.id, p.name, p.category, p.auth_mode, p.retention_days,
                    1 if p.connected else 0, p.updated_at, p.last_import,
                    1 if p.needs_reauth else 0, p.owner,
                ),
            )

    def _get_overlay(self, tenant: str, plugin_id: str) -> Dict:
        t = self._norm_tenant(tenant)
        with dbmod.read(self.db_path) as conn:
            row = conn.execute(
                "SELECT state_json FROM integration_state WHERE tenant_id=? AND plugin_id=?",
                (t, plugin_id),
            ).fetchone()
        if not row:
            return {}
        try:
            data = json.loads(row[0] or "{}")
        except (ValueError, TypeError):
            return {}
        return data if isinstance(data, dict) else {}

    def _set_overlay(self, plugin_id: str, tenant: str, **fields: Any) -> None:
        t = self._norm_tenant(tenant)
        if not t:
            return
        current = self._get_overlay(t, plugin_id)
        current.update(fields)
        with dbmod.write(self.db_path) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO integration_state (tenant_id, plugin_id, state_json) VALUES (?, ?, ?)",
                (t, plugin_id, json.dumps(current)),
            )

    def _seed_defaults(self) -> None:
        now = datetime.now(timezone.utc).isoformat()
        for item in DEFAULT_PLUGINS:
            p = PluginConnection(**item, updated_at=now, owner="")
            self._plugins[item["id"]] = p
            self._save_plugin(p)

    # -- public API --------------------------------------------------------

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
        overlay = self._get_overlay(t, plugin.id)
        for field in ("connected", "needs_reauth", "last_import", "updated_at"):
            if field in overlay:
                row[field] = overlay[field]
        row.pop("owner", None)
        return row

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
            self._save_plugin(p)
        return self._merged(p, t)

    def set_api_key(self, plugin_id: str, api_key: str, tenant: str = "") -> Dict:
        t = self._require_tenant(tenant)
        p = self._plugins.get(plugin_id)
        if not p or p.owner not in ("", t):
            raise KeyError(f"Plugin '{plugin_id}' not found.")
        sealed = self._seal_key(api_key) if api_key else ""
        with dbmod.write(self.db_path) as conn:
            if api_key:
                conn.execute(
                    "INSERT OR REPLACE INTO integration_keys (tenant_id, plugin_id, key_sealed) VALUES (?, ?, ?)",
                    (t, plugin_id, sealed),
                )
            else:
                conn.execute(
                    "DELETE FROM integration_keys WHERE tenant_id=? AND plugin_id=?",
                    (t, plugin_id),
                )
        now = datetime.now(timezone.utc).isoformat()
        fields: Dict[str, Any] = {"updated_at": now}
        if api_key:
            fields.update({"connected": True, "needs_reauth": False})
        self._set_overlay(plugin_id, t, **fields)
        return self._merged(p, t)

    def has_api_key(self, plugin_id: str, tenant: str = "") -> bool:
        t = self._norm_tenant(tenant)
        with dbmod.read(self.db_path) as conn:
            row = conn.execute(
                "SELECT 1 FROM integration_keys WHERE tenant_id=? AND plugin_id=? AND key_sealed != ''",
                (t, plugin_id),
            ).fetchone()
        return row is not None

    def get_api_key(self, plugin_id: str, tenant: str = "") -> str:
        t = self._norm_tenant(tenant)
        with dbmod.read(self.db_path) as conn:
            row = conn.execute(
                "SELECT key_sealed FROM integration_keys WHERE tenant_id=? AND plugin_id=?",
                (t, plugin_id),
            ).fetchone()
        return self._unseal_key(row[0]) if row else ""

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
        self._save_plugin(p)
        return self._merged(p, t)
