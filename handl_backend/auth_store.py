"""Password, session, and email-verification storage (stdlib only)."""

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
MIN_PASSWORD_LENGTH = 8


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
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS users (email TEXT PRIMARY KEY, password_hash TEXT NOT NULL, created_at REAL NOT NULL)"
        )
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS sessions (session_id TEXT PRIMARY KEY, email TEXT NOT NULL, created_at REAL NOT NULL, expires_at REAL NOT NULL)"
        )
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS verify_codes (email TEXT PRIMARY KEY, code_hash TEXT NOT NULL, expires_at REAL NOT NULL, attempts INTEGER NOT NULL DEFAULT 0)"
        )
        self._conn.commit()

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

    def delete_user(self, email: str) -> bool:
        email = (email or "").strip().lower()
        if not email:
            return False
        existed = self.get_user(email) is not None
        self._conn.execute("DELETE FROM users WHERE email = ?", (email,))
        self._conn.execute("DELETE FROM sessions WHERE email = ?", (email,))
        self._conn.execute("DELETE FROM verify_codes WHERE email = ?", (email,))
        self._conn.commit()
        return existed

    def get_user(self, email: str) -> Optional[str]:
        row = self._conn.execute("SELECT password_hash FROM users WHERE email = ?", (email,)).fetchone()
        return row[0] if row else None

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

    def set_password(self, email: str, password: str) -> None:
        """Create or replace a user's password (owner reset path)."""
        self._conn.execute("DELETE FROM sessions WHERE email = ?", (email,))
        self._conn.execute(
            "INSERT OR REPLACE INTO users (email, password_hash, created_at) VALUES (?, ?, ?)",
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
