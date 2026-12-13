"""Named agent registry: Miner, Triage, Relay, Closer, Hygiene.

Wraps existing Handl logic behind legible job cards with status, last run,
an append-only action log, and per-tenant pause. Agent writes still go
through ApprovalQueue; this module only records who did what and when.
"""

import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from auth_store import data_dir


DEFAULT_AGENTS = (
    {
        "id": "miner",
        "name": "Miner",
        "description": "Finds dormant and re-engagement opportunities from your pipeline.",
        "job": "Mine dormant leads and prompt outreach",
        "writes_via": "ApprovalQueue",
    },
    {
        "id": "triage",
        "name": "Triage",
        "description": "Scores deals, flags Stage-4 stalls, Track C gaps, and open cases.",
        "job": "Score health and surface do-first work",
        "writes_via": "ApprovalQueue",
    },
    {
        "id": "relay",
        "name": "Relay",
        "description": "Answers pipeline and customer questions grounded in your data.",
        "job": "Answer questions from live pipeline + inbox",
        "writes_via": "read-only",
    },
    {
        "id": "closer",
        "name": "Closer",
        "description": "Drafts follow-ups and recaps that land in the Sign-Off Queue.",
        "job": "Draft follow-ups for human approval",
        "writes_via": "ApprovalQueue",
    },
    {
        "id": "hygiene",
        "name": "Hygiene",
        "description": "Watches for stale records, missing docs, and pipeline rot.",
        "job": "Flag cold deals and missing documents",
        "writes_via": "read-only",
    },
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class AgentRegistry:
    """Per-tenant named-agent state + append-only action log."""

    def __init__(self, db_path: str = "") -> None:
        self.db_path = Path(db_path) if db_path else data_dir() / "handl.db"
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.execute(
            """CREATE TABLE IF NOT EXISTS agent_state (
                tenant_id TEXT, agent_id TEXT, paused INTEGER DEFAULT 0,
                last_run TEXT DEFAULT '', last_status TEXT DEFAULT '', last_summary TEXT DEFAULT '',
                PRIMARY KEY (tenant_id, agent_id)
            )"""
        )
        if not self._has_column("agent_state", "dry_run"):
            self._conn.execute("ALTER TABLE agent_state ADD COLUMN dry_run INTEGER DEFAULT 0")
        self._conn.execute(
            """CREATE TABLE IF NOT EXISTS agent_actions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                tenant_id TEXT NOT NULL,
                agent_id TEXT NOT NULL,
                action TEXT NOT NULL,
                detail TEXT DEFAULT ''
            )"""
        )
        self._conn.commit()

    def _has_column(self, table: str, col: str) -> bool:
        rows = self._conn.execute(f"PRAGMA table_info({table})").fetchall()
        return any(r[1] == col for r in rows)

    def _row(self, tenant_id: str, agent_id: str) -> Dict[str, Any]:
        cols = {r[1] for r in self._conn.execute("PRAGMA table_info(agent_state)")}
        dry_sel = "dry_run" if "dry_run" in cols else "0"
        row = self._conn.execute(
            f"SELECT paused, last_run, last_status, last_summary, {dry_sel} FROM agent_state WHERE tenant_id = ? AND agent_id = ?",
            (tenant_id, agent_id),
        ).fetchone()
        if not row:
            return {"paused": False, "last_run": "", "last_status": "", "last_summary": "", "dry_run": False}
        return {
            "paused": bool(row[0]),
            "last_run": row[1] or "",
            "last_status": row[2] or "",
            "last_summary": row[3] or "",
            "dry_run": bool(row[4]) if row[4] is not None else False,
        }

    def list_agents(self, tenant_id: str) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for base in DEFAULT_AGENTS:
            state = self._row(tenant_id, base["id"])
            out.append({
                "id": base["id"],
                "name": base["name"],
                "description": base["description"],
                "job": base["job"],
                "writes_via": base["writes_via"],
                "status": "paused" if state["paused"] else ("simulate" if state["dry_run"] else "active"),
                "paused": state["paused"],
                "dry_run": state["dry_run"],
                "mode": "simulate" if state["dry_run"] else "live",
                "last_run": state["last_run"],
                "last_status": state["last_status"],
                "last_summary": state["last_summary"],
            })
        return out

    def get_agent(self, tenant_id: str, agent_id: str) -> Optional[Dict[str, Any]]:
        for a in self.list_agents(tenant_id):
            if a["id"] == agent_id:
                return a
        return None

    def is_paused(self, tenant_id: str, agent_id: str) -> bool:
        return bool(self._row(tenant_id, agent_id)["paused"])

    def set_paused(self, tenant_id: str, agent_id: str, paused: bool) -> Dict[str, Any]:
        known = {a["id"] for a in DEFAULT_AGENTS}
        if agent_id not in known:
            raise KeyError(f"Unknown agent '{agent_id}'.")
        state = self._row(tenant_id, agent_id)
        self._conn.execute(
            """INSERT INTO agent_state (tenant_id, agent_id, paused, last_run, last_status, last_summary, dry_run)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(tenant_id, agent_id) DO UPDATE SET paused = excluded.paused""",
            (tenant_id, agent_id, int(bool(paused)), state["last_run"], state["last_status"], state["last_summary"], int(state["dry_run"])),
        )
        self._conn.commit()
        self.log_action(tenant_id, agent_id, "PAUSED" if paused else "RESUMED", "via agent control")
        return self.get_agent(tenant_id, agent_id)

    def is_dry_run(self, tenant_id: str, agent_id: str) -> bool:
        """True when this agent only proposes: compute + log, never enqueue or write."""
        return bool(self._row(tenant_id, agent_id)["dry_run"])

    def set_dry_run(self, tenant_id: str, agent_id: str, dry_run: bool) -> Dict[str, Any]:
        """Simulate vs Live toggle. Dry-run logs proposals and suppresses all writes."""
        known = {a["id"] for a in DEFAULT_AGENTS}
        if agent_id not in known:
            raise KeyError(f"Unknown agent '{agent_id}'.")
        state = self._row(tenant_id, agent_id)
        self._conn.execute(
            """INSERT INTO agent_state (tenant_id, agent_id, paused, last_run, last_status, last_summary, dry_run)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(tenant_id, agent_id) DO UPDATE SET dry_run = excluded.dry_run""",
            (tenant_id, agent_id, int(state["paused"]), state["last_run"], state["last_status"], state["last_summary"], int(bool(dry_run))),
        )
        self._conn.commit()
        self.log_action(tenant_id, agent_id, "SIMULATE_ON" if dry_run else "SIMULATE_OFF", "via agent control")
        return self.get_agent(tenant_id, agent_id)

    def log_proposal(self, tenant_id: str, agent_id: str, detail: str) -> Dict[str, Any]:
        """Record a simulated action: computed, logged, never written to the queue or CRM."""
        return self.log_action(tenant_id, agent_id, "DRY_RUN_PROPOSAL", detail)

    def record_run(self, tenant_id: str, agent_id: str, status: str = "ok", summary: str = "") -> None:
        ts = _now()
        state = self._row(tenant_id, agent_id)
        self._conn.execute(
            """INSERT INTO agent_state (tenant_id, agent_id, paused, last_run, last_status, last_summary, dry_run)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(tenant_id, agent_id) DO UPDATE SET
                 last_run = excluded.last_run,
                 last_status = excluded.last_status,
                 last_summary = excluded.last_summary""",
            (tenant_id, agent_id, int(state["paused"]), ts, status, summary or "", int(state["dry_run"])),
        )
        self._conn.commit()
        self.log_action(tenant_id, agent_id, f"RUN_{status.upper()}", summary or "")

    def log_action(self, tenant_id: str, agent_id: str, action: str, detail: str = "") -> Dict[str, Any]:
        """Append-only: never updates or deletes prior agent action rows."""
        ts = _now()
        self._conn.execute(
            "INSERT INTO agent_actions (timestamp, tenant_id, agent_id, action, detail) VALUES (?, ?, ?, ?, ?)",
            (ts, tenant_id, agent_id, action, detail or ""),
        )
        self._conn.commit()
        return {
            "timestamp": ts,
            "tenant_id": tenant_id,
            "agent_id": agent_id,
            "action": action,
            "detail": detail or "",
            "category": "agent",
        }

    def list_actions(self, tenant_id: str, agent_id: str = "", limit: int = 50) -> List[Dict[str, Any]]:
        limit = max(1, min(int(limit or 50), 200))
        if agent_id:
            rows = self._conn.execute(
                "SELECT timestamp, tenant_id, agent_id, action, detail FROM agent_actions WHERE tenant_id = ? AND agent_id = ? ORDER BY id DESC LIMIT ?",
                (tenant_id, agent_id, limit),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT timestamp, tenant_id, agent_id, action, detail FROM agent_actions WHERE tenant_id = ? ORDER BY id DESC LIMIT ?",
                (tenant_id, limit),
            ).fetchall()
        return [
            {
                "timestamp": r[0],
                "tenant_id": r[1],
                "agent_id": r[2],
                "action": r[3],
                "detail": r[4] or "",
                "category": "agent",
            }
            for r in rows
        ]
