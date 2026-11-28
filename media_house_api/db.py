"""Authentication storage and session handling for the API.

The CRM data lives in the existing ``MediaHouseStore`` (single SQLite file). This
module owns only the identity layer - ``users`` and ``sessions`` - so the two
concerns stay separable and the CRM schema stays untouched.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .config import Settings
from .security import (
    DUMMY_PASSWORD_HASH,
    expires_at,
    hash_password,
    new_token,
    now_iso,
    verify_password,
)

_AUTH_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    email TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    name TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('admin', 'operator', 'viewer')),
    company_id INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_users_email ON users(email);

CREATE TABLE IF NOT EXISTS sessions (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL,
    token TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    ip TEXT,
    user_agent TEXT
);
CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id);
CREATE INDEX IF NOT EXISTS idx_sessions_expires ON sessions(expires_at);
CREATE INDEX IF NOT EXISTS idx_sessions_token ON sessions(token);
"""


class AuthStore:
    """Lightweight store over a dedicated SQLite file for identity data."""

    def __init__(self, database: str) -> None:
        self.database = str(database)
        Path(self.database).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(self.database, check_same_thread=False)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA foreign_keys = ON")
        self.connection.executescript(_AUTH_SCHEMA)
        self.connection.commit()

    def close(self) -> None:
        self.connection.close()

    def __enter__(self) -> "AuthStore":
        return self

    def __exit__(self, exc_type: object, exc_value: object, traceback: object) -> bool:
        self.close()
        return False

    # -- user helpers ------------------------------------------------------

    def create_user(
        self,
        *,
        email: str,
        password: str,
        name: str,
        role: str = "viewer",
        company_id: int | None = None,
    ) -> dict | None:
        if role not in ("admin", "operator", "viewer"):
            raise ValueError("role must be admin, operator, or viewer")
        if self.get_user_by_email(email):
            raise ValueError(f"user {email!r} already exists")
        password_hash = hash_password(password)
        now = now_iso()
        cursor = self.connection.execute(
            """
            INSERT INTO users (email, password_hash, name, role, company_id, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (email, password_hash, name, role, company_id, now, now),
        )
        self.connection.commit()
        return self.get_user(cursor.lastrowid)

    def get_user_by_email(self, email: str) -> dict | None:
        row = self.connection.execute(
            "SELECT * FROM users WHERE email = ?", (email,)
        ).fetchone()
        return dict(row) if row is not None else None

    def get_user(self, user_id: int) -> dict | None:
        row = self.connection.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        return dict(row) if row is not None else None

    def list_users(self, company_id: int | None = None) -> list[dict]:
        """List accounts, optionally narrowed to one company.

        ``company_id=None`` lists every account, including company-less ones;
        passing an id excludes them and every other tenant.
        """
        query = "SELECT id, email, name, role, created_at FROM users"
        params: tuple[int, ...] = ()
        if company_id is not None:
            query += " WHERE company_id = ?"
            params = (company_id,)
        rows = self.connection.execute(query + " ORDER BY id", params).fetchall()
        return [dict(row) for row in rows]

    def update_user_role(self, user_id: int, role: str) -> dict | None:
        if role not in ("admin", "operator", "viewer"):
            raise ValueError("role must be admin, operator, or viewer")
        self.connection.execute(
            "UPDATE users SET role = ?, updated_at = ? WHERE id = ?",
            (role, now_iso(), user_id),
        )
        self.connection.commit()
        return self.get_user(user_id)

    # -- session helpers ---------------------------------------------------

    def create_session(self, user_id: int, ip: str = "", user_agent: str = "") -> dict | None:
        token = new_token()
        now = now_iso()
        expires = expires_at(now)
        cursor = self.connection.execute(
            """
            INSERT INTO sessions (user_id, token, created_at, expires_at, ip, user_agent)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (user_id, token, now, expires, ip, user_agent),
        )
        self.connection.commit()
        return self.get_session(cursor.lastrowid)

    def get_session(self, session_id: int) -> dict | None:
        row = self.connection.execute(
            "SELECT * FROM sessions WHERE id = ?", (session_id,)
        ).fetchone()
        return dict(row) if row is not None else None

    def get_session_by_token(self, token: str) -> dict | None:
        row = self.connection.execute(
            "SELECT * FROM sessions WHERE token = ?", (token,)
        ).fetchone()
        return dict(row) if row is not None else None

    def delete_session(self, session_id: int) -> None:
        self.connection.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
        self.connection.commit()

    def delete_sessions_for_user(self, user_id: int) -> int:
        cursor = self.connection.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
        self.connection.commit()
        return cursor.rowcount

    # -- authentication ----------------------------------------------------

    def authenticate(self, email: str, password: str) -> dict | None:
        user = self.get_user_by_email(email)
        if user is None:
            # Spend the same PBKDF2 work as a real account so response timing
            # does not tell an anonymous caller which addresses exist.
            verify_password(password, DUMMY_PASSWORD_HASH)
            return None
        if not verify_password(password, user["password_hash"]):
            return None
        session = self.create_session(user_id=user["id"])
        return {"user": dict(user), "token": session["token"], "expires_at": session["expires_at"]}
