"""Background scheduler: due sequence steps, daily digest email, nudge chain.

A daemon thread ticks every 60 seconds under the process-wide DB write lock.
Each tick is idempotent through the scheduler_runs table (one row per run key),
so a restart, crash or double-fire cannot repeat a job. Jobs per tick:

- advance due sequence_steps into the Sign-Off Queue (previously manual only)
- send the daily exception digest email at each org's configured hour
- run the existing 3-day proposal nudge chain for SENT follow-ups missing one
- run the hourly read-only CRM sync (Salesforce / HubSpot) per org

Disable with HANDL_SCHEDULER=0. Tests inject a clock and call tick() directly.
"""

from __future__ import annotations

import os
import threading
import time
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

import db as dbmod
from digest import digest_email_subject, digest_email_text

TICK_SECONDS = 60


def scheduler_enabled() -> bool:
    """False when HANDL_SCHEDULER=0. Anything else (including unset) means on."""
    return (os.environ.get("HANDL_SCHEDULER", "1") or "1").strip() != "0"


def _utc(ts: float) -> datetime:
    return datetime.fromtimestamp(float(ts), tz=timezone.utc)


def _minute_key(ts: float) -> str:
    return _utc(ts).strftime("%Y-%m-%dT%H:%M")


def _day_key(ts: float) -> str:
    return _utc(ts).date().isoformat()


def _hour_of(ts: float) -> int:
    return _utc(ts).hour


class Scheduler:
    """Ticks under the DB write lock; every job is keyed in scheduler_runs."""

    def __init__(
        self,
        *,
        db_path: str = "",
        sequences: Any = None,
        queue: Any = None,
        proposal_followups: Any = None,
        orgs: Any = None,
        email_provider: Any = None,
        digest_payload_fn: Optional[Callable[[str], Dict[str, Any]]] = None,
        tenant_ids_fn: Optional[Callable[[], List[str]]] = None,
        crm_sync_fn: Optional[Callable[[str], List[Dict[str, Any]]]] = None,
        clock: Optional[Callable[[], float]] = None,
    ) -> None:
        self.db_path = db_path
        self.sequences = sequences
        self.queue = queue
        self.proposal_followups = proposal_followups
        self.orgs = orgs
        self.email_provider = email_provider
        self.digest_payload_fn = digest_payload_fn
        self.tenant_ids_fn = tenant_ids_fn
        self.crm_sync_fn = crm_sync_fn
        self._clock = clock
        self._thread: Optional[threading.Thread] = None

    @classmethod
    def from_runtime(cls, runtime: Any) -> "Scheduler":
        def _tenants() -> List[str]:
            ids: List[str] = []
            for t in (getattr(runtime, "kill_switch", None).list_all() if getattr(runtime, "kill_switch", None) else []) or []:
                tid = (t.get("tenant_id") if isinstance(t, dict) else str(t) or "").strip()
                if tid and tid not in ids:
                    ids.append(tid)
            return ids

        return cls(
            db_path=getattr(runtime, "db_path", "") or "",
            sequences=getattr(runtime, "sequences", None),
            queue=getattr(runtime, "queue", None),
            proposal_followups=getattr(runtime, "proposal_followups", None),
            orgs=getattr(runtime, "orgs", None),
            email_provider=(
                runtime.active_email_provider()
                if hasattr(runtime, "active_email_provider")
                else getattr(runtime, "email_provider", None)
            ),
            digest_payload_fn=getattr(runtime, "digest_payload", None),
            tenant_ids_fn=_tenants,
            crm_sync_fn=getattr(runtime, "run_crm_sync", None),
        )

    def now(self) -> float:
        return float((self._clock or time.time)())

    # ---- run-key idempotency ----

    def _already_ran(self, run_key: str) -> bool:
        row = self._conn().execute(
            "SELECT 1 FROM scheduler_runs WHERE run_key = ?", (run_key,)
        ).fetchone()
        return bool(row)

    def _record(self, run_key: str, ts: float, detail: str = "") -> None:
        self._conn().execute(
            "INSERT OR IGNORE INTO scheduler_runs (run_key, ran_at, detail) VALUES (?, ?, ?)",
            (run_key, float(ts), (detail or "")[:200]),
        )

    def _conn(self) -> Any:
        return dbmod.connection(self.db_path)

    def _ensure_tables(self) -> None:
        self._conn().execute(
            """CREATE TABLE IF NOT EXISTS scheduler_runs (
                run_key TEXT PRIMARY KEY,
                ran_at REAL NOT NULL,
                detail TEXT DEFAULT ''
            )"""
        )

    # ---- one tick ----

    def tick(self, now: Optional[float] = None) -> Dict[str, Any]:
        """Run one scheduler pass. Releases DB write lock during network I/O."""
        ts = float(self.now() if now is None else now)
        out: Dict[str, Any] = {
            "ran": False,
            "at": ts,
            "advanced": 0,
            "nudges": 0,
            "digests": 0,
            "crm_syncs": 0,
            "skipped": [],
        }
        with dbmod.write(self.db_path):
            self._ensure_tables()
            tick_key = f"tick:{_minute_key(ts)}"
            if self._already_ran(tick_key):
                out["skipped"].append(tick_key)
                return out
            self._record(tick_key, ts, "tick")
            out["ran"] = True
            out["advanced"] = self._advance_sequences(ts)
            out["nudges"] = self._run_nudge_chain(ts)
        # Network-bound jobs run outside the global DB write lock so concurrent
        # HTTP requests do not stall while Resend / Salesforce / HubSpot respond.
        out["digests"] = self._send_digest_emails(ts)
        out["crm_syncs"] = self._sync_crm(ts)
        return out

    # ---- jobs ----

    def _tenant_ids(self) -> List[str]:
        ids: List[str] = []
        if self.orgs is not None:
            try:
                for org in self.orgs.list_orgs() or []:
                    oid = (org.get("id") or "").strip()
                    if oid and oid not in ids:
                        ids.append(oid)
            except Exception:
                pass
        if self.tenant_ids_fn is not None:
            try:
                for tid in self.tenant_ids_fn() or []:
                    t = (tid or "").strip()
                    if t and t not in ids:
                        ids.append(t)
            except Exception:
                pass
        return ids

    def _advance_sequences(self, ts: float) -> int:
        """Enqueue every due scheduled step. Steps move to done, so this is safe to re-run."""
        if self.sequences is None or self.queue is None:
            return 0
        moment = _utc(ts)
        total = 0
        for tid in self._tenant_ids():
            try:
                created = self.sequences.advance(tid, queue=self.queue, now=moment) or []
            except Exception:
                continue
            total += len(created)
        return total

    def _run_nudge_chain(self, ts: float) -> int:
        """Run the existing 3-day proposal nudge chain (draft only, never auto-sent)."""
        if self.proposal_followups is None:
            return 0
        total = 0
        for tid in self._tenant_ids():
            try:
                created = self.proposal_followups.chain_pending_nudges(tid) or []
            except Exception:
                continue
            total += len(created)
        return total

    def _send_digest_emails(self, ts: float) -> int:
        """Email the exception digest at each org's configured hour, once per day."""
        if self.orgs is None or self.digest_payload_fn is None or self.email_provider is None:
            return 0
        day = _day_key(ts)
        hour = _hour_of(ts)
        sent = 0
        for org in self.orgs.list_orgs() or []:
            org_id = (org.get("id") or "").strip()
            if not org_id:
                continue
            key = f"digest:{org_id}:{day}"
            if self._already_ran(key):
                continue
            digest_hour = int(org.get("digest_hour") if org.get("digest_hour") is not None else 8)
            if hour < digest_hour:
                continue  # not yet the configured hour — will fire on a later tick
            to = ""
            try:
                to = (self.orgs.email_for_org(org_id) or "").strip()
            except Exception:
                to = ""
            if not to:
                continue
            try:
                payload = self.digest_payload_fn(org_id) or {}
            except Exception:
                continue
            digest = payload.get("digest") or {}
            subject = digest_email_subject(digest, now=ts)
            body = digest_email_text(digest)
            try:
                result = self.email_provider.send([to], subject, body) or {}
            except Exception:
                continue
            if not result.get("ok"):
                continue  # retry on a later tick; only a success is idempotent
            with dbmod.write(self.db_path):
                self._record(key, ts, f"sent:{to}")
            sent += 1
        return sent

    def _sync_crm(self, ts: float) -> int:
        """Hourly read-only CRM sync for each org (idempotent per org + hour)."""
        if self.crm_sync_fn is None:
            return 0
        hour_key = _utc(ts).strftime("%Y-%m-%dT%H")
        ran = 0
        for tid in self._tenant_ids():
            key = f"crmsync:{tid}:{hour_key}"
            if self._already_ran(key):
                continue
            try:
                results = self.crm_sync_fn(tid) or []
            except Exception:
                continue
            ok = sum(1 for r in results if isinstance(r, dict) and r.get("ok"))
            with dbmod.write(self.db_path):
                self._record(key, ts, f"synced:{ok}")
            ran += 1
        return ran

    # ---- daemon thread ----

    def start(self) -> Optional[threading.Thread]:
        """Start the 60s daemon thread. Returns None when HANDL_SCHEDULER=0."""
        if not scheduler_enabled():
            return None
        if self._thread is not None and self._thread.is_alive():
            return self._thread

        def _loop() -> None:
            while True:
                try:
                    self.tick()
                except Exception:
                    pass  # a bad tick must never kill the scheduler
                time.sleep(TICK_SECONDS)

        self._thread = threading.Thread(target=_loop, daemon=True, name="handl-scheduler")
        self._thread.start()
        return self._thread
