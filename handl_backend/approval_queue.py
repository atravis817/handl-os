"""Human-in-the-loop approval queue with SQLite persistence and compliance guardrails."""

import sqlite3
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List

from auth_store import data_dir


REQUIRED_DISCLAIMER_MARKERS = (
    "subject to site survey",
    "sujetos a inspección del sitio",
)


@dataclass
class QueueItem:
    id: str
    tenant_id: str
    opportunity_id: str
    task_type: str
    draft_text: str
    status: str = "PENDING_APPROVAL"
    created_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    to_email: str = ""


class ApprovalQueue:
    """Manages approval-gated drafts with SQLite persistence and compliance guardrails."""

    def __init__(self, db_path: str = "") -> None:
        self.db_path = Path(db_path) if db_path else data_dir() / "handl.db"
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS queue (id TEXT PRIMARY KEY, tenant_id TEXT, opportunity_id TEXT, task_type TEXT, draft_text TEXT, status TEXT, created_at TEXT)"
        )
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS audit_log (id INTEGER PRIMARY KEY AUTOINCREMENT, timestamp TEXT, tenant_id TEXT, item_id TEXT, action TEXT)"
        )
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS feedback_tickets (id TEXT PRIMARY KEY, tenant_id TEXT, user TEXT, message TEXT, status TEXT, created_at TEXT, resolved_at TEXT)"
        )
        if not self._has_column("queue", "to_email"):
            self._conn.execute("ALTER TABLE queue ADD COLUMN to_email TEXT DEFAULT ''")
        self._conn.execute(
            "ALTER TABLE queue ADD COLUMN touch INTEGER DEFAULT 1"
        ) if not self._has_column("queue", "touch") else None
        self._conn.commit()
        self._items: Dict[str, QueueItem] = {}
        self.audit_log: List[Dict[str, str]] = []
        self._load()

    def _load(self) -> None:
        cols = [r[1] for r in self._conn.execute("PRAGMA table_info(queue)")]
        email_sel = "to_email" if "to_email" in cols else "''"
        for row in self._conn.execute(
            f"SELECT id, tenant_id, opportunity_id, task_type, draft_text, status, created_at, {email_sel} FROM queue"
        ):
            item = QueueItem(row[0], row[1], row[2], row[3], row[4], row[5], row[6], row[7] or "")
            self._items[item.id] = item
        for row in self._conn.execute("SELECT timestamp, tenant_id, item_id, action FROM audit_log ORDER BY id DESC LIMIT 100"):
            self.audit_log.append({"timestamp": row[0], "tenant_id": row[1], "item_id": row[2], "action": row[3]})

    def enqueue(self, tenant_id: str, opportunity_id: str, task_type: str, draft_text: str, to_email: str = "") -> QueueItem:
        for existing in self._items.values():
            if existing.tenant_id == tenant_id and existing.opportunity_id == opportunity_id and existing.task_type == task_type and existing.status == "PENDING_APPROVAL":
                return existing
        item = QueueItem(
            id=str(uuid.uuid4())[:8],
            tenant_id=tenant_id,
            opportunity_id=opportunity_id,
            task_type=task_type,
            draft_text=draft_text,
            to_email=to_email or "",
        )
        self._items[item.id] = item
        self._conn.execute(
            "INSERT INTO queue (id, tenant_id, opportunity_id, task_type, draft_text, status, created_at, to_email) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (item.id, item.tenant_id, item.opportunity_id, item.task_type, item.draft_text, item.status, item.created_at, item.to_email),
        )
        self._conn.commit()
        self._log(tenant_id, item.id, "ENQUEUED")
        return item

    def enqueue_autonomous(self, tenant_id: str, opportunity_id: str, task_type: str, draft_text: str, to_email: str = "") -> QueueItem:
        """Enqueue and let the agent handle it immediately (disclaimer still mandatory)."""
        item = self.enqueue(tenant_id, opportunity_id, task_type, draft_text, to_email=to_email)
        try:
            return self.approve(tenant_id, item.id, autonomous=True)
        except ValueError:
            return item

    def list_items(self, tenant_id: str) -> List[Dict[str, str]]:
        return [
            {
                "id": i.id,
                "opportunity_id": i.opportunity_id,
                "task_type": i.task_type,
                "draft_text": i.draft_text,
                "status": i.status,
                "created_at": i.created_at,
                "to_email": i.to_email,
            }
            for i in self._items.values()
            if i.tenant_id == tenant_id
        ]

    def list_audit(self, tenant_id: str, limit: int = 100) -> List[Dict[str, str]]:
        return [
            entry for entry in self.audit_log if entry.get("tenant_id") == tenant_id
        ][:limit]

    def _has_column(self, table: str, col: str) -> bool:
        rows = self._conn.execute(f"PRAGMA table_info({table})").fetchall()
        return any(r[1] == col for r in rows)

    def enqueue_followup(self, tenant_id: str, opportunity_id: str, draft_text: str, touch: int = 2) -> QueueItem:
        """Outreach-style multi-touch cadence: schedule the next touch on an opportunity."""
        for existing in self._items.values():
            if (
                existing.tenant_id == tenant_id
                and existing.opportunity_id == opportunity_id
                and existing.task_type == "followup_touch"
                and existing.status == "PENDING_APPROVAL"
            ):
                return existing
        item = QueueItem(
            id=str(uuid.uuid4())[:8],
            tenant_id=tenant_id,
            opportunity_id=opportunity_id,
            task_type="followup_touch",
            draft_text=draft_text,
        )
        self._items[item.id] = item
        self._conn.execute(
            "INSERT INTO queue (id, tenant_id, opportunity_id, task_type, draft_text, status, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (item.id, item.tenant_id, item.opportunity_id, item.task_type, item.draft_text, item.status, item.created_at),
        )
        self._conn.commit()
        self._log(tenant_id, item.id, f"FOLLOWUP_SCHEDULED_TOUCH{touch}")
        return item

    def purge_tenant(self, tenant_id: str) -> int:
        tid = (tenant_id or "").strip().lower()
        if not tid:
            return 0
        # match either original or normalized forms
        cur = self._conn.execute(
            "DELETE FROM queue WHERE lower(trim(tenant_id)) = ?", (tid,)
        )
        self._conn.execute("DELETE FROM feedback_tickets WHERE lower(trim(tenant_id)) = ?", (tid,))
        self._conn.commit()
        for key in list(self._items.keys()):
            item = self._items[key]
            if (item.tenant_id or "").strip().lower() == tid:
                del self._items[key]
        return cur.rowcount

    def save_captured_rows(self, tenant_id: str, source: str, title: str, url: str, rows: List[Dict[str, str]]) -> int:
        tid = (tenant_id or "").strip().lower()
        self._conn.execute(
            """CREATE TABLE IF NOT EXISTS captured_rows (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tenant_id TEXT, source TEXT, title TEXT, url TEXT, row TEXT, created_at TEXT)"""
        )
        ts = datetime.now(timezone.utc).isoformat()
        for r in rows[:500]:
            text = r.get("row") or " | ".join(str(v) for v in r.values() if v)
            if not text:
                continue
            self._conn.execute(
                "INSERT INTO captured_rows (tenant_id, source, title, url, row, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (tid, source, title, url, text, ts),
            )
        self._conn.commit()
        return len(rows)

    def list_captured(self, tenant_id: str, source: str = "", limit: int = 100) -> List[Dict[str, str]]:
        tid = (tenant_id or "").strip().lower()
        self._conn.execute(
            """CREATE TABLE IF NOT EXISTS captured_rows (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tenant_id TEXT, source TEXT, title TEXT, url TEXT, row TEXT, created_at TEXT)"""
        )
        if source:
            cur = self._conn.execute(
                "SELECT id, source, title, url, row, created_at FROM captured_rows WHERE tenant_id = ? AND source = ? ORDER BY id DESC LIMIT ?",
                (tid, source, limit),
            )
        else:
            cur = self._conn.execute(
                "SELECT id, source, title, url, row, created_at FROM captured_rows WHERE tenant_id = ? ORDER BY id DESC LIMIT ?",
                (tid, limit),
            )
        return [
            {"id": r[0], "source": r[1], "title": r[2], "url": r[3], "row": r[4], "created_at": r[5]}
            for r in cur
        ]

    def create_feedback_ticket(self, tenant_id: str, user: str, message: str) -> Dict[str, str]:
        ticket_id = str(uuid.uuid4())[:8]
        created_at = datetime.now(timezone.utc).isoformat()
        self._conn.execute(
            "INSERT INTO feedback_tickets (id, tenant_id, user, message, status, created_at, resolved_at) VALUES (?, ?, ?, ?, 'open', ?, '')",
            (ticket_id, tenant_id, user, message, created_at),
        )
        self._conn.commit()
        self._log(tenant_id, ticket_id, f"FEEDBACK: {message}")
        return {"id": ticket_id, "status": "open", "created_at": created_at}

    def list_feedback_tickets(self, status: str = "") -> List[Dict[str, str]]:
        if status:
            rows = self._conn.execute(
                "SELECT id, tenant_id, user, message, status, created_at, resolved_at FROM feedback_tickets WHERE status = ? ORDER BY created_at DESC LIMIT 200",
                (status,),
            )
        else:
            rows = self._conn.execute(
                "SELECT id, tenant_id, user, message, status, created_at, resolved_at FROM feedback_tickets ORDER BY created_at DESC LIMIT 200"
            )
        return [
            {
                "id": r[0], "tenant_id": r[1], "user": r[2], "message": r[3],
                "status": r[4], "created_at": r[5], "resolved_at": r[6],
            }
            for r in rows
        ]

    def resolve_feedback_ticket(self, ticket_id: str) -> Dict[str, str]:
        resolved_at = datetime.now(timezone.utc).isoformat()
        cur = self._conn.execute(
            "UPDATE feedback_tickets SET status = 'resolved', resolved_at = ? WHERE id = ?",
            (resolved_at, ticket_id),
        )
        self._conn.commit()
        if cur.rowcount != 1:
            raise KeyError(f"Feedback ticket '{ticket_id}' not found.")
        self._log("", ticket_id, "FEEDBACK_RESOLVED")
        return {"id": ticket_id, "status": "resolved", "resolved_at": resolved_at}

    def approve(self, tenant_id: str, item_id: str, autonomous: bool = False) -> QueueItem:
        item = self._get(tenant_id, item_id)
        lowered = item.draft_text.lower()
        if not any(marker in lowered for marker in REQUIRED_DISCLAIMER_MARKERS):
            self._log(tenant_id, item_id, "BLOCKED_MISSING_DISCLAIMER")
            raise ValueError("COMPLIANCE_BLOCK: Mandatory proposal/estimate disclaimer is missing.")
        item.status = "APPROVED"
        self._conn.execute("UPDATE queue SET status = ? WHERE id = ?", (item.status, item.id))
        self._conn.commit()
        self._log(tenant_id, item_id, "AUTONOMOUS_APPROVED" if autonomous else "APPROVED")
        return item

    def mark_sent(self, tenant_id: str, item_id: str, to_email: str = "") -> QueueItem:
        item = self._get(tenant_id, item_id)
        if to_email:
            item.to_email = to_email
        item.status = "SENT"
        self._conn.execute("UPDATE queue SET status = ?, to_email = ? WHERE id = ?", (item.status, item.to_email, item.id))
        self._conn.commit()
        self._log(tenant_id, item.id, f"SENT:{item.to_email}")
        return item

    def reject(self, tenant_id: str, item_id: str) -> QueueItem:
        item = self._get(tenant_id, item_id)
        item.status = "REJECTED"
        self._conn.execute("UPDATE queue SET status = ? WHERE id = ?", (item.status, item.id))
        self._conn.commit()
        self._log(tenant_id, item_id, "REJECTED")
        return item

    def _get(self, tenant_id: str, item_id: str) -> QueueItem:
        item = self._items.get(item_id)
        if not item or item.tenant_id != tenant_id:
            raise KeyError(f"Queue item '{item_id}' not found.")
        return item

    def _log(self, tenant_id: str, item_id: str, action: str) -> None:
        ts = datetime.now(timezone.utc).isoformat()
        self.audit_log.insert(0, {
            "timestamp": ts,
            "tenant_id": tenant_id,
            "item_id": item_id,
            "action": action,
        })
        self._conn.execute(
            "INSERT INTO audit_log (timestamp, tenant_id, item_id, action) VALUES (?, ?, ?, ?)",
            (ts, tenant_id, item_id, action),
        )
        self._conn.commit()
