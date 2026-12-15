"""Lightweight sequences/cadences: multi-step draft + task + delay, stop-on-reply.

Enroll a deal/contact from Pipeline, a stage change, a form submit, or manually.
Steps land in the ApprovalQueue as follow-up_touch-style items via the queue;
this module owns scheduling and cancellation only.
"""

import db as dbmod
import json
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from auth_store import data_dir


STEP_KINDS = ("draft", "task")

DEFAULT_SEQUENCE_NAME = "Welcome cadence"
DEFAULT_STEPS = [
    {"kind": "draft", "delay_days": 0, "task_type": "followup_touch"},
    {"kind": "task", "delay_days": 2, "task_type": "sequence_task"},
    {"kind": "draft", "delay_days": 5, "task_type": "proposal_recap"},
]

REENGAGE_SEQUENCE_NAME = "Second chance re-engage"
REENGAGE_STEPS = [
    {"kind": "draft", "delay_days": 0, "task_type": "followup_touch"},
    {"kind": "task", "delay_days": 3, "task_type": "sequence_task"},
]

# Stale-pipeline re-engagement: flagged deals auto-enroll here so the chase keeps moving.
STALE_REENGAGE_SEQUENCE_NAME = "Stale re-engage"
STALE_REENGAGE_STEPS = [
    {"kind": "draft", "delay_days": 0, "task_type": "followup_touch"},
    {"kind": "task", "delay_days": 3, "task_type": "sequence_task"},
]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def _parse_iso(value: str) -> datetime:
    try:
        dt = datetime.fromisoformat((value or "").replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return _now()


def normalize_steps(steps: Any) -> List[Dict[str, Any]]:
    """Validate and normalize a step list: kind draft|task, delay_days >= 0."""
    if not steps:
        steps = DEFAULT_STEPS
    out: List[Dict[str, Any]] = []
    for raw in steps:
        if not isinstance(raw, dict):
            raise ValueError("INVALID_STEP: each step must be an object.")
        kind = (raw.get("kind") or "draft").strip().lower()
        if kind not in STEP_KINDS:
            raise ValueError(f"INVALID_STEP_KIND: expected one of {', '.join(STEP_KINDS)}")
        try:
            delay = int(raw.get("delay_days", 0) or 0)
        except (TypeError, ValueError):
            raise ValueError("INVALID_DELAY: delay_days must be an integer.")
        if delay < 0:
            raise ValueError("INVALID_DELAY: delay_days cannot be negative.")
        task_type = (raw.get("task_type") or ("followup_touch" if kind == "draft" else "sequence_task")).strip()
        out.append({"kind": kind, "delay_days": delay, "task_type": task_type})
    if not out:
        raise ValueError("INVALID_STEPS: at least one step is required.")
    return out


class SequenceEngine:
    """Per-tenant named cadences with scheduled steps and stop-on-reply."""

    def __init__(self, db_path: str = "") -> None:
        self.db_path = Path(db_path) if db_path else data_dir() / "handl.db"
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = dbmod.connection(self.db_path)
        self._conn.execute(
            """CREATE TABLE IF NOT EXISTS sequences (
                id TEXT PRIMARY KEY, tenant_id TEXT, name TEXT, stop_on_reply INTEGER DEFAULT 1,
                steps TEXT, trigger_stage TEXT DEFAULT '', created_at TEXT)"""
        )
        self._conn.execute(
            """CREATE TABLE IF NOT EXISTS sequence_enrollments (
                id TEXT PRIMARY KEY, tenant_id TEXT, sequence_id TEXT, opportunity_id TEXT,
                contact_email TEXT DEFAULT '', status TEXT DEFAULT 'active',
                current_step INTEGER DEFAULT 0, trigger TEXT DEFAULT 'manual',
                created_at TEXT, replied_at TEXT DEFAULT '')"""
        )
        self._conn.execute(
            """CREATE TABLE IF NOT EXISTS sequence_steps (
                id TEXT PRIMARY KEY, tenant_id TEXT, enrollment_id TEXT, sequence_id TEXT,
                step_index INTEGER, kind TEXT, delay_days INTEGER, task_type TEXT,
                due_at TEXT, status TEXT DEFAULT 'scheduled', queue_item_id TEXT DEFAULT '',
                detail TEXT DEFAULT '', created_at TEXT)"""
        )
        self._conn.commit()
        dbmod.ensure_schema(str(self.db_path))

    # ---- sequences ----

    def create_sequence(
        self,
        tenant_id: str,
        name: str,
        steps: Any = None,
        stop_on_reply: bool = True,
        trigger_stage: str = "",
    ) -> Dict[str, Any]:
        tid = (tenant_id or "").strip().lower()
        if not tid:
            raise ValueError("INVALID_TENANT")
        clean_name = (name or "").strip() or "Untitled sequence"
        norm = normalize_steps(steps)
        seq_id = "seq_" + str(uuid.uuid4())[:8]
        created_at = _iso(_now())
        self._conn.execute(
            "INSERT INTO sequences (id, tenant_id, name, stop_on_reply, steps, trigger_stage, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (seq_id, tid, clean_name, 1 if stop_on_reply else 0, json.dumps(norm), (trigger_stage or "").strip(), created_at),
        )
        self._conn.commit()
        return self.get_sequence(tid, seq_id) or {}

    def list_sequences(self, tenant_id: str) -> List[Dict[str, Any]]:
        tid = (tenant_id or "").strip().lower()
        rows = self._conn.execute(
            "SELECT id, tenant_id, name, stop_on_reply, steps, trigger_stage, created_at FROM sequences WHERE tenant_id = ? ORDER BY created_at",
            (tid,),
        ).fetchall()
        return [self._seq_row(r) for r in rows]

    def get_sequence(self, tenant_id: str, sequence_id: str) -> Optional[Dict[str, Any]]:
        tid = (tenant_id or "").strip().lower()
        row = self._conn.execute(
            "SELECT id, tenant_id, name, stop_on_reply, steps, trigger_stage, created_at FROM sequences WHERE tenant_id = ? AND id = ?",
            (tid, sequence_id),
        ).fetchone()
        return self._seq_row(row) if row else None

    def _seq_row(self, row) -> Dict[str, Any]:
        try:
            steps = json.loads(row[4]) if row[4] else []
        except (TypeError, ValueError, json.JSONDecodeError):
            steps = []
        return {
            "id": row[0],
            "tenant_id": row[1],
            "name": row[2],
            "stop_on_reply": bool(row[3]),
            "steps": steps,
            "trigger_stage": row[5] or "",
            "created_at": row[6] or "",
        }

    def ensure_default(self, tenant_id: str) -> Dict[str, Any]:
        """Return the tenant's welcome cadence, creating it once."""
        tid = (tenant_id or "").strip().lower()
        for seq in self.list_sequences(tid):
            if seq["name"] == DEFAULT_SEQUENCE_NAME:
                return seq
        return self.create_sequence(
            tid,
            DEFAULT_SEQUENCE_NAME,
            steps=DEFAULT_STEPS,
            stop_on_reply=True,
        )

    def default_sequence_id(self, tenant_id: str) -> str:
        return self.ensure_default(tenant_id).get("id", "")

    def ensure_reengage_default(self, tenant_id: str) -> Dict[str, Any]:
        """Return the tenant's Second Chance re-engage cadence, creating it once."""
        tid = (tenant_id or "").strip().lower()
        for seq in self.list_sequences(tid):
            if seq["name"] == REENGAGE_SEQUENCE_NAME:
                return seq
        return self.create_sequence(
            tid,
            REENGAGE_SEQUENCE_NAME,
            steps=REENGAGE_STEPS,
            stop_on_reply=True,
        )

    def reengage_sequence_id(self, tenant_id: str) -> str:
        return self.ensure_reengage_default(tenant_id).get("id", "")

    def ensure_stale_reengage_default(self, tenant_id: str) -> Dict[str, Any]:
        """Return the tenant's Stale re-engage cadence, creating it once."""
        tid = (tenant_id or "").strip().lower()
        for seq in self.list_sequences(tid):
            if seq["name"] == STALE_REENGAGE_SEQUENCE_NAME:
                return seq
        return self.create_sequence(
            tid,
            STALE_REENGAGE_SEQUENCE_NAME,
            steps=STALE_REENGAGE_STEPS,
            stop_on_reply=True,
        )

    def stale_reengage_sequence_id(self, tenant_id: str) -> str:
        return self.ensure_stale_reengage_default(tenant_id).get("id", "")

    # ---- enrollments ----

    def enroll(
        self,
        tenant_id: str,
        sequence_id: str,
        opportunity_id: str,
        contact_email: str = "",
        trigger: str = "manual",
        sandbox: bool = False,
    ) -> Dict[str, Any]:
        """Enroll a deal/contact and materialize its steps (due_at = now + cumulative delays)."""
        tid = (tenant_id or "").strip().lower()
        seq = self.get_sequence(tid, sequence_id)
        if not seq:
            raise KeyError(f"Sequence '{sequence_id}' not found.")
        opp = (opportunity_id or "").strip()
        if not opp:
            raise ValueError("INVALID_OPPORTUNITY: opportunity_id is required.")
        for existing in self._conn.execute(
            "SELECT id, status FROM sequence_enrollments WHERE tenant_id = ? AND sequence_id = ? AND opportunity_id = ?",
            (tid, sequence_id, opp),
        ).fetchall():
            if existing[1] == "active":
                return self._enrollment_row(
                    self._conn.execute(
                        "SELECT id, tenant_id, sequence_id, opportunity_id, contact_email, status, current_step, trigger, created_at, replied_at FROM sequence_enrollments WHERE id = ?",
                        (existing[0],),
                    ).fetchone()
                )
        enr_id = "enr_" + str(uuid.uuid4())[:8]
        created_at = _iso(_now())
        self._conn.execute(
            "INSERT INTO sequence_enrollments (id, tenant_id, sequence_id, opportunity_id, contact_email, status, current_step, trigger, created_at, replied_at) VALUES (?, ?, ?, ?, ?, 'active', 0, ?, ?, '')",
            (enr_id, tid, sequence_id, opp, (contact_email or "").strip(), (trigger or "manual").strip(), created_at),
        )
        base = _now()
        for idx, step in enumerate(seq["steps"]):
            due = base + timedelta(days=int(step.get("delay_days", 0) or 0))
            step_id = "sst_" + str(uuid.uuid4())[:8]
            detail = "sandbox" if sandbox else ""
            self._conn.execute(
                "INSERT INTO sequence_steps (id, tenant_id, enrollment_id, sequence_id, step_index, kind, delay_days, task_type, due_at, status, queue_item_id, detail, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'scheduled', '', ?, ?)",
                (
                    step_id,
                    tid,
                    enr_id,
                    sequence_id,
                    idx,
                    step.get("kind", "draft"),
                    int(step.get("delay_days", 0) or 0),
                    step.get("task_type", "followup_touch"),
                    _iso(due),
                    detail,
                    created_at,
                ),
            )
        self._conn.commit()
        return self.get_enrollment(tid, enr_id) or {}

    def enroll_on_stage(
        self,
        tenant_id: str,
        opportunity_id: str,
        stage: str,
        contact_email: str = "",
        sandbox: bool = False,
    ) -> List[Dict[str, Any]]:
        """Trigger: auto-enroll into every sequence whose trigger_stage matches."""
        tid = (tenant_id or "").strip().lower()
        stage_n = (stage or "").strip().lower()
        enrolled: List[Dict[str, Any]] = []
        for seq in self.list_sequences(tid):
            trig = (seq.get("trigger_stage") or "").strip().lower()
            if trig and trig == stage_n:
                enrolled.append(
                    self.enroll(
                        tid,
                        seq["id"],
                        opportunity_id,
                        contact_email=contact_email,
                        trigger=f"stage:{stage}",
                        sandbox=sandbox,
                    )
                )
        return enrolled

    def get_enrollment(self, tenant_id: str, enrollment_id: str) -> Optional[Dict[str, Any]]:
        tid = (tenant_id or "").strip().lower()
        row = self._conn.execute(
            "SELECT id, tenant_id, sequence_id, opportunity_id, contact_email, status, current_step, trigger, created_at, replied_at FROM sequence_enrollments WHERE tenant_id = ? AND id = ?",
            (tid, enrollment_id),
        ).fetchone()
        return self._enrollment_row(row) if row else None

    def _enrollment_row(self, row) -> Dict[str, Any]:
        if not row:
            return {}
        return {
            "id": row[0],
            "tenant_id": row[1],
            "sequence_id": row[2],
            "opportunity_id": row[3],
            "contact_email": row[4] or "",
            "status": row[5] or "",
            "current_step": int(row[6] or 0),
            "trigger": row[7] or "",
            "created_at": row[8] or "",
            "replied_at": row[9] or "",
        }

    def list_enrollments(self, tenant_id: str, sequence_id: str = "") -> List[Dict[str, Any]]:
        tid = (tenant_id or "").strip().lower()
        if sequence_id:
            rows = self._conn.execute(
                "SELECT id, tenant_id, sequence_id, opportunity_id, contact_email, status, current_step, trigger, created_at, replied_at FROM sequence_enrollments WHERE tenant_id = ? AND sequence_id = ? ORDER BY created_at",
                (tid, sequence_id),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT id, tenant_id, sequence_id, opportunity_id, contact_email, status, current_step, trigger, created_at, replied_at FROM sequence_enrollments WHERE tenant_id = ? ORDER BY created_at",
                (tid,),
            ).fetchall()
        return [self._enrollment_row(r) for r in rows]

    def list_steps(self, tenant_id: str, enrollment_id: str = "") -> List[Dict[str, Any]]:
        tid = (tenant_id or "").strip().lower()
        if enrollment_id:
            rows = self._conn.execute(
                "SELECT id, tenant_id, enrollment_id, sequence_id, step_index, kind, delay_days, task_type, due_at, status, queue_item_id, detail FROM sequence_steps WHERE tenant_id = ? AND enrollment_id = ? ORDER BY step_index",
                (tid, enrollment_id),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT id, tenant_id, enrollment_id, sequence_id, step_index, kind, delay_days, task_type, due_at, status, queue_item_id, detail FROM sequence_steps WHERE tenant_id = ? ORDER BY created_at, step_index",
                (tid,),
            ).fetchall()
        return [self._step_row(r) for r in rows]

    def _step_row(self, row) -> Dict[str, Any]:
        return {
            "id": row[0],
            "tenant_id": row[1],
            "enrollment_id": row[2],
            "sequence_id": row[3],
            "step_index": int(row[4] or 0),
            "kind": row[5] or "draft",
            "delay_days": int(row[6] or 0),
            "task_type": row[7] or "followup_touch",
            "due_at": row[8] or "",
            "status": row[9] or "",
            "queue_item_id": row[10] or "",
            "detail": row[11] or "",
        }

    # ---- execution ----

    def advance(
        self,
        tenant_id: str,
        queue: Any = None,
        draft_fn: Any = None,
        now: Optional[datetime] = None,
    ) -> List[Dict[str, Any]]:
        """Enqueue every due scheduled step. Returns the created queue items (payload dicts)."""
        tid = (tenant_id or "").strip().lower()
        moment = now or _now()
        moment_iso = _iso(moment)
        rows = self._conn.execute(
            "SELECT id, tenant_id, enrollment_id, sequence_id, step_index, kind, delay_days, task_type, due_at, status, queue_item_id, detail FROM sequence_steps WHERE tenant_id = ? AND status = 'scheduled' AND due_at <= ? ORDER BY due_at, step_index",
            (tid, moment_iso),
        ).fetchall()
        created: List[Dict[str, Any]] = []
        for row in rows:
            step = self._step_row(row)
            enr = self.get_enrollment(tid, step["enrollment_id"])
            if not enr or enr.get("status") != "active":
                continue
            sandbox = (step.get("detail") or "") == "sandbox"
            draft_text = self._draft_for(step, enr, draft_fn, tenant_id=tid)
            item = None
            if queue is not None:
                item = queue.enqueue(
                    tid,
                    enr.get("opportunity_id", ""),
                    step.get("task_type") or "followup_touch",
                    draft_text,
                    to_email=enr.get("contact_email") or "",
                    sandbox=sandbox,
                )
            self._conn.execute(
                "UPDATE sequence_steps SET status = 'done', queue_item_id = ? WHERE id = ?",
                (getattr(item, "id", "") or "", step["id"]),
            )
            self._conn.execute(
                "UPDATE sequence_enrollments SET current_step = ? WHERE id = ?",
                (step["step_index"] + 1, step["enrollment_id"]),
            )
            self._conn.commit()
            created.append({
                "step_id": step["id"],
                "enrollment_id": step["enrollment_id"],
                "opportunity_id": enr.get("opportunity_id", ""),
                "kind": step.get("kind", "draft"),
                "task_type": step.get("task_type", "followup_touch"),
                "draft_text": draft_text,
                "queue_item_id": getattr(item, "id", "") or "",
                "sandbox": sandbox,
            })
        return created

    def _draft_for(
        self,
        step: Dict[str, Any],
        enrollment: Dict[str, Any],
        draft_fn: Any,
        tenant_id: str = "",
    ) -> str:
        name = enrollment.get("contact_email") or enrollment.get("opportunity_id") or "there"
        body = ""
        if draft_fn is not None:
            try:
                text = draft_fn(step.get("task_type", "followup_touch"), {"customer_name": name})
                if text:
                    body = str(text)
            except Exception:
                body = ""
        if not body:
            task_type = step.get("task_type", "followup_touch")
            body = (
                f"[sequence:{step.get('kind', 'draft')}] Follow up with {name} "
                f"({enrollment.get('opportunity_id', '')}) — step {step.get('step_index', 0) + 1}, "
                f"task '{task_type}'. Estimates are preliminary and subject to site survey, utility, and AHJ approval."
            )
        # Sequence/nurture outreach is commercial: CAN-SPAM footer is required.
        from can_spam import apply_commercial_footer

        return apply_commercial_footer(
            body,
            kind="outreach",
            tenant_id=tenant_id,
            email=enrollment.get("contact_email") or "",
        )

    def mark_reply(
        self,
        tenant_id: str,
        opportunity_id: str = "",
        enrollment_id: str = "",
    ) -> Dict[str, Any]:
        """Stop-on-reply: a contact reply cancels later scheduled steps on matching enrollments."""
        tid = (tenant_id or "").strip().lower()
        if enrollment_id:
            enrollments = [e for e in [self.get_enrollment(tid, enrollment_id)] if e]
        elif opportunity_id:
            enrollments = [
                e for e in self.list_enrollments(tid)
                if e.get("opportunity_id") == opportunity_id
            ]
        else:
            raise ValueError("INVALID_REPLY: opportunity_id or enrollment_id is required.")
        stopped = 0
        cancelled_steps = 0
        replied_at = _iso(_now())
        for enr in enrollments:
            if enr.get("status") != "active":
                continue
            seq = self.get_sequence(tid, enr.get("sequence_id", "")) or {}
            self._conn.execute(
                "UPDATE sequence_enrollments SET status = 'replied', replied_at = ? WHERE id = ?",
                (replied_at, enr["id"]),
            )
            stopped += 1
            if seq.get("stop_on_reply", True):
                cur = self._conn.execute(
                    "UPDATE sequence_steps SET status = 'cancelled' WHERE enrollment_id = ? AND status = 'scheduled'",
                    (enr["id"],),
                )
                cancelled_steps += cur.rowcount
        self._conn.commit()
        return {
            "stopped_enrollments": stopped,
            "cancelled_steps": cancelled_steps,
            "replied_at": replied_at,
        }
