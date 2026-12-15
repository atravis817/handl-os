"""Multi-seat organizations: personal orgs, membership, invites, industry pack.

An org is the tenant key after Phase 4: every signed-in session resolves to
(user_email, org_id, role). Each existing user gets a personal org; invites
add members to an org up to the entitlement seat limit.
"""

from __future__ import annotations

import hashlib
import secrets
import sqlite3
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import db as dbmod
from auth_store import data_dir
from entitlement import (
    FREE_MAX_SEATS,
    DEFAULT_ROLE,
    VALID_ROLES,
    normalize_role,
)


INVITE_TTL_SECONDS = 7 * 24 * 3600
DEFAULT_PACK = "solar_residential"
DEFAULT_DIGEST_HOUR = 8


def personal_org_id(email: str) -> str:
    """Deterministic personal-org id from email (stable across migrations)."""
    raw = (email or "").strip().lower()
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return "org_" + digest[:16]


def looks_like_email(value: str) -> bool:
    v = (value or "").strip().lower()
    return "@" in v and "." in v.split("@")[-1] and " " not in v


def _hash_token(token: str) -> str:
    return hashlib.sha256((token or "").encode("utf-8")).hexdigest()


class OrgStore:
    """SQLite-backed organizations, members, invites, and industry-pack setting."""

    def __init__(self, db_path: str = "") -> None:
        self.db_path = Path(db_path) if db_path else data_dir() / "handl.db"
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = dbmod.connection(self.db_path)
        self._ensure_tables()

    def _ensure_tables(self) -> None:
        self._conn.execute(
            """CREATE TABLE IF NOT EXISTS organizations (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                industry_pack TEXT DEFAULT 'solar_residential',
                created_at REAL NOT NULL
            )"""
        )
        dbmod.ensure_column(self._conn, "organizations", "digest_hour", f"INTEGER DEFAULT {DEFAULT_DIGEST_HOUR}")
        self._conn.execute(
            """CREATE TABLE IF NOT EXISTS org_members (
                org_id TEXT NOT NULL,
                user_email TEXT NOT NULL,
                role TEXT DEFAULT 'rep',
                invited_by TEXT DEFAULT '',
                joined_at REAL NOT NULL,
                PRIMARY KEY (org_id, user_email)
            )"""
        )
        self._conn.execute(
            """CREATE TABLE IF NOT EXISTS org_invites (
                token_hash TEXT PRIMARY KEY,
                org_id TEXT NOT NULL,
                email TEXT NOT NULL,
                role TEXT DEFAULT 'rep',
                expires_at REAL NOT NULL
            )"""
        )
        self._conn.commit()

    # ---- orgs ----

    def ensure_personal_org(self, email: str, name: str = "") -> str:
        """Create the user's personal org and owner membership if missing. Returns org_id."""
        email = (email or "").strip().lower()
        if not email:
            return ""
        org_id = personal_org_id(email)
        now = time.time()
        row = self._conn.execute("SELECT id FROM organizations WHERE id=?", (org_id,)).fetchone()
        if not row:
            display = (name or "").strip() or email.split("@")[0]
            self._conn.execute(
                "INSERT INTO organizations (id, name, industry_pack, created_at) VALUES (?, ?, ?, ?)",
                (org_id, display, DEFAULT_PACK, now),
            )
        self._conn.execute(
            "INSERT OR IGNORE INTO org_members (org_id, user_email, role, invited_by, joined_at) VALUES (?, ?, ?, ?, ?)",
            (org_id, email, "owner", "", now),
        )
        self._conn.commit()
        return org_id

    def org_for_user(self, email: str) -> str:
        """Primary org for this user: prefers a multi-member (team) org over a personal one."""
        email = (email or "").strip().lower()
        if not email:
            return ""
        rows = self._conn.execute(
            "SELECT org_id FROM org_members WHERE user_email=? ORDER BY joined_at ASC, org_id ASC",
            (email,),
        ).fetchall()
        orgs = [r[0] for r in rows if r and r[0]]
        if not orgs:
            return ""
        # Team workspace wins: an org with other members is the active workspace.
        for org_id in orgs:
            if self.seat_count(org_id) > 1:
                return org_id
        return orgs[0]

    def orgs_for_user(self, email: str) -> List[str]:
        email = (email or "").strip().lower()
        rows = self._conn.execute(
            "SELECT org_id FROM org_members WHERE user_email=? ORDER BY joined_at ASC, org_id ASC",
            (email,),
        ).fetchall()
        return [r[0] for r in rows]

    def resolve_tenant(self, key: str, ensure: bool = False) -> str:
        """Map an email-like tenant key to its org_id; pass org_ids through unchanged.

        With ensure=True, create the personal org and promote any leftover
        email-keyed tenant rows so admin APIs that still pass emails work.
        """
        tid = (key or "").strip().lower()
        if not tid:
            return ""
        if not looks_like_email(tid):
            return tid
        org = self.org_for_user(tid)
        if org:
            return org
        if ensure:
            org = self.ensure_personal_org(tid)
            self.promote_email_tenant(tid, org)
            return org
        return tid

    def promote_email_tenant(self, email: str, org_id: str = "") -> int:
        """Rewrite leftover tenant_id=email rows to org_id. Returns rows rewritten."""
        email = (email or "").strip().lower()
        if not looks_like_email(email):
            return 0
        org_id = (org_id or "").strip() or self.ensure_personal_org(email)
        if not org_id:
            return 0
        rewritten = 0
        tables = []
        for row in self._conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall():
            table = row[0]
            cols = [c[1] for c in self._conn.execute(f"PRAGMA table_info({table})").fetchall()]
            if "tenant_id" in cols:
                tables.append(table)
        for table in tables:
            cur = self._conn.execute(
                f"UPDATE {table} SET tenant_id = ? WHERE lower(trim(tenant_id)) = ?",
                (org_id, email),
            )
            rewritten += int(cur.rowcount or 0)
        self._conn.commit()
        return rewritten

    def email_for_org(self, org_id: str) -> str:
        """Primary owner email for an org (display / checkout identity)."""
        org_id = (org_id or "").strip()
        if not org_id:
            return ""
        row = self._conn.execute(
            "SELECT user_email FROM org_members WHERE org_id=? AND role='owner' ORDER BY joined_at ASC LIMIT 1",
            (org_id,),
        ).fetchone()
        if row:
            return (row[0] or "").strip().lower()
        row = self._conn.execute(
            "SELECT user_email FROM org_members WHERE org_id=? ORDER BY joined_at ASC LIMIT 1",
            (org_id,),
        ).fetchone()
        return (row[0] if row else "").strip().lower()

    def get_org(self, org_id: str) -> Optional[Dict[str, Any]]:
        org_id = (org_id or "").strip()
        row = self._conn.execute(
            "SELECT id, name, industry_pack, created_at FROM organizations WHERE id=?",
            (org_id,),
        ).fetchone()
        if not row:
            return None
        return {
            "id": row[0],
            "name": row[1],
            "industry_pack": row[2] or DEFAULT_PACK,
            "created_at": row[3],
            "member_count": self.seat_count(org_id),
        }

    # ---- industry pack (owner-gated at the API layer) ----

    def get_industry_pack(self, org_id: str) -> str:
        org_id = (org_id or "").strip()
        if not org_id:
            return DEFAULT_PACK
        row = self._conn.execute(
            "SELECT industry_pack FROM organizations WHERE id=?", (org_id,)
        ).fetchone()
        return (row[0] if row and row[0] else DEFAULT_PACK) or DEFAULT_PACK

    def set_industry_pack(self, org_id: str, pack: str, actor: str = "") -> Dict[str, Any]:
        """Persist the org's industry pack. Caller enforces owner role + audit."""
        from industry_packs import normalize_pack

        org_id = (org_id or "").strip()
        if not org_id:
            raise ValueError("org_id_required")
        resolved = normalize_pack(pack)
        row = self._conn.execute("SELECT id FROM organizations WHERE id=?", (org_id,)).fetchone()
        if not row:
            raise ValueError("org_not_found")
        self._conn.execute(
            "UPDATE organizations SET industry_pack=? WHERE id=?",
            (resolved, org_id),
        )
        self._conn.commit()
        return {"org_id": org_id, "industry_pack": resolved, "actor": (actor or "").strip().lower()}

    def get_digest_hour(self, org_id: str) -> int:
        """Local-ish hour (0-23, UTC in the scheduler) when the daily digest email fires."""
        org_id = (org_id or "").strip()
        if not org_id:
            return DEFAULT_DIGEST_HOUR
        row = self._conn.execute(
            "SELECT digest_hour FROM organizations WHERE id=?", (org_id,)
        ).fetchone()
        try:
            hour = int(row[0]) if row and row[0] is not None else DEFAULT_DIGEST_HOUR
        except (TypeError, ValueError):
            return DEFAULT_DIGEST_HOUR
        return hour if 0 <= hour <= 23 else DEFAULT_DIGEST_HOUR

    def set_digest_hour(self, org_id: str, hour: int) -> Dict[str, Any]:
        """Persist the org's daily digest hour. Caller enforces owner role + audit."""
        org_id = (org_id or "").strip()
        if not org_id:
            raise ValueError("org_id_required")
        try:
            h = int(hour)
        except (TypeError, ValueError):
            raise ValueError("invalid_digest_hour")
        if h < 0 or h > 23:
            raise ValueError("invalid_digest_hour")
        row = self._conn.execute("SELECT id FROM organizations WHERE id=?", (org_id,)).fetchone()
        if not row:
            raise ValueError("org_not_found")
        self._conn.execute(
            "UPDATE organizations SET digest_hour=? WHERE id=?", (h, org_id)
        )
        self._conn.commit()
        return {"org_id": org_id, "digest_hour": h}

    def list_orgs(self) -> List[Dict[str, Any]]:
        """All orgs with their digest hour — the scheduler's tenant roster."""
        rows = self._conn.execute(
            "SELECT id, name, industry_pack, created_at, digest_hour FROM organizations ORDER BY created_at, id"
        ).fetchall()
        out: List[Dict[str, Any]] = []
        for row in rows:
            try:
                hour = int(row[4]) if row[4] is not None else DEFAULT_DIGEST_HOUR
            except (TypeError, ValueError):
                hour = DEFAULT_DIGEST_HOUR
            if hour < 0 or hour > 23:
                hour = DEFAULT_DIGEST_HOUR
            out.append({
                "id": row[0],
                "name": row[1] or "",
                "industry_pack": row[2] or DEFAULT_PACK,
                "created_at": row[3],
                "digest_hour": hour,
            })
        return out

    # ---- members / roles ----

    def members(self, org_id: str) -> List[Dict[str, Any]]:
        org_id = (org_id or "").strip()
        rows = self._conn.execute(
            "SELECT user_email, role, invited_by, joined_at FROM org_members WHERE org_id=? ORDER BY joined_at ASC",
            (org_id,),
        ).fetchall()
        return [
            {
                "user_email": (r[0] or "").strip().lower(),
                "role": normalize_role(r[1]),
                "invited_by": (r[2] or "").strip().lower(),
                "joined_at": r[3],
            }
            for r in rows
        ]

    def seat_count(self, org_id: str) -> int:
        org_id = (org_id or "").strip()
        if not org_id:
            return 0
        row = self._conn.execute(
            "SELECT count(*) FROM org_members WHERE org_id=?", (org_id,)
        ).fetchone()
        return int(row[0] if row else 0)

    def member_role(self, org_id: str, email: str) -> str:
        org_id = (org_id or "").strip()
        email = (email or "").strip().lower()
        if not org_id or not email:
            return ""
        row = self._conn.execute(
            "SELECT role FROM org_members WHERE org_id=? AND user_email=?",
            (org_id, email),
        ).fetchone()
        return normalize_role(row[0]) if row and row[0] else ""

    def set_member_role(self, org_id: str, email: str, role: str, actor: str = "") -> str:
        """Set a member's role. Blocks last-owner demotion. Returns the saved role."""
        org_id = (org_id or "").strip()
        email = (email or "").strip().lower()
        role = normalize_role(role)
        if role not in VALID_ROLES:
            raise ValueError("invalid_role")
        if not self._conn.execute(
            "SELECT 1 FROM org_members WHERE org_id=? AND user_email=?", (org_id, email)
        ).fetchone():
            raise ValueError("not_a_member")
        current = self.member_role(org_id, email)
        if current == "owner" and role != "owner":
            owners = self._owner_count(org_id)
            if owners <= 1:
                raise PermissionError("last_owner_cannot_demote")
        self._conn.execute(
            "UPDATE org_members SET role=? WHERE org_id=? AND user_email=?",
            (role, org_id, email),
        )
        self._conn.commit()
        return role

    def _owner_count(self, org_id: str) -> int:
        row = self._conn.execute(
            "SELECT count(*) FROM org_members WHERE org_id=? AND role='owner'",
            (org_id,),
        ).fetchone()
        return int(row[0] if row else 0)

    def add_member(
        self,
        org_id: str,
        email: str,
        role: str = "rep",
        invited_by: str = "",
    ) -> Dict[str, Any]:
        """Insert or update membership. Does not enforce seats (caller does)."""
        org_id = (org_id or "").strip()
        email = (email or "").strip().lower()
        role = normalize_role(role)
        if not org_id or not email:
            raise ValueError("org_and_email_required")
        if role not in VALID_ROLES:
            raise ValueError("invalid_role")
        now = time.time()
        self._conn.execute(
            """INSERT INTO org_members (org_id, user_email, role, invited_by, joined_at)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(org_id, user_email) DO UPDATE SET role=excluded.role""",
            (org_id, email, role, (invited_by or "").strip().lower(), now),
        )
        self._conn.commit()
        return {"org_id": org_id, "user_email": email, "role": role}

    # ---- seats vs entitlement tier ----

    def seat_limit(self, plan: str, seats: int) -> int:
        """Allowed seats for a plan. Free tier is capped at FREE_MAX_SEATS."""
        plan = (plan or "").lower()
        try:
            n = int(seats or 1)
        except (TypeError, ValueError):
            n = 1
        n = max(1, n)
        if plan == "free":
            return max(1, min(FREE_MAX_SEATS, n))
        return n

    def has_open_seat(self, org_id: str, plan: str, seats: int) -> bool:
        return self.seat_count(org_id) < self.seat_limit(plan, seats)

    # ---- invites (verification-code style token) ----

    def create_invite(
        self,
        org_id: str,
        email: str,
        role: str = "rep",
        invited_by: str = "",
        ttl_seconds: int = INVITE_TTL_SECONDS,
    ) -> Dict[str, Any]:
        """Mint a one-shot invite token. Plain token returned once for the link."""
        org_id = (org_id or "").strip()
        email = (email or "").strip().lower()
        role = normalize_role(role)
        if not org_id or not email:
            raise ValueError("org_and_email_required")
        if not looks_like_email(email):
            raise ValueError("invalid_email")
        if role not in VALID_ROLES:
            raise ValueError("invalid_role")
        if not self._conn.execute("SELECT 1 FROM organizations WHERE id=?", (org_id,)).fetchone():
            raise ValueError("org_not_found")
        if self.member_role(org_id, email):
            raise ValueError("already_a_member")
        token = secrets.token_urlsafe(24)
        expires_at = time.time() + max(60, int(ttl_seconds))
        self._conn.execute(
            "INSERT OR REPLACE INTO org_invites (token_hash, org_id, email, role, expires_at) VALUES (?, ?, ?, ?, ?)",
            (_hash_token(token), org_id, email, role, expires_at),
        )
        self._conn.commit()
        return {
            "token": token,
            "org_id": org_id,
            "email": email,
            "role": role,
            "expires_at": expires_at,
            "invited_by": (invited_by or "").strip().lower(),
        }

    def peek_invite(self, token: str) -> Optional[Dict[str, Any]]:
        token = (token or "").strip()
        if not token:
            return None
        row = self._conn.execute(
            "SELECT org_id, email, role, expires_at FROM org_invites WHERE token_hash=?",
            (_hash_token(token),),
        ).fetchone()
        if not row:
            return None
        if float(row[3] or 0) < time.time():
            self._conn.execute(
                "DELETE FROM org_invites WHERE token_hash=?", (_hash_token(token),)
            )
            self._conn.commit()
            return None
        return {
            "org_id": row[0],
            "email": (row[1] or "").strip().lower(),
            "role": normalize_role(row[2]),
            "expires_at": row[3],
        }

    def accept_invite(self, token: str, user_email: str, plan: str = "pro", seats: int = 1) -> Dict[str, Any]:
        """Consume the invite and join the org. Seat limit is enforced here."""
        user_email = (user_email or "").strip().lower()
        invite = self.peek_invite(token)
        if not invite:
            raise ValueError("invalid_or_expired_invite")
        if invite["email"] != user_email:
            raise PermissionError("invite_email_mismatch")
        org_id = invite["org_id"]
        if self.member_role(org_id, user_email):
            self._conn.execute(
                "DELETE FROM org_invites WHERE token_hash=?", (_hash_token((token or "").strip()),)
            )
            self._conn.commit()
            return {
                "org_id": org_id,
                "user_email": user_email,
                "role": self.member_role(org_id, user_email),
                "already_member": True,
            }
        if not self.has_open_seat(org_id, plan, seats):
            raise PermissionError("seat_limit_reached")
        self.add_member(org_id, user_email, role=invite["role"], invited_by="")
        self._conn.execute(
            "DELETE FROM org_invites WHERE token_hash=?", (_hash_token((token or "").strip()),)
        )
        self._conn.commit()
        return {
            "org_id": org_id,
            "user_email": user_email,
            "role": invite["role"],
            "already_member": False,
        }

    def invites_for_org(self, org_id: str) -> List[Dict[str, Any]]:
        org_id = (org_id or "").strip()
        now = time.time()
        rows = self._conn.execute(
            "SELECT email, role, expires_at FROM org_invites WHERE org_id=? AND expires_at > ? ORDER BY expires_at ASC",
            (org_id, now),
        ).fetchall()
        return [
            {"email": (r[0] or "").strip().lower(), "role": normalize_role(r[1]), "expires_at": r[2]}
            for r in rows
        ]


def migrate_email_tenants_to_orgs(conn: sqlite3.Connection) -> Dict[str, Any]:
    """Rewrite tenant_id=email rows to personal org ids. Idempotent.

    Creates a personal org for every distinct email-like tenant and every user,
    then updates every table with a tenant_id column. One transaction; caller
    takes the backup first.
    """
    summary = {"orgs_created": 0, "rows_rewritten": 0, "tables_touched": [], "backup": ""}

    # Org tables may be missing when the rewrite runs standalone (tests).
    conn.execute(
        """CREATE TABLE IF NOT EXISTS organizations (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            industry_pack TEXT DEFAULT 'solar_residential',
            created_at REAL NOT NULL
        )"""
    )
    dbmod.ensure_column(conn, "organizations", "digest_hour", f"INTEGER DEFAULT {DEFAULT_DIGEST_HOUR}")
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

    # Collect candidate emails from users + every tenant_id that looks like an email.
    emails = set()
    try:
        for row in conn.execute("SELECT email FROM users").fetchall():
            e = (row[0] or "").strip().lower()
            if e:
                emails.add(e)
    except sqlite3.Error:
        pass

    tables_with_tenant = []
    for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
    ).fetchall():
        table = row[0]
        cols = [c[1] for c in conn.execute(f"PRAGMA table_info({table})").fetchall()]
        if "tenant_id" in cols:
            tables_with_tenant.append(table)
            try:
                for trow in conn.execute(f"SELECT DISTINCT tenant_id FROM {table}").fetchall():
                    tid = (trow[0] or "").strip().lower()
                    if looks_like_email(tid):
                        emails.add(tid)
            except sqlite3.Error:
                pass

    # Also scan org_members / organizations leftovers (idempotent re-run).
    for e in list(emails):
        if not looks_like_email(e):
            emails.discard(e)

    mapping: Dict[str, str] = {}
    for email in sorted(emails):
        org_id = personal_org_id(email)
        mapping[email] = org_id
        exists = conn.execute(
            "SELECT 1 FROM organizations WHERE id=?", (org_id,)
        ).fetchone()
        if not exists:
            display = email.split("@")[0]
            conn.execute(
                "INSERT INTO organizations (id, name, industry_pack, created_at) VALUES (?, ?, ?, ?)",
                (org_id, display, DEFAULT_PACK, time.time()),
            )
            summary["orgs_created"] += 1
        conn.execute(
            "INSERT OR IGNORE INTO org_members (org_id, user_email, role, invited_by, joined_at) VALUES (?, ?, 'owner', '', ?)",
            (org_id, email, time.time()),
        )

    # Rewrite tenant_id = email -> org_id across every table that has the column.
    for table in tables_with_tenant:
        touched = 0
        for email, org_id in mapping.items():
            cur = conn.execute(
                f"UPDATE {table} SET tenant_id = ? WHERE lower(trim(tenant_id)) = ?",
                (org_id, email),
            )
            touched += int(cur.rowcount or 0)
        if touched:
            summary["tables_touched"].append(table)
            summary["rows_rewritten"] += touched

    return summary
