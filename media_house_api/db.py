"""Authentication storage and session handling for the API.

The CRM data lives in the existing ``MediaHouseStore`` (single SQLite file). This
module owns only the identity layer - ``users`` and ``sessions`` - so the two
concerns stay separable and the CRM schema stays untouched.
"""

from __future__ import annotations

import functools
import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from media_house.permissions import ensure_owner_only
from media_house.probe import WriteProbe, probe_write
from media_house.sqlite_tuning import configure_connection

from .config import Settings
from .security import (
    DUMMY_PASSWORD_HASH,
    INVITATION_TTL_DAYS,
    SESSION_TOUCH_SECONDS,
    PASSWORD_RESET_TTL_DAYS,
    canonical_email,
    expires_at,
    hash_password,
    idle_cutoff,
    hash_token,
    new_token,
    now_iso,
    verify_password,
)

def _serialized(method):
    """Run one store call under the shared-connection lock.

    Every thread uses the same SQLite connection, and FastAPI runs sync
    endpoints in a worker pool. Concurrent reads interleave cursors and fail
    with ``InterfaceError`` or hand one request another's row, so reads take
    the same re-entrant lock the writes already use.
    """

    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._write_lock:
            return method(self, *args, **kwargs)

    return wrapper


_AUTH_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    email TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    name TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('admin', 'operator', 'viewer')),
    company_id INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    -- NULL while the account may sign in; the timestamp of the last
    -- deactivation otherwise. Kept as a timestamp so the audit trail can say
    -- when access was withdrawn.
    deactivated_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_users_email ON users(email);
CREATE INDEX IF NOT EXISTS idx_users_company ON users(company_id, id);

CREATE TABLE IF NOT EXISTS sessions (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL,
    -- SHA-256 digest of the bearer token, never the token itself.
    token TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    -- Last authenticated request; NULL on rows written before idle tracking.
    last_seen_at TEXT,
    expires_at TEXT NOT NULL,
    ip TEXT,
    user_agent TEXT
);
CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id);
CREATE INDEX IF NOT EXISTS idx_sessions_expires ON sessions(expires_at);
CREATE INDEX IF NOT EXISTS idx_sessions_token ON sessions(token);
CREATE INDEX IF NOT EXISTS idx_sessions_live ON sessions(expires_at, last_seen_at, id);

CREATE TABLE IF NOT EXISTS invitations (
    id INTEGER PRIMARY KEY,
    token_hash TEXT UNIQUE,
    email TEXT NOT NULL,
    name TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('operator', 'viewer')),
    company_id INTEGER NOT NULL,
    created_by INTEGER,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    accepted_at TEXT,
    accepted_user_id INTEGER,
    revoked_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_invitations_company ON invitations(company_id);

CREATE TABLE IF NOT EXISTS password_resets (
    id INTEGER PRIMARY KEY,
    token_hash TEXT UNIQUE,
    user_id INTEGER NOT NULL,
    created_by INTEGER,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    used_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_password_resets_user ON password_resets(user_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_password_resets_pending
    ON password_resets(user_id)
    WHERE used_at IS NULL;

-- Security-critical audit rows written in the same transaction as the change
-- they describe. Unlike the CRM audit feed (a different file), a failure here
-- rolls the change back, so a privileged action cannot go unrecorded.
CREATE TABLE IF NOT EXISTS auth_audit (
    id INTEGER PRIMARY KEY,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    object_type TEXT NOT NULL,
    object_id INTEGER,
    -- Indexed copy of metadata.company_id, so a scoped admin's page is a
    -- bounded index search rather than a full-ledger JSON scan.
    company_id INTEGER,
    metadata TEXT NOT NULL,
    occurred_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_auth_audit_action
    ON auth_audit(action, occurred_at);
CREATE INDEX IF NOT EXISTS idx_auth_audit_object
    ON auth_audit(object_type, object_id, id);
CREATE INDEX IF NOT EXISTS idx_auth_audit_time
    ON auth_audit(occurred_at, id);
-- Audit rows are append-only. Retention still works: DELETE is deliberately
-- allowed so an explicit prune path can remove old rows.
CREATE TRIGGER IF NOT EXISTS auth_audit_no_update
BEFORE UPDATE ON auth_audit
BEGIN
    SELECT RAISE(ABORT, 'auth_audit rows are immutable');
END;
"""

_PENDING_INVITATION_INDEX = """
CREATE UNIQUE INDEX IF NOT EXISTS idx_invitations_pending
    ON invitations(company_id, email COLLATE NOCASE)
    WHERE accepted_at IS NULL AND revoked_at IS NULL
"""

# The table-level UNIQUE on users.email is case-sensitive, so two spellings of
# one address could become two accounts. Normalization runs before this index
# is created; the index then keeps every future write case-insensitive.
_USERS_EMAIL_NOCASE_INDEX = """
CREATE UNIQUE INDEX IF NOT EXISTS idx_users_email_nocase
    ON users(email COLLATE NOCASE)
"""


class _InvitationConsumed(Exception):
    """Another request accepted or revoked the invitation first."""


class LastAdminError(Exception):
    """The change would leave a scope without an active administrator.

    Raised by ``update_user_role()`` and ``set_user_active()`` when the target
    is the only active administrator of its company (or of the company-less
    install scope), so a tenant cannot be left with nobody able to manage it.
    """


# Shared by role demotion and deactivation: the row may be written only when it
# is not an active administrator, or when its scope keeps another one. The
# count is evaluated by the same statement as the write, so two concurrent
# removals of a scope's final two administrators cannot both pass.
_KEEP_ACTIVE_ADMIN_SQL = """(
    role != 'admin'
    OR deactivated_at IS NOT NULL
    OR (
        SELECT COUNT(*) FROM users AS peer
         WHERE peer.company_id IS users.company_id
           AND peer.role = 'admin'
           AND peer.deactivated_at IS NULL
    ) > 1
)"""


class AuthStore:
    """Lightweight store over a dedicated SQLite file for identity data.

    One connection is shared by every request thread, so every write is
    serialized by ``_write_lock``. A write also owns the lock through its
    ``commit()``, which matters because the default sqlite3 isolation mode
    starts a deferred transaction on the first ``INSERT``/``UPDATE``.
    """

    def __init__(self, database: str) -> None:
        self._write_lock = threading.RLock()
        self.database = str(database)
        Path(self.database).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)
        # Password hashes and live sessions live here, so the file is never
        # group- or world-readable, even briefly while being created.
        ensure_owner_only(self.database)
        self.connection = sqlite3.connect(self.database, check_same_thread=False)
        self.connection.row_factory = sqlite3.Row
        try:
            # Sessions and account rows are written by the API while the job
            # worker reads them, so both wait rather than fail on contention.
            configure_connection(self.connection, database=self.database)
            with self._write_lock:
                self.connection.execute("PRAGMA foreign_keys = ON")
                self.connection.executescript(_AUTH_SCHEMA)
                self.connection.commit()
                self._ensure_auth_audit_company_column()
                self._migrate_session_tokens()
                self._ensure_session_last_seen_column()
                self._ensure_pending_invitation_index()
                self._ensure_user_deactivation_column()
                self._migrate_user_emails()
                self._purge_expired_rows()
        except Exception:
            # A refused migration leaves the file for the operator to fix; do
            # not also leak the open handle and its file lock.
            self.connection.close()
            raise

    def _ensure_auth_audit_company_column(self) -> None:
        """Add the indexed tenant column and backfill it from legacy metadata.

        The immutable rows stay unchanged: only the new derived column is
        populated, using the `company_id` already present in each row's JSON.
        """
        columns = {
            row["name"]
            for row in self.connection.execute("PRAGMA table_info(auth_audit)").fetchall()
        }
        with self._writing(), self.connection:
            if "company_id" not in columns:
                # The new column is derived only once. Drop the immutability
                # trigger for that backfill and restore it immediately, so no
                # historical metadata is ever changed.
                self.connection.execute("DROP TRIGGER IF EXISTS auth_audit_no_update")
                self.connection.execute(
                    "ALTER TABLE auth_audit ADD COLUMN company_id INTEGER"
                )
                self.connection.execute(
                    "UPDATE auth_audit SET company_id = "
                    "json_extract(metadata, '$.company_id')"
                )
                self.connection.execute(
                    "CREATE TRIGGER auth_audit_no_update BEFORE UPDATE ON auth_audit "
                    "BEGIN SELECT RAISE(ABORT, 'auth_audit rows are immutable'); END"
                )
            # Fresh databases already have the column from _AUTH_SCHEMA; legacy
            # ones have just been migrated. Create the index in both cases.
            self.connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_auth_audit_company "
                "ON auth_audit(company_id, id)"
            )

    def _migrate_session_tokens(self) -> None:
        """Replace any raw session tokens with their SHA-256 digests.

        Earlier builds stored the bearer token in ``sessions.token``. The
        migration runs once per file, guarded by ``PRAGMA user_version`` so a
        digest can never be hashed twice, and keeps the tokens usable: clients
        still present the raw value and lookups hash it before comparing.
        """
        if self.connection.execute("PRAGMA user_version").fetchone()[0] >= 1:
            return
        with self._writing(), self.connection:
            for row in self.connection.execute("SELECT id, token FROM sessions").fetchall():
                self.connection.execute(
                    "UPDATE sessions SET token = ? WHERE id = ?",
                    (hash_token(row["token"]), row["id"]),
                )
            self.connection.execute("PRAGMA user_version = 1")

    def _ensure_session_last_seen_column(self) -> None:
        """Add ``sessions.last_seen_at`` and backfill it from ``created_at``.

        A session written before idle tracking started from its creation time,
        so an old but still valid token cannot escape the new idle window.
        """
        columns = {
            row["name"]
            for row in self.connection.execute("PRAGMA table_info(sessions)").fetchall()
        }
        if "last_seen_at" in columns:
            return
        with self._writing(), self.connection:
            self.connection.execute(
                "ALTER TABLE sessions ADD COLUMN last_seen_at TEXT"
            )
            self.connection.execute(
                "UPDATE sessions SET last_seen_at = created_at "
                "WHERE last_seen_at IS NULL"
            )

    def _ensure_user_deactivation_column(self) -> None:
        """Add ``users.deactivated_at`` to auth files created before it existed."""
        columns = {
            row["name"]
            for row in self.connection.execute("PRAGMA table_info(users)").fetchall()
        }
        if "deactivated_at" in columns:
            return
        with self._writing(), self.connection:
            self.connection.execute("ALTER TABLE users ADD COLUMN deactivated_at TEXT")

    def _purge_expired_rows(self) -> None:
        """Delete expired or idle sessions, invitations and password-resets.

        A session is swept when its absolute expiry or its idle window has
        passed, matching ``get_current_user`` and the listing/revocation
        queries. Other row kinds still use expiry alone: a
        revoked-but-unexpired invitation or a used-but-unexpired reset request
        stays until its window closes. The sweep runs on every open and is
        idempotent. Audit rows live in the auth database and are not touched,
        so the trail of what happened survives the cleanup.
        """
        now = now_iso()
        with self._writing(), self.connection:
            self.connection.execute(
                "DELETE FROM sessions WHERE expires_at <= ? OR last_seen_at <= ?",
                (now, idle_cutoff(now)),
            )
            self.connection.execute(
                "DELETE FROM invitations WHERE expires_at <= ?", (now,)
            )
            self.connection.execute(
                "DELETE FROM password_resets WHERE expires_at <= ?", (now,)
            )

    def _migrate_user_emails(self) -> None:
        """Canonicalize stored addresses and enforce case-insensitive uniqueness.

        Auth files written before canonicalization can hold the same address
        with different casing. Rows are rewritten to their canonical form; if
        two rows collapse onto one address the migration refuses to guess which
        account to keep and raises before changing anything, because merging or
        dropping an account is an operator decision. The migration is
        idempotent and runs on every startup.
        """
        updates: list[tuple[str, int]] = []
        owners: dict[str, int] = {}
        for row in self.connection.execute("SELECT id, email FROM users ORDER BY id"):
            canonical = canonical_email(row["email"])
            owner = owners.setdefault(canonical, row["id"])
            if owner != row["id"]:
                raise ValueError(
                    "cannot canonicalize user emails: "
                    f"{canonical!r} is used by ids {owner} and {row['id']}. Change "
                    "or remove the duplicate account(s) and restart; no rows were "
                    "modified."
                )
            if canonical != row["email"]:
                updates.append((canonical, row["id"]))

        with self._writing(), self.connection:
            self.connection.executemany(
                "UPDATE users SET email = ? WHERE id = ?", updates
            )
            self.connection.execute(_USERS_EMAIL_NOCASE_INDEX)

    def _ensure_pending_invitation_index(self) -> None:
        """Create the one-pending-invite index, deduplicating legacy rows.

        The index allows one pending invitation per company and address, with
        the address compared case-insensitively. Auth files written before that
        constraint existed can hold several pending invitations for one
        address, including spellings that differ only by case, and their stored
        addresses may not be canonical. The migration rewrites every address to
        its canonical form, keeps the newest pending row per company and
        address (the link an operator is most likely to have) and revokes the
        rest, which clears their tokens. It runs on every startup and is
        idempotent.
        """
        existing = self.connection.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'index' "
            "AND name = 'idx_invitations_pending'"
        ).fetchone()
        with self._writing(), self.connection:
            if existing is not None and "COLLATE NOCASE" not in (existing["sql"] or ""):
                # The older index compared addresses case-sensitively, so it
                # must go before normalization can collide with it.
                self.connection.execute("DROP INDEX idx_invitations_pending")
            updates: list[tuple[str, int]] = []
            for row in self.connection.execute("SELECT id, email FROM invitations"):
                canonical = canonical_email(row["email"])
                if canonical != row["email"]:
                    updates.append((canonical, row["id"]))
            self.connection.executemany(
                "UPDATE invitations SET email = ? WHERE id = ?", updates
            )
            self.connection.execute(
                """
                UPDATE invitations
                   SET revoked_at = ?, token_hash = NULL
                 WHERE accepted_at IS NULL AND revoked_at IS NULL
                   AND id NOT IN (
                       SELECT MAX(id) FROM invitations
                        WHERE accepted_at IS NULL AND revoked_at IS NULL
                        GROUP BY company_id, email
                   )
                """,
                (now_iso(),),
            )
            self.connection.execute(_PENDING_INVITATION_INDEX)

    @contextmanager
    def _writing(self) -> Iterator[None]:
        """Hold the write lock for a statement and its commit."""
        with self._write_lock:
            yield

    def _record_audit(self, audit: dict | None) -> None:
        """Insert one fail-closed audit row on the open transaction.

        The mutation methods call this inside the transaction that applies
        their change, so the row and the change commit or roll back together.
        The CRM feed mirror is written separately and stays best-effort.
        """
        if audit is None:
            return
        metadata = audit["metadata"]
        self.connection.execute(
            "INSERT INTO auth_audit "
            "(actor, action, object_type, object_id, company_id, metadata, occurred_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                audit["actor"],
                audit["action"],
                audit["object_type"],
                audit["object_id"],
                metadata.get("company_id"),
                json.dumps(metadata, sort_keys=True, separators=(",", ":")),
                now_iso(),
            ),
        )

    @_serialized
    def list_audit(
        self,
        *,
        action: str | None = None,
        occurred_from: str | None = None,
        occurred_to: str | None = None,
        company_id: int | None = None,
        after: int | None = None,
        limit: int,
    ) -> list[dict]:
        """Read append-only auth audit rows, newest first.

        No raw or hashed token is stored in this table, so the rows are safe
        to expose to a scoped administrator for its own tenant. Tenant scope
        uses the indexed `company_id` column, not a JSON metadata scan.
        """
        query = (
            "SELECT id, actor, action, object_type, object_id, metadata, occurred_at "
            "FROM auth_audit WHERE 1 = 1"
        )
        params: list[Any] = []
        if action is not None:
            query += " AND action = ?"
            params.append(action)
        if company_id is not None:
            # Scoped admins see only rows tagged with their company; company-
            # less install rows remain visible to the install-wide admin.
            query += " AND company_id = ?"
            params.append(company_id)
        if occurred_from is not None:
            query += " AND occurred_at >= ?"
            params.append(occurred_from)
        if occurred_to is not None:
            query += " AND occurred_at <= ?"
            params.append(occurred_to)
        if after is not None:
            query += " AND id < ?"
            params.append(after)
        query += " ORDER BY id DESC LIMIT ?"
        params.append(limit)
        return [dict(row) for row in self.connection.execute(query, params).fetchall()]

    def prune_audit(self, *, before: str) -> int:
        """Delete audit rows older than ``before``; the explicit retention path.

        UPDATE is blocked by a trigger, but DELETE is deliberately allowed so
        this helper can bound growth. It runs under the write lock and returns
        the number of rows removed. Callers must supply a cutoff; there is no
        implicit retention policy.
        """
        with self._writing():
            cursor = self.connection.execute(
                "DELETE FROM auth_audit WHERE occurred_at < ?", (before,)
            )
            self.connection.commit()
        return cursor.rowcount

    def write_probe(self) -> WriteProbe:
        """Report whether the identity database accepts writes right now.

        Readiness has to cover this file too: a read-only or full
        ``auth.sqlite3`` still answers reads, but nobody can sign in or open a
        session, so the install is not ready even though the CRM file is fine.
        """
        return probe_write(self.database, self.connection)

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
        audit: dict | None = None,
    ) -> dict | None:
        if role not in ("admin", "operator", "viewer"):
            raise ValueError("role must be admin, operator, or viewer")
        email = canonical_email(email)
        if self.get_user_by_email(email):
            raise ValueError(f"user {email!r} already exists")
        password_hash = hash_password(password)
        now = now_iso()
        try:
            with self._writing(), self.connection:
                cursor = self.connection.execute(
                    """
                    INSERT INTO users (email, password_hash, name, role, company_id, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (email, password_hash, name, role, company_id, now, now),
                )
                if audit is not None:
                    audit["object_id"] = cursor.lastrowid
                    self._record_audit(audit)
        except sqlite3.IntegrityError as exc:
            if "users.email" not in str(exc):
                raise
            # The race-safe twin of the check above: the nocase index is the
            # authority when two writes for one address arrive together.
            raise ValueError(f"user {email!r} already exists") from None
        return self.get_user(cursor.lastrowid)

    @_serialized
    def get_user_by_email(self, email: str) -> dict | None:
        row = self.connection.execute(
            "SELECT * FROM users WHERE email = ? COLLATE NOCASE",
            (canonical_email(email),),
        ).fetchone()
        return dict(row) if row is not None else None

    @_serialized
    def get_user(self, user_id: int) -> dict | None:
        row = self.connection.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        return dict(row) if row is not None else None

    @_serialized
    def list_users(
        self,
        company_id: int | None = None,
        *,
        limit: int | None = None,
        after: int | None = None,
    ) -> list[dict]:
        """List accounts, optionally narrowed to one company.

        ``company_id=None`` lists every account, including company-less ones;
        passing an id excludes them and every other tenant.
        """
        query = "SELECT id, email, name, role, created_at, deactivated_at FROM users"
        params: tuple[int, ...] = ()
        if company_id is not None:
            query += " WHERE company_id = ?"
            params = (company_id,)
        if after is not None:
            query += " AND id > ?" if company_id is not None else " WHERE id > ?"
            params = (*params, after)
        query += " ORDER BY id"
        if limit is not None:
            query += " LIMIT ?"
            params = (*params, limit)
        rows = self.connection.execute(query, params).fetchall()
        return [dict(row) for row in rows]

    def update_user_role(
        self, user_id: int, role: str, *, audit: dict | None = None
    ) -> dict | None:
        """Set one user's role, keeping at least one active admin in the scope.

        Demoting the only active administrator of a company raises
        ``LastAdminError``; the company-less install scope follows the same
        rule. The guard is part of the ``UPDATE`` itself, so two concurrent
        demotions of the final two administrators cannot both read a count of
        two and then both write.
        """
        if role not in ("admin", "operator", "viewer"):
            raise ValueError("role must be admin, operator, or viewer")
        now = now_iso()
        with self._writing(), self.connection:
            if role == "admin":
                # Promotion never removes an administrator, so no guard is due.
                self.connection.execute(
                    "UPDATE users SET role = ?, updated_at = ? WHERE id = ?",
                    (role, now, user_id),
                )
            else:
                cursor = self.connection.execute(
                    f"""
                    UPDATE users
                       SET role = ?, updated_at = ?
                     WHERE id = ?
                       AND {_KEEP_ACTIVE_ADMIN_SQL}
                    """,
                    (role, now, user_id),
                )
                if cursor.rowcount != 1:
                    if self.get_user(user_id) is None:
                        return None
                    raise LastAdminError(
                        "the last active administrator cannot be demoted"
                    )
            self._record_audit(audit)
        return self.get_user(user_id)

    def set_user_active(
        self, user_id: int, *, active: bool, audit: dict | None = None
    ) -> dict | None:
        """Enable or disable sign-in, revoking sessions when disabling.

        Deactivation writes a timestamp and drops every session in the same
        transaction, so an offline copy of the user's token stops working at
        the same moment the account flips to inactive. Any pending password-reset
        links are also invalidated so they can no longer be used. The only
        active administrator of a company (or of the company-less install
        scope) cannot be deactivated; that raises ``LastAdminError``. The guard
        is part of the ``UPDATE`` itself, so concurrent deactivations of the
        final two administrators cannot both pass.
        """
        now = now_iso()
        with self._writing(), self.connection:
            if active:
                cursor = self.connection.execute(
                    "UPDATE users SET deactivated_at = NULL, updated_at = ? WHERE id = ?",
                    (now, user_id),
                )
                if cursor.rowcount != 1:
                    return None
            else:
                cursor = self.connection.execute(
                    f"""
                    UPDATE users
                       SET deactivated_at = ?, updated_at = ?
                     WHERE id = ?
                       AND {_KEEP_ACTIVE_ADMIN_SQL}
                    """,
                    (now, now, user_id),
                )
                if cursor.rowcount != 1:
                    if self.get_user(user_id) is None:
                        return None
                    raise LastAdminError(
                        "the last active administrator cannot be deactivated"
                    )
                self.connection.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
                self.connection.execute(
                    "UPDATE password_resets SET token_hash = NULL WHERE user_id = ? AND used_at IS NULL",
                    (user_id,),
                )
            self._record_audit(audit)
        return self.get_user(user_id)

    # -- session helpers ---------------------------------------------------

    def create_session(self, user_id: int, ip: str = "", user_agent: str = "") -> dict | None:
        token = new_token()
        now = now_iso()
        expires = expires_at(now)
        with self._writing():
            cursor = self.connection.execute(
                """
                INSERT INTO sessions
                    (user_id, token, created_at, last_seen_at, expires_at, ip, user_agent)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (user_id, hash_token(token), now, now, expires, ip, user_agent),
            )
            self.connection.commit()
        session = self.get_session(cursor.lastrowid)
        # The column holds only the digest; the raw token is returned once and
        # never persisted.
        session["token"] = token
        return session

    @_serialized
    def get_session(self, session_id: int) -> dict | None:
        row = self.connection.execute(
            "SELECT * FROM sessions WHERE id = ?", (session_id,)
        ).fetchone()
        return dict(row) if row is not None else None

    @_serialized
    def get_session_by_token(self, token: str) -> dict | None:
        row = self.connection.execute(
            "SELECT * FROM sessions WHERE token = ?", (hash_token(token),)
        ).fetchone()
        return dict(row) if row is not None else None

    def touch_session(self, session_id: int, seen_at: str | None = None) -> None:
        """Refresh a session's idle clock, at most once per touch window.

        A read-only authenticated request therefore writes to the auth file
        about once a minute instead of on every call. ``seen_at`` lets tests
        and migrations pin the clock.
        """
        now = seen_at or now_iso()
        cutoff = (
            datetime.fromisoformat(now.replace("Z", "+00:00"))
            - timedelta(seconds=SESSION_TOUCH_SECONDS)
        ).isoformat(timespec="seconds").replace("+00:00", "Z")
        with self._write_lock:
            row = self.connection.execute(
                "SELECT last_seen_at FROM sessions WHERE id = ?", (session_id,)
            ).fetchone()
            if row is None or (
                row["last_seen_at"] is not None
                and row["last_seen_at"] > cutoff
            ):
                return
            self.connection.execute(
                "UPDATE sessions SET last_seen_at = ? WHERE id = ?", (now, session_id)
            )
            self.connection.commit()

    def delete_session(self, session_id: int) -> None:
        with self._writing():
            self.connection.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
            self.connection.commit()

    def delete_sessions_for_user(
        self, user_id: int, *, audit: dict | None = None
    ) -> int:
        """Delete every live session of one account, auditing the revocation.

        Only live rows are deleted, so the count matches what the caller could
        see and end; an expired or idle row is already unusable and is left to
        the startup sweep. The audit row commits with the delete, and is
        skipped when nothing was live because there is no state change.
        """
        now = now_iso()
        with self._writing(), self.connection:
            cursor = self.connection.execute(
                "DELETE FROM sessions WHERE user_id = ? AND expires_at > ? "
                "AND last_seen_at > ?",
                (user_id, now, idle_cutoff(now)),
            )
            if audit is not None and cursor.rowcount:
                audit["metadata"]["revoked"] = cursor.rowcount
                self._record_audit(audit)
        return cursor.rowcount

    @_serialized
    def list_sessions(
        self,
        company_id: int | None = None,
        *,
        user_id: int | None = None,
        limit: int | None = None,
        after: int | None = None,
    ) -> list[dict]:
        """List live sessions, optionally narrowed to one company or account.

        Expired and idle rows are filtered here so the listing and the
        revocation endpoints agree on what an active session is. The
        bearer-token digest is never selected: no client needs it, and it is
        better left in the database than in a response body. ``user_id`` is the
        self-service scope, applied in SQL like the company scope.
        """
        query = """
            SELECT s.id, s.user_id, u.email AS user_email, u.company_id,
                   s.created_at, s.expires_at, s.ip, s.user_agent
              FROM sessions s
              JOIN users u ON u.id = s.user_id
             WHERE s.expires_at > ?
               AND s.last_seen_at > ?
        """
        now = now_iso()
        params: list[Any] = [now, idle_cutoff(now)]
        if company_id is not None:
            query += " AND u.company_id = ?"
            params.append(company_id)
        if user_id is not None:
            query += " AND s.user_id = ?"
            params.append(user_id)
        if after is not None:
            query += " AND s.id > ?"
            params.append(after)
        query += " ORDER BY s.id"
        if limit is not None:
            query += " LIMIT ?"
            params.append(limit)
        rows = self.connection.execute(query, params).fetchall()
        return [dict(row) for row in rows]

    def revoke_session(
        self,
        session_id: int,
        company_id: int | None = None,
        *,
        user_id: int | None = None,
        audit: dict | None = None,
    ) -> dict | None:
        """Delete one session and return it, or ``None`` when it is not the
        caller's to revoke.

        Another tenant's session answers exactly like a missing id, so a
        company-scoped administrator cannot probe sessions outside its company.
        ``user_id`` applies the same rule for self-service: another account's
        session resolves to no row. An expired or idle row answers the same
        way too: there is nothing left to revoke, and the startup sweep
        removes it.
        """
        query = """
            SELECT s.id, s.user_id, s.expires_at,
                   u.email AS user_email, u.company_id
              FROM sessions s
              JOIN users u ON u.id = s.user_id
             WHERE s.id = ? AND s.expires_at > ?
               AND s.last_seen_at > ?
        """
        now = now_iso()
        params: list[Any] = [session_id, now, idle_cutoff(now)]
        if company_id is not None:
            query += " AND u.company_id = ?"
            params.append(company_id)
        if user_id is not None:
            query += " AND s.user_id = ?"
            params.append(user_id)
        row = self.connection.execute(query, params).fetchone()
        if row is None:
            return None
        with self._writing(), self.connection:
            self.connection.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
            if audit is not None:
                audit["metadata"].update(
                    {
                        "target_user_id": row["user_id"],
                        "target_email": row["user_email"],
                        "company_id": row["company_id"],
                    }
                )
                self._record_audit(audit)
        return dict(row)

    def change_password(
        self,
        user_id: int,
        password: str,
        *,
        keep_token: str | None = None,
        audit: dict | None = None,
    ) -> int:
        """Store a new password hash, delete every other session and clear
        any pending reset link.

        The hash update, the deletion and the reset-link invalidation share one
        transaction, so no token issued before the change can outlive it and a
        link minted beforehand cannot set a different password afterwards.
        ``keep_token`` is the raw bearer token of the session making the
        request; its digest is excluded from the delete so the caller is not
        signed out mid-change, and the number of deleted sessions is returned
        for the audit row.
        """
        delete = "DELETE FROM sessions WHERE user_id = ?"
        params: list[Any] = [user_id]
        if keep_token is not None:
            delete += " AND token != ?"
            params.append(hash_token(keep_token))
        with self._writing(), self.connection:
            self.connection.execute(
                "UPDATE users SET password_hash = ?, updated_at = ? WHERE id = ?",
                (hash_password(password), now_iso(), user_id),
            )
            cursor = self.connection.execute(delete, params)
            self.connection.execute(
                "UPDATE password_resets SET token_hash = NULL "
                "WHERE user_id = ? AND used_at IS NULL",
                (user_id,),
            )
            if audit is not None:
                audit["metadata"]["revoked_sessions"] = cursor.rowcount
                self._record_audit(audit)
        return cursor.rowcount

    # -- invitation helpers ------------------------------------------------

    def create_invitation(
        self,
        *,
        email: str,
        name: str,
        role: str,
        company_id: int,
        created_by: int | None,
        days: int = INVITATION_TTL_DAYS,
    ) -> dict:
        """Store one pending invitation per company/address, refreshing it.

        Re-inviting the same address in the same company reuses that row: the
        token is cleared, so any link issued before the refresh stops working,
        and the name, role and expiry are replaced. A delivery link is minted
        separately, so creation cannot hand a redeemable token to a tenant admin
        who might use it to probe addresses.
        """
        email = canonical_email(email)
        now = now_iso()
        with self._writing():
            self.connection.execute(
                """
                INSERT INTO invitations
                (email, name, role, company_id, created_by, created_at, expires_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(company_id, email)
                        WHERE accepted_at IS NULL AND revoked_at IS NULL
                    DO UPDATE SET
                        name = excluded.name,
                        role = excluded.role,
                        created_by = excluded.created_by,
                        created_at = excluded.created_at,
                        expires_at = excluded.expires_at,
                        token_hash = NULL
                    """,
                (email, name, role, company_id, created_by, now, expires_at(now, days)),
            )
        with self._writing():
            self.connection.commit()
        row = self.connection.execute(
            """
            SELECT * FROM invitations
             WHERE company_id = ? AND email = ?
               AND accepted_at IS NULL AND revoked_at IS NULL
            """,
            (company_id, email),
        ).fetchone()
        return dict(row)

    @_serialized
    def get_invitation(self, invitation_id: int) -> dict | None:
        row = self.connection.execute(
            "SELECT * FROM invitations WHERE id = ?", (invitation_id,)
        ).fetchone()
        return dict(row) if row is not None else None

    @_serialized
    def get_invitation_by_token(self, token: str) -> dict | None:
        row = self.connection.execute(
            "SELECT * FROM invitations WHERE token_hash = ?", (hash_token(token),)
        ).fetchone()
        return dict(row) if row is not None else None

    @_serialized
    def list_invitations(
        self,
        company_id: int | None = None,
        *,
        limit: int | None = None,
        after: int | None = None,
    ) -> list[dict]:
        query = "SELECT * FROM invitations"
        params: list[int] = []
        if company_id is not None:
            query += " WHERE company_id = ?"
            params.append(company_id)
        if after is not None:
            query += " AND id < ?" if company_id is not None else " WHERE id < ?"
            params.append(after)
        # Newest first; a cursor therefore moves towards smaller ids.
        query += " ORDER BY id DESC"
        if limit is not None:
            query += " LIMIT ?"
            params.append(limit)
        rows = self.connection.execute(query, params).fetchall()
        return [dict(row) for row in rows]

    def issue_invitation_link(
        self, invitation_id: int, *, days: int = INVITATION_TTL_DAYS
    ) -> tuple[dict, str] | None:
        """Rotate the token and extend expiry for an unexpired invitation.

        An expired invitation is treated exactly like a missing one: expiry is
        final, so the address must be invited again instead of having the old
        row's window silently extended.
        """
        invitation = self.get_invitation(invitation_id)
        if (
            invitation is None
            or invitation["accepted_at"]
            or invitation["revoked_at"]
            or invitation["expires_at"] <= now_iso()
        ):
            return None
        token = new_token()
        with self._writing():
            cursor = self.connection.execute(
                """
                UPDATE invitations
                   SET token_hash = ?, expires_at = ?
                 WHERE id = ? AND accepted_at IS NULL AND revoked_at IS NULL
                """,
                (hash_token(token), expires_at(days=days), invitation_id),
            )
            self.connection.commit()
        if cursor.rowcount != 1:  # accepted or revoked concurrently
            return None
        return self.get_invitation(invitation_id), token

    def revoke_invitation(self, invitation_id: int, company_id: int | None = None) -> dict | None:
        """Revoke a pending invitation; scoped callers only match their company."""
        query = (
            "UPDATE invitations SET revoked_at = ?, token_hash = NULL "
            "WHERE id = ? AND accepted_at IS NULL AND revoked_at IS NULL"
        )
        params: list[Any] = [now_iso(), invitation_id]
        if company_id is not None:
            query += " AND company_id = ?"
            params.append(company_id)
        with self._writing():
            cursor = self.connection.execute(query, params)
            self.connection.commit()
        if cursor.rowcount != 1:
            return None
        return self.get_invitation(invitation_id)

    def accept_invitation(
        self,
        token: str,
        password: str,
        audit_out: dict | None = None,
    ) -> dict | None:
        """Create the invited account; any invalid/used/expired/duplicate
        invitation returns ``None`` so callers cannot distinguish the reason.

        The claim matches the presented digest again inside the transaction, so
        a link rotated after the lookup cannot still create an account.
        """
        invitation = self.get_invitation_by_token(token)
        now = now_iso()
        if (
            invitation is None
            or invitation["accepted_at"]
            or invitation["revoked_at"]
            or invitation["expires_at"] <= now
        ):
            return None
        try:
            with self._writing(), self.connection:
                cursor = self.connection.execute(
                    """
                    INSERT INTO users
                        (email, password_hash, name, role, company_id, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        canonical_email(invitation["email"]),
                        hash_password(password),
                        invitation["name"],
                        invitation["role"],
                        invitation["company_id"],
                        now,
                        now,
                    ),
                )
                user_id = cursor.lastrowid
                updated = self.connection.execute(
                    """
                    UPDATE invitations
                       SET accepted_at = ?, accepted_user_id = ?
                     WHERE id = ? AND token_hash = ?
                       AND accepted_at IS NULL AND revoked_at IS NULL
                    """,
                    (now, user_id, invitation["id"], hash_token(token)),
                )
                if updated.rowcount != 1:
                    raise _InvitationConsumed()
                # The claim carries the actor, role and company; the account
                # id exists only now, so this is the one place that can build
                # the audit row for both the ledger and the CRM mirror.
                audit = {
                    "actor": canonical_email(invitation["email"]),
                    "action": "invitation_accepted",
                    "object_type": "user",
                    "object_id": user_id,
                    "metadata": {
                        "company_id": invitation["company_id"],
                        "role": invitation["role"],
                    },
                }
                self._record_audit(audit)
                if audit_out is not None:
                    audit_out.update(audit)
        except (sqlite3.IntegrityError, _InvitationConsumed):
            return None
        return self.get_user(user_id)

    # -- password resets ---------------------------------------------------

    def request_password_reset(
        self,
        user_id: int,
        *,
        created_by: int | None,
        days: int = PASSWORD_RESET_TTL_DAYS,
    ) -> dict:
        """Create or refresh the user's single pending reset request.

        A fresh request clears any previously issued token, so an old link stops
        working, and restarts the expiry window.
        """
        now = now_iso()
        with self._writing():
            self.connection.execute(
                """
                INSERT INTO password_resets (user_id, created_by, created_at, expires_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(user_id) WHERE used_at IS NULL
                DO UPDATE SET
                    created_by = excluded.created_by,
                    created_at = excluded.created_at,
                    expires_at = excluded.expires_at,
                    token_hash = NULL
                """,
                (user_id, created_by, now, expires_at(now, days)),
            )
            self.connection.commit()
        row = self.connection.execute(
            "SELECT * FROM password_resets WHERE user_id = ? AND used_at IS NULL", (user_id,)
        ).fetchone()
        return dict(row)

    @_serialized
    def get_password_reset(self, reset_id: int) -> dict | None:
        row = self.connection.execute(
            "SELECT * FROM password_resets WHERE id = ?", (reset_id,)
        ).fetchone()
        return dict(row) if row is not None else None

    @_serialized
    def get_password_reset_by_token(self, token: str) -> dict | None:
        row = self.connection.execute(
            "SELECT * FROM password_resets WHERE token_hash = ?", (hash_token(token),)
        ).fetchone()
        return dict(row) if row is not None else None

    def issue_password_reset_link(
        self, reset_id: int, *, days: int = PASSWORD_RESET_TTL_DAYS
    ) -> tuple[dict, str] | None:
        """Mint a fresh single-use link and extend the expiry window.

        An expired request is treated like a missing one; opening a new reset
        request restarts the window instead of reviving the old row.
        """
        reset = self.get_password_reset(reset_id)
        if reset is None or reset["used_at"] or reset["expires_at"] <= now_iso():
            return None
        token = new_token()
        with self._writing():
            cursor = self.connection.execute(
                """
                UPDATE password_resets
                   SET token_hash = ?, expires_at = ?
                 WHERE id = ? AND used_at IS NULL
                """,
                (hash_token(token), expires_at(days=days), reset_id),
            )
            self.connection.commit()
        if cursor.rowcount != 1:  # redeemed concurrently
            return None
        return self.get_password_reset(reset_id), token

    def accept_password_reset(
        self, token: str, password: str, *, audit: dict | None = None
    ) -> dict | None:
        """Set the new password and revoke every session in one transaction.

        The claim matches the presented digest again, so a link rotated after
        the lookup cannot still set a password.
        """
        reset = self.get_password_reset_by_token(token)
        now = now_iso()
        if reset is None or reset["used_at"] or reset["expires_at"] <= now:
            return None
        password_hash = hash_password(password)
        with self._writing(), self.connection:
            claimed = self.connection.execute(
                """
                UPDATE password_resets SET used_at = ?
                 WHERE id = ? AND token_hash = ? AND used_at IS NULL
                """,
                (now, reset["id"], hash_token(token)),
            )
            if claimed.rowcount != 1:
                return None
            self.connection.execute(
                "UPDATE users SET password_hash = ?, updated_at = ? WHERE id = ?",
                (password_hash, now, reset["user_id"]),
            )
            self.connection.execute(
                "DELETE FROM sessions WHERE user_id = ?", (reset["user_id"],)
            )
            self._record_audit(audit)
        return self.get_user(reset["user_id"])

    # -- authentication ----------------------------------------------------

    @_serialized
    def authenticate(
        self,
        email: str,
        password: str,
        *,
        ip: str = "",
        user_agent: str = "",
    ) -> dict | None:
        user = self.get_user_by_email(email)
        if user is None:
            # Spend the same PBKDF2 work as a real account so response timing
            # does not tell an anonymous caller which addresses exist.
            verify_password(password, DUMMY_PASSWORD_HASH)
            return None
        if not verify_password(password, user["password_hash"]):
            return None
        # A deactivated account answers exactly like a wrong password: the
        # PBKDF2 work above already ran, so neither timing nor the error code
        # tells a caller that the address exists but is disabled.
        if user.get("deactivated_at"):
            return None
        session = self.create_session(
            user_id=user["id"], ip=ip, user_agent=user_agent
        )
        return {"user": dict(user), "token": session["token"], "expires_at": session["expires_at"]}
