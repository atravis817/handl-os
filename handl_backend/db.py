"""Shared SQLite access layer for Handl.

One place for connections, PRAGMAs, the process-wide write lock, and schema
migrations. Stores use thread-local connections; every multi-statement write
goes through `with db.write(path):` so threads cannot interleave a transaction.
"""

from __future__ import annotations

import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple

_write_lock = threading.RLock()
_local = threading.local()
_init_lock = threading.RLock()
_initialized: Dict[str, bool] = {}

# ---------------------------------------------------------------------------
# Path + connection
# ---------------------------------------------------------------------------


def default_data_dir() -> Path:
    override = os.environ.get("HANDL_DATA_DIR", "").strip()
    return Path(override) if override else (Path.home() / ".handl")


def db_file(db_path: str = "") -> Path:
    """Resolve a DB file path. Empty means HANDL_DATA_DIR/handl.db."""
    p = Path(db_path) if db_path else (default_data_dir() / "handl.db")
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def _apply_pragmas(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA foreign_keys=ON")


def _is_write_sql(sql: str) -> bool:
    s = (sql or "").lstrip()
    if not s:
        return False
    verb = s.split(None, 1)[0].upper()
    return verb in (
        "INSERT", "UPDATE", "DELETE", "REPLACE", "CREATE", "ALTER",
        "DROP", "BEGIN", "COMMIT", "ROLLBACK", "VACUUM", "REINDEX",
    )


class _MaterialCursor:
    """Result rows already fetched under the lock — safe to consume unlocked."""

    def __init__(self, rows: List[Any], rowcount: int, lastrowid: Any, description: Any) -> None:
        self._rows = rows
        self._idx = 0
        self.rowcount = rowcount
        self.lastrowid = lastrowid
        self.description = description

    def fetchone(self) -> Any:
        if self._idx < len(self._rows):
            row = self._rows[self._idx]
            self._idx += 1
            return row
        return None

    def fetchall(self) -> List[Any]:
        out = self._rows[self._idx:]
        self._idx = len(self._rows)
        return out

    def fetchmany(self, size: Optional[int] = None) -> List[Any]:
        if size is None:
            return self.fetchall()
        out = self._rows[self._idx:self._idx + int(size)]
        self._idx += len(out)
        return out

    def __iter__(self) -> Iterator[Any]:
        return iter(self.fetchall())


class _GuardedConn:
    """Shared sqlite3.Connection serialized by the module write RLock.

    Reads materialize their cursor under the lock. Writes hold the lock until
    commit/rollback (or the enclosing `with db.write():` exits).
    """

    def __init__(self, raw: sqlite3.Connection, key: str) -> None:
        self._raw = raw
        self._key = key

    # -- introspection / raw escape hatch --
    @property
    def raw(self) -> sqlite3.Connection:
        return self._raw

    @property
    def row_factory(self) -> Any:
        return self._raw.row_factory

    @row_factory.setter
    def row_factory(self, value: Any) -> None:
        self._raw.row_factory = value

    def cursor(self) -> sqlite3.Cursor:
        with _write_lock:
            return self._raw.cursor()

    def executescript(self, sql: str) -> None:
        with _write_lock:
            self._raw.executescript(sql)

    def execute(self, sql: str, params: Sequence[Any] = ()) -> _MaterialCursor:
        with _write_lock:
            cur = self._raw.execute(sql, params)
            rows: List[Any] = []
            if not _is_write_sql(sql):
                rows = cur.fetchall()
            return _MaterialCursor(rows, cur.rowcount, cur.lastrowid, cur.description)

    def executemany(self, sql: str, seq: Sequence[Any]) -> _MaterialCursor:
        with _write_lock:
            cur = self._raw.executemany(sql, seq)
            return _MaterialCursor([], cur.rowcount, cur.lastrowid, cur.description)

    def executescript_result(self, sql: str) -> None:
        with _write_lock:
            self._raw.executescript(sql)

    def commit(self) -> None:
        with _write_lock:
            self._raw.commit()

    def rollback(self) -> None:
        with _write_lock:
            self._raw.rollback()

    def close(self) -> None:
        with _write_lock:
            self._raw.close()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._raw, name)


_conns: Dict[str, _GuardedConn] = {}
_conns_lock = threading.Lock()


def connection(db_path: str = "") -> _GuardedConn:
    """Process-wide guarded connection for this DB path (PRAGMAs applied)."""
    key = str(db_file(db_path))
    with _conns_lock:
        g = _conns.get(key)
        if g is None:
            raw = sqlite3.connect(key, check_same_thread=False)
            _apply_pragmas(raw)
            g = _GuardedConn(raw, key)
            _conns[key] = g
        return g


@contextmanager
def write(db_path: str = "") -> Iterator[_GuardedConn]:
    """Serialize multi-statement writes across threads. Commits on success."""
    path = str(db_file(db_path))
    ensure_schema(path)
    conn = connection(path)
    with _write_lock:
        try:
            yield conn
            conn.raw.commit()
        except Exception:
            try:
                conn.raw.rollback()
            except Exception:
                pass
            raise


@contextmanager
def read(db_path: str = "") -> Iterator[_GuardedConn]:
    """Read section (no exclusive write lock; WAL allows concurrent readers)."""
    path = str(db_file(db_path))
    ensure_schema(path)
    yield connection(path)


# ---------------------------------------------------------------------------
# Schema helpers
# ---------------------------------------------------------------------------


def table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    return row is not None


def column_exists(conn: sqlite3.Connection, table: str, col: str) -> bool:
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return any(r[1] == col for r in rows)


def ensure_column(
    conn: sqlite3.Connection, table: str, col: str, decl: str
) -> None:
    """Idempotent ADD COLUMN (kept for store bootstrap; migrations use this too)."""
    if table_exists(conn, table) and not column_exists(conn, table, col):
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")


# ---------------------------------------------------------------------------
# Migrations
# ---------------------------------------------------------------------------

# Each migration is (version, fn). fn(conn) must be idempotent.
MIGRATIONS: List[Tuple[int, Callable[[sqlite3.Connection], None]]] = []


def migration(version: int) -> Callable[[Callable[[sqlite3.Connection], None]], Callable[[sqlite3.Connection], None]]:
    def deco(fn: Callable[[sqlite3.Connection], None]) -> Callable[[sqlite3.Connection], None]:
        MIGRATIONS.append((version, fn))
        return fn

    return deco


def _bootstrap_meta(conn: sqlite3.Connection) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY,
            applied_at REAL NOT NULL
        )"""
    )


def run_migrations(conn: sqlite3.Connection) -> List[int]:
    """Apply ordered migrations not yet recorded. Returns versions applied."""
    _bootstrap_meta(conn)
    applied = {int(r[0]) for r in conn.execute("SELECT version FROM schema_migrations")}
    done: List[int] = []
    for version, fn in sorted(MIGRATIONS, key=lambda m: m[0]):
        if version in applied:
            continue
        fn(conn)
        conn.execute(
            "INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (?, ?)",
            (version, time.time()),
        )
        done.append(version)
    conn.commit()
    return done


def ensure_schema(db_path: str = "") -> None:
    """Run pending migrations once per process per DB path (thread-safe)."""
    path = str(db_file(db_path))
    if _initialized.get(path):
        return
    with _init_lock:
        if _initialized.get(path):
            return
        conn = connection(path)
        with _write_lock:
            run_migrations(conn)
        _initialized[path] = True


# ---------------------------------------------------------------------------
# Migration bodies (idempotent)
# ---------------------------------------------------------------------------


@migration(1)
def _m001_core_columns(conn: sqlite3.Connection) -> None:
    """Historical ad-hoc columns. Only ALTERs tables that stores already created.

    Stores own their CREATE TABLE statements; this migration runs after those
    so the versioned ALTERs replace the old _has_column blocks.
    """
    # AuthStore.users
    ensure_column(conn, "users", "role", "TEXT DEFAULT 'owner'")
    # ApprovalQueue.queue
    ensure_column(conn, "queue", "to_email", "TEXT DEFAULT ''")
    ensure_column(conn, "queue", "sandbox", "INTEGER DEFAULT 0")
    ensure_column(conn, "queue", "owner_email", "TEXT DEFAULT ''")
    ensure_column(conn, "queue", "touch", "INTEGER DEFAULT 1")
    # ApprovalQueue.captured_rows
    ensure_column(conn, "captured_rows", "sandbox", "INTEGER DEFAULT 0")
    # EntitlementKillSwitch.tenants
    for col, decl in (
        ("created_at", "REAL DEFAULT 0"),
        ("expires_at", "REAL"),
        ("role", "TEXT DEFAULT 'owner'"),
        ("agent_scope", "TEXT DEFAULT 'write-with-approve'"),
        ("ai_credits_total", "INTEGER DEFAULT 1000"),
        ("ai_credits_used", "INTEGER DEFAULT 0"),
        ("sandbox", "INTEGER DEFAULT 0"),
        ("trial_expires_at", "REAL"),
        ("seats", "INTEGER DEFAULT 1"),
        ("flags", "TEXT DEFAULT ''"),
        ("blocked_domains", "TEXT DEFAULT ''"),
        ("sso_required", "INTEGER DEFAULT 0"),
        ("two_factor_required", "INTEGER DEFAULT 0"),
        ("sandbox_used", "INTEGER DEFAULT 0"),
        ("free_triage_day", "TEXT DEFAULT ''"),
        ("free_triage_used", "INTEGER DEFAULT 0"),
        ("setup_score", "INTEGER DEFAULT 0"),
        ("setup_state", "TEXT DEFAULT '{}'"),
        ("setup_updated_at", "REAL DEFAULT 0"),
    ):
        ensure_column(conn, "tenants", col, decl)
    # AgentRegistry.agent_state
    ensure_column(conn, "agent_state", "dry_run", "INTEGER DEFAULT 0")
    # MediaIntakeStore.media_intake
    ensure_column(conn, "media_intake", "media_sealed", "TEXT NOT NULL DEFAULT ''")


@migration(2)
def _m002_runtime_persistence(conn: sqlite3.Connection) -> None:
    """New durable tables: pipelines, stale, admin, billing, webhooks, OAuth PKCE."""
    conn.execute(
        """CREATE TABLE IF NOT EXISTS oauth_pending (
            state TEXT PRIMARY KEY,
            payload_json TEXT NOT NULL,
            created_at REAL NOT NULL
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS pipeline_snapshots (
            tenant_id TEXT NOT NULL,
            sandbox INTEGER NOT NULL DEFAULT 0,
            csv TEXT DEFAULT '',
            synced_opps_json TEXT DEFAULT '[]',
            last_brief_json TEXT DEFAULT '{}',
            brief_history_json TEXT DEFAULT '[]',
            updated_at REAL NOT NULL,
            PRIMARY KEY (tenant_id, sandbox)
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS stale_reports (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tenant_id TEXT NOT NULL,
            kind TEXT NOT NULL DEFAULT 'report',
            payload TEXT NOT NULL,
            created_at REAL NOT NULL
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS admin_sessions (
            token TEXT PRIMARY KEY,
            expires_at REAL NOT NULL
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS override_codes (
            code TEXT PRIMARY KEY,
            email TEXT NOT NULL,
            expires_at REAL NOT NULL
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS billing_customers (
            customer_id TEXT PRIMARY KEY,
            tenant_id TEXT NOT NULL,
            updated_at REAL NOT NULL
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS webhook_events (
            event_id TEXT PRIMARY KEY,
            received_at REAL NOT NULL
        )"""
    )
    # IntegrationManager sidecars (JSON files imported once at first use).
    conn.execute(
        """CREATE TABLE IF NOT EXISTS integration_plugins (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            category TEXT DEFAULT '',
            auth_mode TEXT DEFAULT '',
            retention_days INTEGER DEFAULT 365,
            connected INTEGER DEFAULT 0,
            updated_at TEXT DEFAULT '',
            last_import TEXT DEFAULT '',
            needs_reauth INTEGER DEFAULT 0,
            owner TEXT DEFAULT ''
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS integration_state (
            tenant_id TEXT NOT NULL,
            plugin_id TEXT NOT NULL,
            state_json TEXT NOT NULL,
            PRIMARY KEY (tenant_id, plugin_id)
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS integration_keys (
            tenant_id TEXT NOT NULL,
            plugin_id TEXT NOT NULL,
            key_sealed TEXT DEFAULT '',
            PRIMARY KEY (tenant_id, plugin_id)
        )"""
    )


@migration(3)
def _m003_organizations(conn: sqlite3.Connection) -> None:
    """Multi-seat orgs: organizations, org_members, org_invites."""
    conn.execute(
        """CREATE TABLE IF NOT EXISTS organizations (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            industry_pack TEXT DEFAULT 'solar_residential',
            created_at REAL NOT NULL
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS org_members (
            org_id TEXT NOT NULL,
            user_email TEXT NOT NULL,
            role TEXT DEFAULT 'rep',
            invited_by TEXT DEFAULT '',
            joined_at REAL NOT NULL,
            PRIMARY KEY (org_id, user_email)
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS org_invites (
            token_hash TEXT PRIMARY KEY,
            org_id TEXT NOT NULL,
            email TEXT NOT NULL,
            role TEXT DEFAULT 'rep',
            expires_at REAL NOT NULL
        )"""
    )


@migration(4)
def _m004_personal_orgs(conn: sqlite3.Connection) -> None:
    """Create personal orgs and rewrite tenant_id=email rows to org_id.

    Takes a SQLite backup first, then rewrites every tenant_id=email row to the
    user's personal org id inside one transaction. Idempotent: emails that
    already map to an org are left alone, and org ids pass through unchanged.
    """
    # Resolve the on-disk path (guarded conn delegates PRAGMA).
    row = conn.execute("PRAGMA database_list").fetchone()
    db_file_path = row[2] if row else ""
    backup_path = ""
    if db_file_path and os.path.exists(db_file_path):
        try:
            from backup import run_backup
            backup_path = run_backup(db_file_path) or ""
        except Exception:
            # Fallback: raw sqlite backup next to the DB, never block the migration.
            try:
                stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
                dest = f"{db_file_path}.pre-orgs-{stamp}"
                src = sqlite3.connect(db_file_path)
                dst = sqlite3.connect(dest)
                try:
                    src.backup(dst)
                finally:
                    dst.close()
                    src.close()
                backup_path = dest
            except Exception:
                backup_path = ""
    from orgs import migrate_email_tenants_to_orgs
    summary = migrate_email_tenants_to_orgs(conn)
    summary["backup"] = backup_path


# ---------------------------------------------------------------------------
# Runtime persistence helpers (pipelines, stale, admin, billing, webhooks)
# ---------------------------------------------------------------------------


def save_pipeline_snapshot(
    db_path: str,
    tenant_id: str,
    csv_str: str,
    synced_opps: Sequence[Any],
    last_brief: Any,
    brief_history: Sequence[Any],
    sandbox: bool = False,
) -> None:
    import json

    tid = (tenant_id or "").strip().lower()
    with write(db_path) as conn:
        conn.execute(
            """INSERT OR REPLACE INTO pipeline_snapshots
               (tenant_id, sandbox, csv, synced_opps_json, last_brief_json, brief_history_json, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                tid,
                1 if sandbox else 0,
                csv_str or "",
                json.dumps(list(synced_opps or [])),
                json.dumps(last_brief or {}),
                json.dumps(list(brief_history or [])),
                time.time(),
            ),
        )


def load_pipeline_snapshot(db_path: str, tenant_id: str, sandbox: bool = False) -> Dict[str, Any]:
    import json

    tid = (tenant_id or "").strip().lower()
    with read(db_path) as conn:
        row = conn.execute(
            "SELECT csv, synced_opps_json, last_brief_json, brief_history_json FROM pipeline_snapshots WHERE tenant_id=? AND sandbox=?",
            (tid, 1 if sandbox else 0),
        ).fetchone()
    if not row:
        return {"csv": "", "synced_opps": [], "last_brief": {}, "brief_history": []}
    try:
        synced = json.loads(row[1] or "[]")
    except (ValueError, TypeError):
        synced = []
    try:
        brief = json.loads(row[2] or "{}")
    except (ValueError, TypeError):
        brief = {}
    try:
        hist = json.loads(row[3] or "[]")
    except (ValueError, TypeError):
        hist = []
    return {"csv": row[0] or "", "synced_opps": synced, "last_brief": brief, "brief_history": hist}


def save_stale_payload(db_path: str, tenant_id: str, kind: str, payload: str) -> None:
    tid = (tenant_id or "").strip().lower()
    k = kind or "report"
    with write(db_path) as conn:
        conn.execute(
            "INSERT INTO stale_reports (tenant_id, kind, payload, created_at) VALUES (?, ?, ?, ?)",
            (tid, k, payload, time.time()),
        )
        # Keep last 20 rows per (tenant, kind).
        conn.execute(
            """DELETE FROM stale_reports WHERE tenant_id=? AND kind=? AND id NOT IN (
                SELECT id FROM stale_reports WHERE tenant_id=? AND kind=? ORDER BY id DESC LIMIT 20
            )""",
            (tid, k, tid, k),
        )


def load_stale_payload(db_path: str, tenant_id: str, kind: str) -> str:
    tid = (tenant_id or "").strip().lower()
    with read(db_path) as conn:
        row = conn.execute(
            "SELECT payload FROM stale_reports WHERE tenant_id=? AND kind=? ORDER BY id DESC LIMIT 1",
            (tid, kind or "report"),
        ).fetchone()
    return row[0] if row else ""


def save_admin_session(db_path: str, token: str, expires_at: float) -> None:
    with write(db_path) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO admin_sessions (token, expires_at) VALUES (?, ?)",
            (token, expires_at),
        )
        conn.execute("DELETE FROM admin_sessions WHERE expires_at < ?", (time.time(),))


def pop_expired_admin_session(db_path: str, token: str) -> bool:
    """True when the token is present and unexpired (read-through)."""
    now = time.time()
    with read(db_path) as conn:
        row = conn.execute(
            "SELECT expires_at FROM admin_sessions WHERE token=?", (token,)
        ).fetchone()
    if not row:
        return False
    if row[0] < now:
        with write(db_path) as conn:
            conn.execute("DELETE FROM admin_sessions WHERE token=?", (token,))
        return False
    return True


def save_override_code(db_path: str, code: str, email: str, expires_at: float) -> None:
    with write(db_path) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO override_codes (code, email, expires_at) VALUES (?, ?, ?)",
            (code, (email or "").strip().lower(), expires_at),
        )
        conn.execute("DELETE FROM override_codes WHERE expires_at < ?", (time.time(),))


def pop_override_code(db_path: str, code: str) -> Optional[Dict[str, Any]]:
    """Return and delete a live override code, or None."""
    now = time.time()
    with write(db_path) as conn:
        row = conn.execute(
            "SELECT email, expires_at FROM override_codes WHERE code=?", (code,)
        ).fetchone()
        if not row or row[1] < now:
            if row:
                conn.execute("DELETE FROM override_codes WHERE code=?", (code,))
            return None
        conn.execute("DELETE FROM override_codes WHERE code=?", (code,))
        return {"email": row[0], "expires_at": row[1]}


def peek_override_code(db_path: str, code: str) -> Optional[Dict[str, Any]]:
    now = time.time()
    with read(db_path) as conn:
        row = conn.execute(
            "SELECT email, expires_at FROM override_codes WHERE code=?", (code,)
        ).fetchone()
    if not row or row[1] < now:
        return None
    return {"email": row[0], "expires_at": row[1]}


def save_billing_customer(db_path: str, customer_id: str, tenant_id: str) -> None:
    cid = (customer_id or "").strip()
    tid = (tenant_id or "").strip().lower()
    if not cid or not tid:
        return
    with write(db_path) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO billing_customers (customer_id, tenant_id, updated_at) VALUES (?, ?, ?)",
            (cid, tid, time.time()),
        )


def load_billing_customer(db_path: str, customer_id: str) -> str:
    cid = (customer_id or "").strip()
    if not cid:
        return ""
    with read(db_path) as conn:
        row = conn.execute(
            "SELECT tenant_id FROM billing_customers WHERE customer_id=?", (cid,)
        ).fetchone()
    return row[0] if row else ""


def load_billing_customer_for_tenant(db_path: str, tenant_id: str) -> str:
    tid = (tenant_id or "").strip().lower()
    if not tid:
        return ""
    with read(db_path) as conn:
        row = conn.execute(
            "SELECT customer_id FROM billing_customers WHERE tenant_id=? ORDER BY updated_at DESC LIMIT 1",
            (tid,),
        ).fetchone()
    return row[0] if row else ""


def remember_webhook_event(db_path: str, event_id: str, prune_days: int = 30) -> bool:
    """Insert event_id. Returns False when it was already seen (duplicate)."""
    eid = (event_id or "").strip()
    if not eid:
        return True
    now = time.time()
    cutoff = now - prune_days * 86400
    with write(db_path) as conn:
        conn.execute("DELETE FROM webhook_events WHERE received_at < ?", (cutoff,))
        cur = conn.execute(
            "INSERT OR IGNORE INTO webhook_events (event_id, received_at) VALUES (?, ?)",
            (eid, now),
        )
        return bool(cur.rowcount)


def save_oauth_pending(db_path: str, state: str, payload: Dict[str, str]) -> None:
    import json

    with write(db_path) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO oauth_pending (state, payload_json, created_at) VALUES (?, ?, ?)",
            (state, json.dumps(payload or {}), time.time()),
        )
        conn.execute(
            "DELETE FROM oauth_pending WHERE created_at < ?", (time.time() - 86400,)
        )


def pop_oauth_pending(db_path: str, state: str) -> Optional[Dict[str, str]]:
    import json

    with write(db_path) as conn:
        row = conn.execute(
            "SELECT payload_json FROM oauth_pending WHERE state=?", (state,)
        ).fetchone()
        if not row:
            return None
        conn.execute("DELETE FROM oauth_pending WHERE state=?", (state,))
    try:
        data = json.loads(row[0] or "{}")
    except (ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None
