"""Password, session, and email-verification storage (stdlib only)."""

import db as dbmod
import hashlib
import hmac
import os
import secrets
import sqlite3
import time
from pathlib import Path
from typing import Optional

PBKDF2_ITERATIONS = 600_000
LEGACY_PBKDF2_ITERATIONS = 260_000
SESSION_TTL_SECONDS = 7 * 24 * 3600
VERIFY_TTL_SECONDS = 15 * 60
VERIFY_MAX_ATTEMPTS = 5
MIN_PASSWORD_LENGTH = 12
# Failed-login lockout (real, tested). No TOTP here — see entitlement.security_flags.
FAILED_LOGIN_LIMIT = 5
FAILED_LOGIN_LOCK_SECONDS = 15 * 60


def data_dir() -> Path:
    override = os.environ.get("HANDL_DATA_DIR", "").strip()
    return Path(override) if override else (Path.home() / ".handl")


def hash_secret(value: str, salt: bytes = None, iterations: int = PBKDF2_ITERATIONS) -> str:
    """Versioned format: pbkdf2$<iterations>$<salt hex>$<digest hex>."""
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", value.encode("utf-8"), salt, iterations)
    return f"pbkdf2${iterations}${salt.hex()}${digest.hex()}"


def _parse_hash(stored: str):
    parts = stored.split("$")
    if len(parts) == 4 and parts[0] == "pbkdf2":
        return int(parts[1]), bytes.fromhex(parts[2]), parts[3]
    if len(parts) == 2:  # legacy salt$digest
        return LEGACY_PBKDF2_ITERATIONS, bytes.fromhex(parts[0]), parts[1]
    raise ValueError("bad hash")


def verify_secret(value: str, stored: str) -> bool:
    try:
        iterations, salt, digest_hex = _parse_hash(stored)
    except (ValueError, AttributeError):
        return False
    digest = hashlib.pbkdf2_hmac("sha256", value.encode("utf-8"), salt, iterations)
    return hmac.compare_digest(digest.hex(), digest_hex)


def needs_rehash(stored: str) -> bool:
    try:
        return _parse_hash(stored)[0] < PBKDF2_ITERATIONS
    except (ValueError, AttributeError):
        return False


class AuthStore:
    """SQLite-backed users, sessions, and one-shot verification codes."""

    def __init__(self, db_path: str = "") -> None:
        self.db_path = Path(db_path) if db_path else data_dir() / "handl.db"
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = dbmod.connection(self.db_path)
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS users (email TEXT PRIMARY KEY, password_hash TEXT NOT NULL, created_at REAL NOT NULL)"
        )
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS sessions (session_id TEXT PRIMARY KEY, email TEXT NOT NULL, created_at REAL NOT NULL, expires_at REAL NOT NULL)"
        )
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS verify_codes (email TEXT PRIMARY KEY, code_hash TEXT NOT NULL, expires_at REAL NOT NULL, attempts INTEGER NOT NULL DEFAULT 0)"
        )
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS login_attempts (email TEXT PRIMARY KEY, failed_count INTEGER NOT NULL DEFAULT 0, locked_until REAL NOT NULL DEFAULT 0, last_failure REAL NOT NULL DEFAULT 0)"
        )
        if not self._has_col("users", "role"):
            self._conn.execute("ALTER TABLE users ADD COLUMN role TEXT DEFAULT 'owner'")
        if not self._has_col("users", "has_password"):
            self._conn.execute("ALTER TABLE users ADD COLUMN has_password INTEGER DEFAULT 1")
        self._conn.execute(
            """CREATE TABLE IF NOT EXISTS login_methods (
                email TEXT NOT NULL,
                provider TEXT NOT NULL,
                subject TEXT NOT NULL DEFAULT '',
                linked_at REAL NOT NULL,
                PRIMARY KEY (email, provider))"""
        )
        self._conn.commit()
        dbmod.ensure_schema(str(self.db_path))

    def _has_col(self, table: str, col: str) -> bool:
        rows = self._conn.execute(f"PRAGMA table_info({table})").fetchall()
        return any(r[1] == col for r in rows)

    # ---- passwords ----

    def create_user(self, email: str, password: str) -> bool:
        """Register a user. Returns False when the email already exists."""
        if self.get_user(email) is not None:
            return False
        self._conn.execute(
            "INSERT INTO users (email, password_hash, created_at) VALUES (?, ?, ?)",
            (email, hash_secret(password), time.time()),
        )
        self._conn.commit()
        return True

    def create_user_oauth(self, email: str) -> bool:
        """Register an OAuth-only account (no usable password yet). False if exists."""
        email = (email or "").strip().lower()
        if not email or self.get_user(email) is not None:
            return False
        # Unknowable random hash: password login can never succeed until set_password.
        self._conn.execute(
            "INSERT INTO users (email, password_hash, created_at, has_password) VALUES (?, ?, ?, 0)",
            (email, hash_secret(secrets.token_urlsafe(32)), time.time()),
        )
        self._conn.commit()
        return True

    def has_password(self, email: str) -> bool:
        """True when a password sign-in is available for this account."""
        email = (email or "").strip().lower()
        if not email:
            return False
        row = self._conn.execute(
            "SELECT has_password, password_hash FROM users WHERE email = ?", (email,)
        ).fetchone()
        if not row:
            return False
        flag = row[0]
        return True if flag is None else bool(int(flag))

    def delete_user(self, email: str) -> bool:
        email = (email or "").strip().lower()
        if not email:
            return False
        existed = self.get_user(email) is not None
        self._conn.execute("DELETE FROM users WHERE email = ?", (email,))
        self._conn.execute("DELETE FROM sessions WHERE email = ?", (email,))
        self._conn.execute("DELETE FROM verify_codes WHERE email = ?", (email,))
        self._conn.execute("DELETE FROM login_methods WHERE email = ?", (email,))
        self._conn.commit()
        return existed

    def get_user(self, email: str) -> Optional[str]:
        row = self._conn.execute("SELECT password_hash FROM users WHERE email = ?", (email,)).fetchone()
        return row[0] if row else None

    # ---- roles (per login; mirrored on entitlement for billing/account labeling) ----

    def get_user_role(self, email: str) -> str:
        email = (email or "").strip().lower()
        if not email:
            return ""
        row = self._conn.execute("SELECT role FROM users WHERE email = ?", (email,)).fetchone()
        return (row[0] if row and row[0] else "") or ""

    def set_user_role(self, email: str, role: str) -> bool:
        email = (email or "").strip().lower()
        if not email:
            return False
        cur = self._conn.execute("UPDATE users SET role = ? WHERE email = ?", ((role or "").strip().lower(), email))
        self._conn.commit()
        return cur.rowcount > 0

    # ---- failed-login lockout hooks ----

    def is_locked_out(self, email: str) -> float:
        """Return remaining lockout seconds (0 when not locked)."""
        email = (email or "").strip().lower()
        if not email:
            return 0.0
        row = self._conn.execute(
            "SELECT locked_until FROM login_attempts WHERE email = ?", (email,)
        ).fetchone()
        if not row or not row[0]:
            return 0.0
        remaining = float(row[0]) - time.time()
        return remaining if remaining > 0 else 0.0

    def record_login_failure(self, email: str) -> int:
        """Count a failed password attempt; lock the account after FAILED_LOGIN_LIMIT."""
        email = (email or "").strip().lower()
        if not email:
            return 0
        row = self._conn.execute(
            "SELECT failed_count FROM login_attempts WHERE email = ?", (email,)
        ).fetchone()
        count = int(row[0] if row else 0) + 1
        locked_until = 0.0
        if count >= FAILED_LOGIN_LIMIT:
            locked_until = time.time() + FAILED_LOGIN_LOCK_SECONDS
            count = 0
        self._conn.execute(
            "INSERT INTO login_attempts (email, failed_count, locked_until, last_failure) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(email) DO UPDATE SET failed_count = excluded.failed_count, locked_until = excluded.locked_until, last_failure = excluded.last_failure",
            (email, count, locked_until, time.time()),
        )
        self._conn.commit()
        return count

    def clear_login_failures(self, email: str) -> None:
        email = (email or "").strip().lower()
        if not email:
            return
        self._conn.execute("DELETE FROM login_attempts WHERE email = ?", (email,))
        self._conn.commit()

    _TIMING_DUMMY = None

    def verify_login(self, email: str, password: str) -> bool:
        stored = self.get_user(email)
        if stored is None:
            if AuthStore._TIMING_DUMMY is None:
                AuthStore._TIMING_DUMMY = hash_secret("timing-equalizer")
            verify_secret(password, AuthStore._TIMING_DUMMY)
            return False
        ok = verify_secret(password, stored)
        if ok and needs_rehash(stored):
            self._conn.execute(
                "UPDATE users SET password_hash = ? WHERE email = ?", (hash_secret(password), email)
            )
            self._conn.commit()
        return ok

    def set_password(self, email: str, password: str, revoke_sessions: bool = True) -> None:
        """Create or replace a user's password (owner reset or self-service set)."""
        if revoke_sessions:
            self._conn.execute("DELETE FROM sessions WHERE email = ?", (email,))
        self._conn.execute(
            "INSERT OR REPLACE INTO users (email, password_hash, created_at, has_password) VALUES (?, ?, ?, 1)",
            (email, hash_secret(password), time.time()),
        )
        self._conn.commit()

    # ---- sessions ----

    def create_session(self, email: str) -> str:
        session_id = secrets.token_urlsafe(32)
        now = time.time()
        self._conn.execute(
            "INSERT INTO sessions (session_id, email, created_at, expires_at) VALUES (?, ?, ?, ?)",
            (session_id, email, now, now + SESSION_TTL_SECONDS),
        )
        self._conn.commit()
        return session_id

    def rotate_session(self, email: str) -> str:
        """HSEC-11: drop prior session ids for this account and issue a fresh one."""
        self._conn.execute("DELETE FROM sessions WHERE email = ?", (email,))
        self._conn.commit()
        return self.create_session(email)

    def get_session_email(self, session_id: str) -> str:
        row = self._conn.execute(
            "SELECT email, expires_at FROM sessions WHERE session_id = ?", (session_id,)
        ).fetchone()
        if not row:
            return ""
        email, expires_at = row
        if expires_at < time.time():
            self._conn.execute("DELETE FROM sessions WHERE session_id = ?", (session_id,))
            self._conn.commit()
            return ""
        return email

    def delete_session(self, session_id: str) -> None:
        self._conn.execute("DELETE FROM sessions WHERE session_id = ?", (session_id,))
        self._conn.commit()

    def logout_all(self, email: str) -> int:
        """Session control: revoke every session for this account. Returns how many died."""
        email = (email or "").strip().lower()
        if not email:
            return 0
        cur = self._conn.execute("DELETE FROM sessions WHERE email = ?", (email,))
        self._conn.commit()
        return int(cur.rowcount or 0)

    def count_sessions(self, email: str) -> int:
        email = (email or "").strip().lower()
        if not email:
            return 0
        now = time.time()
        self._conn.execute("DELETE FROM sessions WHERE expires_at < ?", (now,))
        self._conn.commit()
        row = self._conn.execute(
            "SELECT COUNT(*) FROM sessions WHERE email = ?", (email,)
        ).fetchone()
        return int(row[0] if row else 0)

    # ---- login methods (password + OAuth identity links) ----

    def link_login_method(self, email: str, provider: str, subject: str = "") -> None:
        email = (email or "").strip().lower()
        provider = (provider or "").strip().lower()
        if not email or not provider:
            return
        self._conn.execute(
            "INSERT OR REPLACE INTO login_methods (email, provider, subject, linked_at) VALUES (?, ?, ?, ?)",
            (email, provider, (subject or "").strip()[:255], time.time()),
        )
        self._conn.commit()

    def unlink_login_method(self, email: str, provider: str) -> bool:
        email = (email or "").strip().lower()
        provider = (provider or "").strip().lower()
        if not email or not provider:
            return False
        cur = self._conn.execute(
            "DELETE FROM login_methods WHERE email = ? AND provider = ?", (email, provider)
        )
        self._conn.commit()
        return cur.rowcount > 0

    def list_login_methods(self, email: str) -> list:
        """Password (when set) plus linked OAuth providers. Never includes secrets."""
        email = (email or "").strip().lower()
        out = []
        if self.has_password(email):
            out.append({"provider": "password", "subject": "", "linked_at": 0.0})
        if not email:
            return out
        rows = self._conn.execute(
            "SELECT provider, subject, linked_at FROM login_methods WHERE email = ? ORDER BY provider",
            (email,),
        ).fetchall()
        for row in rows:
            out.append({"provider": row[0], "subject": row[1] or "", "linked_at": float(row[2] or 0.0)})
        return out

    # ---- verification codes ----

    def issue_verify_code(self, email: str) -> str:
        """Mint a 6-digit code; the plain value is returned once for delivery."""
        code = str(secrets.randbelow(900000) + 100000)
        self._conn.execute(
            "INSERT OR REPLACE INTO verify_codes (email, code_hash, expires_at, attempts) VALUES (?, ?, ?, 0)",
            (email, hash_secret(code), time.time() + VERIFY_TTL_SECONDS),
        )
        self._conn.commit()
        return code

    def check_verify_code(self, email: str, code: str) -> bool:
        row = self._conn.execute(
            "SELECT code_hash, expires_at, attempts FROM verify_codes WHERE email = ?", (email,)
        ).fetchone()
        if not row:
            return False
        code_hash, expires_at, attempts = row
        if attempts >= VERIFY_MAX_ATTEMPTS or expires_at < time.time():
            self._conn.execute("DELETE FROM verify_codes WHERE email = ?", (email,))
            self._conn.commit()
            return False
        self._conn.execute("UPDATE verify_codes SET attempts = attempts + 1 WHERE email = ?", (email,))
        self._conn.commit()
        if verify_secret(code, code_hash):
            self._conn.execute("DELETE FROM verify_codes WHERE email = ?", (email,))
            self._conn.commit()
            return True
        return False
