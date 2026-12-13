"""Won-deal delivery handoff: permit / survey / install / PTO checklist.

When a deal moves to Won, a delivery checklist is created and linked to the
opportunity. Steps toggle to done; progress surfaces as "Delivery: n/m complete"
on the deal card and Mission. Sandbox rows never mix with live.
"""

import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from auth_store import data_dir


DEFAULT_STEPS = (
    ("permit", "Permit"),
    ("survey", "Survey"),
    ("install", "Install"),
    ("pto", "PTO"),
)

STEP_CODES = tuple(code for code, _ in DEFAULT_STEPS)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def is_won_stage(stage: str) -> bool:
    """True when a pipeline stage marks the deal Won."""
    s = (stage or "").strip().lower()
    return s in ("won", "closed won", "closed-won")


class DeliveryChecklist:
    """Per-tenant delivery checklists keyed by opportunity, isolated by sandbox flag."""

    def __init__(self, db_path: str = "") -> None:
        self.db_path = Path(db_path) if db_path else data_dir() / "handl.db"
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.execute(
            """CREATE TABLE IF NOT EXISTS delivery_checklists (
                id TEXT PRIMARY KEY, tenant_id TEXT, opportunity_id TEXT,
                won_stage TEXT DEFAULT 'Won', sandbox INTEGER DEFAULT 0,
                created_at TEXT
            )"""
        )
        self._conn.execute(
            """CREATE TABLE IF NOT EXISTS delivery_steps (
                id TEXT PRIMARY KEY, checklist_id TEXT, tenant_id TEXT,
                code TEXT, label TEXT, done INTEGER DEFAULT 0,
                done_at TEXT DEFAULT '', note TEXT DEFAULT ''
            )"""
        )
        self._conn.commit()

    def create_for_won(
        self,
        tenant_id: str,
        opportunity_id: str,
        stage: str = "Won",
        sandbox: bool = False,
    ) -> Dict[str, Any]:
        """Create the delivery checklist for a won opportunity (idempotent per mode)."""
        tid = (tenant_id or "").strip().lower()
        opp = (opportunity_id or "").strip()
        if not opp:
            raise ValueError("INVALID_OPPORTUNITY: opportunity_id is required.")
        existing = self._find(tid, opp, sandbox=bool(sandbox))
        if existing:
            return self._pack(existing[0], existing[1])
        cid = "dlv_" + str(uuid.uuid4())[:8]
        self._conn.execute(
            "INSERT INTO delivery_checklists (id, tenant_id, opportunity_id, won_stage, sandbox, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (cid, tid, opp, (stage or "Won").strip(), 1 if sandbox else 0, _now()),
        )
        for code, label in DEFAULT_STEPS:
            self._conn.execute(
                "INSERT INTO delivery_steps (id, checklist_id, tenant_id, code, label, done, done_at, note) VALUES (?, ?, ?, ?, ?, 0, '', '')",
                ("dst_" + str(uuid.uuid4())[:8], cid, tid, code, label),
            )
        self._conn.commit()
        row = self._conn.execute(
            "SELECT id, tenant_id, opportunity_id, won_stage, sandbox, created_at FROM delivery_checklists WHERE id = ?",
            (cid,),
        ).fetchone()
        steps = self._conn.execute(
            "SELECT id, checklist_id, tenant_id, code, label, done, done_at, note FROM delivery_steps WHERE checklist_id = ? ORDER BY rowid",
            (cid,),
        ).fetchall()
        return self._pack(row, steps)

    def get(self, tenant_id: str, opportunity_id: str, mode: str = "live") -> Optional[Dict[str, Any]]:
        tid = (tenant_id or "").strip().lower()
        opp = (opportunity_id or "").strip()
        found = self._find(tid, opp, mode=mode)
        if not found:
            return None
        return self._pack(found[0], found[1])

    def list(self, tenant_id: str, mode: str = "live") -> List[Dict[str, Any]]:
        tid = (tenant_id or "").strip().lower()
        out: List[Dict[str, Any]] = []
        for row in self._conn.execute(
            "SELECT id, tenant_id, opportunity_id, won_stage, sandbox, created_at FROM delivery_checklists WHERE tenant_id = ? ORDER BY created_at",
            (tid,),
        ).fetchall():
            if not self._mode_ok(row[4], mode):
                continue
            steps = self._conn.execute(
                "SELECT id, checklist_id, tenant_id, code, label, done, done_at, note FROM delivery_steps WHERE checklist_id = ? ORDER BY rowid",
                (row[0],),
            ).fetchall()
            out.append(self._pack(row, steps))
        return out

    def toggle_step(
        self,
        tenant_id: str,
        opportunity_id: str,
        step_code: str,
        done: Optional[bool] = None,
        mode: str = "live",
        note: str = "",
    ) -> Dict[str, Any]:
        """Set or flip one delivery step; returns the updated checklist."""
        tid = (tenant_id or "").strip().lower()
        opp = (opportunity_id or "").strip()
        code = (step_code or "").strip().lower()
        if code not in STEP_CODES:
            raise ValueError(f"INVALID_STEP: expected one of {', '.join(STEP_CODES)}")
        found = self._find(tid, opp, mode=mode)
        if not found:
            raise KeyError(f"No delivery checklist for '{opp}'.")
        cid = found[0][0]
        step_row = self._conn.execute(
            "SELECT id, done FROM delivery_steps WHERE checklist_id = ? AND code = ?",
            (cid, code),
        ).fetchone()
        if not step_row:
            raise KeyError(f"No delivery step '{code}'.")
        new_done = (not bool(step_row[1])) if done is None else bool(done)
        self._conn.execute(
            "UPDATE delivery_steps SET done = ?, done_at = ?, note = ? WHERE id = ?",
            (1 if new_done else 0, _now() if new_done else "", (note or "").strip(), step_row[0]),
        )
        self._conn.commit()
        return self.get(tid, opp, mode=mode) or {}

    def progress(self, tenant_id: str, opportunity_id: str, mode: str = "live") -> Dict[str, Any]:
        """Compact 'Delivery: n/m complete' summary for deal cards and Mission."""
        cl = self.get(tenant_id, opportunity_id, mode=mode)
        if not cl:
            return {"label": "", "done": 0, "total": 0, "complete": False}
        done = sum(1 for s in cl["steps"] if s.get("done"))
        total = len(cl["steps"])
        return {
            "label": f"Delivery: {done}/{total} complete",
            "done": done,
            "total": total,
            "complete": done >= total and total > 0,
            "checklist_id": cl["id"],
        }

    def _find(self, tenant_id: str, opportunity_id: str, sandbox: bool = False, mode: str = ""):
        if mode:
            rows = self._conn.execute(
                "SELECT id, tenant_id, opportunity_id, won_stage, sandbox, created_at FROM delivery_checklists WHERE tenant_id = ? AND opportunity_id = ?",
                (tenant_id, opportunity_id),
            ).fetchall()
            rows = [r for r in rows if self._mode_ok(r[4], mode)]
            if not rows:
                return None
            row = rows[0]
        else:
            row = self._conn.execute(
                "SELECT id, tenant_id, opportunity_id, won_stage, sandbox, created_at FROM delivery_checklists WHERE tenant_id = ? AND opportunity_id = ? AND sandbox = ?",
                (tenant_id, opportunity_id, 1 if sandbox else 0),
            ).fetchone()
        if not row:
            return None
        steps = self._conn.execute(
            "SELECT id, checklist_id, tenant_id, code, label, done, done_at, note FROM delivery_steps WHERE checklist_id = ? ORDER BY rowid",
            (row[0],),
        ).fetchall()
        return row, steps

    @staticmethod
    def _mode_ok(sandbox_val: int, mode: str) -> bool:
        m = (mode or "live").strip().lower()
        if m == "all":
            return True
        if m == "sandbox":
            return bool(sandbox_val)
        return not bool(sandbox_val)

    @staticmethod
    def _pack(row, steps) -> Dict[str, Any]:
        return {
            "id": row[0],
            "tenant_id": row[1],
            "opportunity_id": row[2],
            "won_stage": row[3] or "Won",
            "sandbox": bool(row[4]),
            "created_at": row[5] or "",
            "steps": [
                {
                    "id": s[0],
                    "code": s[3],
                    "label": s[4],
                    "done": bool(s[5]),
                    "done_at": s[6] or "",
                    "note": s[7] or "",
                }
                for s in steps
            ],
        }
