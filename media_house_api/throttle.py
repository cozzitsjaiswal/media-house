"""Durable brute-force throttling for password sign-in.

The counters live in the auth SQLite database, so they survive a process
restart and every API worker sees the same state. Each operation runs inside a
``BEGIN IMMEDIATE`` transaction, which serializes concurrent writers across
processes; an in-process lock keeps one connection from being used by two
threads at once. The trade-off is a small write on every sign-in attempt,
including successful ones, because a reservation has to be visible to the other
workers.

Two policies are applied to every sign-in attempt: one scoped to the submitted
email address (targeted guessing against one account) and one scoped to the
client IP (guessing across many accounts). Only failures advance a counter, so
ordinary successful traffic is never throttled, and a successful sign-in clears
both records.

The email records keep the source of every failure. A single source that
reaches its own limit is refused for that account, but the account itself is
locked only once failures arrive from several distinct sources: a handful of
bad passwords from one connection must not let that connection deny a known
user access. An administrator can clear a locked account with ``clear()``.

Unknown and known email addresses follow exactly the same path, so the throttle
does not become a new account-existence oracle.

Every attempt must be reserved first: ``reserve()`` checks the lockout, the
per-source quota and the in-flight cap, then records the reservation in one
transaction, and is resolved by ``record_failure()``, ``release()`` or
``clear()``. Without the reservation, a burst of concurrent guesses could all
pass the check before any of them recorded a failure. A reservation left behind
by a crashed worker stops counting after ``PENDING_TTL_SECONDS``.
"""

from __future__ import annotations

import json
import math
import sqlite3
import threading
import time
from contextlib import contextmanager
from typing import Callable, Iterator

# A reservation that has not resolved within this window is treated as
# abandoned (the worker died mid-request) and stops counting toward the cap.
PENDING_TTL_SECONDS = 2 * 60

_THROTTLE_SCHEMA = """
CREATE TABLE IF NOT EXISTS login_throttle_failures (
    scope TEXT NOT NULL,
    subject TEXT NOT NULL,
    source TEXT NOT NULL,
    failed_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS login_throttle_failures_recent
    ON login_throttle_failures (scope, subject, failed_at);
CREATE INDEX IF NOT EXISTS login_throttle_failures_source
    ON login_throttle_failures (scope, subject, source, failed_at);
CREATE INDEX IF NOT EXISTS login_throttle_failures_expiry
    ON login_throttle_failures (scope, failed_at);

CREATE TABLE IF NOT EXISTS login_throttle_locks (
    scope TEXT NOT NULL,
    subject TEXT NOT NULL,
    locked_until REAL NOT NULL,
    PRIMARY KEY (scope, subject)
);

CREATE TABLE IF NOT EXISTS login_throttle_pending (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    scope TEXT NOT NULL,
    subject TEXT NOT NULL,
    source TEXT NOT NULL,
    reserved_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS login_throttle_pending_source
    ON login_throttle_pending (scope, subject, source);

-- An admin clearing a lockout is a security-relevant change. Fail-closed:
-- the row is inserted in the same transaction as the counter deletion.
CREATE TABLE IF NOT EXISTS throttle_audit (
    id INTEGER PRIMARY KEY,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    object_type TEXT NOT NULL,
    object_id INTEGER,
    metadata TEXT NOT NULL,
    occurred_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_throttle_audit_action
    ON throttle_audit(action, occurred_at);
CREATE INDEX IF NOT EXISTS idx_throttle_audit_object
    ON throttle_audit(object_type, object_id, id);
-- Append-only like auth_audit; DELETE remains available for retention.
CREATE TRIGGER IF NOT EXISTS throttle_audit_no_update
BEFORE UPDATE ON throttle_audit
BEGIN
    SELECT RAISE(ABORT, 'throttle_audit rows are immutable');
END;
"""


class LoginThrottle:
    """Sliding-window failure counter with a lockout period per key."""

    def __init__(
        self,
        database: str,
        *,
        scope: str,
        max_failures: int,
        window_seconds: float,
        lockout_seconds: float,
        clock: Callable[[], float] = time.time,
        per_source_max_failures: int | None = None,
        lockout_min_sources: int = 1,
    ) -> None:
        if not scope:
            raise ValueError("throttle scope must not be empty")
        if max_failures < 1 or window_seconds <= 0 or lockout_seconds <= 0:
            raise ValueError("throttle limits must be positive")
        if per_source_max_failures is not None and per_source_max_failures < 1:
            raise ValueError("per-source limit must be positive")
        if lockout_min_sources < 1:
            raise ValueError("at least one source is required for a lockout")
        self._scope = scope
        self._max_failures = max_failures
        self._window = float(window_seconds)
        self._lockout = float(lockout_seconds)
        self._clock = clock
        self._per_source = per_source_max_failures
        # A lockout needs failures from this many distinct sources.
        self._min_sources = lockout_min_sources
        self._connection = sqlite3.connect(
            str(database), check_same_thread=False, isolation_level=None
        )
        self._connection.row_factory = sqlite3.Row
        self._connection.executescript(_THROTTLE_SCHEMA)
        self._mutex = threading.Lock()

    def prune_audit(self, *, before: str) -> int:
        """Delete throttle-audit rows older than ``before`` (retention path)."""
        with self._mutex, self._transaction() as conn:
            cursor = conn.execute(
                "DELETE FROM throttle_audit WHERE occurred_at < ?", (before,)
            )
        return cursor.rowcount

    def close(self) -> None:
        with self._mutex:
            self._connection.close()

    def reserve(self, subject: str, source: str = "") -> int:
        """Check the limit and count one attempt in flight, atomically.

        Returns seconds to wait (0 = proceed). A refusal caused only by other
        in-flight attempts answers 1 rather than imposing a lockout on traffic
        that may still succeed. The reservation counts toward the limit until
        ``record_failure()``, ``release()`` or ``clear()`` resolves it.
        """
        now = self._clock()
        with self._mutex, self._transaction() as conn:
            self._prune(conn, now)
            wait = self._lock_wait(conn, subject, now)
            if wait:
                return wait
            wait = self._source_wait(conn, subject, source, now)
            if wait:
                return wait
            # Cap attempts in flight, not attempts already resolved: a source
            # that has used up its failures must not close the account to
            # everyone else.
            pending = conn.execute(
                "SELECT COUNT(*) AS count FROM login_throttle_pending "
                "WHERE scope = ? AND subject = ?",
                (self._scope, subject),
            ).fetchone()["count"]
            if pending >= self._max_failures:
                return 1
            conn.execute(
                "INSERT INTO login_throttle_pending "
                "(scope, subject, source, reserved_at) VALUES (?, ?, ?, ?)",
                (self._scope, subject, source, now),
            )
            return 0

    def release(self, subject: str, source: str = "") -> None:
        """Give back a reservation for an attempt that produced no outcome."""
        with self._mutex, self._transaction() as conn:
            self._release_one(conn, subject, source)

    def record_failure(self, subject: str, source: str = "") -> int:
        """Count one failure; return a lockout duration if the key is now locked."""
        now = self._clock()
        with self._mutex, self._transaction() as conn:
            self._release_one(conn, subject, source)
            self._prune(conn, now)
            wait = self._lock_wait(conn, subject, now)
            if wait:
                return wait
            conn.execute(
                "INSERT INTO login_throttle_failures "
                "(scope, subject, source, failed_at) VALUES (?, ?, ?, ?)",
                (self._scope, subject, source, now),
            )
            totals = conn.execute(
                "SELECT COUNT(*) AS failures, COUNT(DISTINCT source) AS sources "
                "FROM login_throttle_failures "
                "WHERE scope = ? AND subject = ? AND failed_at > ?",
                (self._scope, subject, now - self._window),
            ).fetchone()
            if (
                totals["failures"] >= self._max_failures
                and totals["sources"] >= self._min_sources
            ):
                conn.execute(
                    "INSERT OR REPLACE INTO login_throttle_locks "
                    "(scope, subject, locked_until) VALUES (?, ?, ?)",
                    (self._scope, subject, now + self._lockout),
                )
                conn.execute(
                    "DELETE FROM login_throttle_failures "
                    "WHERE scope = ? AND subject = ?",
                    (self._scope, subject),
                )
                conn.execute(
                    "DELETE FROM login_throttle_pending "
                    "WHERE scope = ? AND subject = ?",
                    (self._scope, subject),
                )
                return int(math.ceil(self._lockout))
            return 0

    def clear(self, subject: str, audit: dict | None = None) -> bool:
        """Forget a key and every source under it.

        Reports whether the throttle would have refused an attempt at that
        moment: an active account lockout or a source that spent its quota. A
        key that merely holds a few failures reports ``False``.
        """
        now = self._clock()
        with self._mutex, self._transaction() as conn:
            self._prune(conn, now)
            refusing = self._refusing(conn, subject, now)
            conn.execute(
                "DELETE FROM login_throttle_failures WHERE scope = ? AND subject = ?",
                (self._scope, subject),
            )
            conn.execute(
                "DELETE FROM login_throttle_pending WHERE scope = ? AND subject = ?",
                (self._scope, subject),
            )
            conn.execute(
                "DELETE FROM login_throttle_locks WHERE scope = ? AND subject = ?",
                (self._scope, subject),
            )
            if audit is not None:
                conn.execute(
                    "INSERT INTO throttle_audit "
                    "(actor, action, object_type, object_id, metadata, occurred_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        audit["actor"],
                        audit["action"],
                        audit["object_type"],
                        audit["object_id"],
                        json.dumps(
                            audit["metadata"], sort_keys=True, separators=(",", ":")
                        ),
                        time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    ),
                )
            return refusing

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        self._connection.execute("BEGIN IMMEDIATE")
        try:
            yield self._connection
        except BaseException:
            self._connection.execute("ROLLBACK")
            raise
        try:
            self._connection.execute("COMMIT")
        except BaseException:
            # Leave the connection usable rather than inside a half-closed
            # transaction that would fail every later BEGIN.
            self._connection.execute("ROLLBACK")
            raise

    def _prune(self, conn: sqlite3.Connection, now: float) -> None:
        conn.execute(
            "DELETE FROM login_throttle_failures WHERE scope = ? AND failed_at <= ?",
            (self._scope, now - self._window),
        )
        conn.execute(
            "DELETE FROM login_throttle_pending WHERE scope = ? AND reserved_at <= ?",
            (self._scope, now - PENDING_TTL_SECONDS),
        )
        conn.execute(
            "DELETE FROM login_throttle_locks WHERE scope = ? AND locked_until <= ?",
            (self._scope, now),
        )

    def _release_one(
        self, conn: sqlite3.Connection, subject: str, source: str
    ) -> None:
        conn.execute(
            "DELETE FROM login_throttle_pending WHERE id = ("
            "SELECT id FROM login_throttle_pending "
            "WHERE scope = ? AND subject = ? AND source = ? ORDER BY id LIMIT 1)",
            (self._scope, subject, source),
        )

    def _lock_wait(
        self, conn: sqlite3.Connection, subject: str, now: float
    ) -> int:
        row = conn.execute(
            "SELECT locked_until FROM login_throttle_locks "
            "WHERE scope = ? AND subject = ?",
            (self._scope, subject),
        ).fetchone()
        if row is None:
            return 0
        remaining = row["locked_until"] - now
        if remaining <= 0:
            return 0
        return max(1, int(math.ceil(remaining)))

    def _source_wait(
        self, conn: sqlite3.Connection, subject: str, source: str, now: float
    ) -> int:
        """Seconds this source must wait for the key, ignoring the lockout."""
        if self._per_source is None:
            return 0
        failures = conn.execute(
            "SELECT COUNT(*) AS count FROM login_throttle_failures "
            "WHERE scope = ? AND subject = ? AND source = ? AND failed_at > ?",
            (self._scope, subject, source, now - self._window),
        ).fetchone()["count"]
        pending = conn.execute(
            "SELECT COUNT(*) AS count FROM login_throttle_pending "
            "WHERE scope = ? AND subject = ? AND source = ?",
            (self._scope, subject, source),
        ).fetchone()["count"]
        if failures + pending < self._per_source:
            return 0
        # A slot frees up when the oldest counted failure leaves the window.
        blocking = conn.execute(
            "SELECT failed_at FROM login_throttle_failures "
            "WHERE scope = ? AND subject = ? AND source = ? AND failed_at > ? "
            "ORDER BY failed_at DESC LIMIT 1 OFFSET ?",
            (self._scope, subject, source, now - self._window, self._per_source - 1),
        ).fetchone()
        if blocking is None:
            # Only in-flight attempts fill the quota; they resolve shortly.
            return 1
        return max(
            1, int(math.ceil(blocking["failed_at"] + self._window - now))
        )

    def _refusing(
        self, conn: sqlite3.Connection, subject: str, now: float
    ) -> bool:
        """Whether any attempt against this key would be refused now."""
        if self._lock_wait(conn, subject, now):
            return True
        if self._per_source is None:
            return False
        counts: dict[str, int] = {}
        for row in conn.execute(
            "SELECT source, COUNT(*) AS count FROM login_throttle_failures "
            "WHERE scope = ? AND subject = ? AND failed_at > ? GROUP BY source",
            (self._scope, subject, now - self._window),
        ).fetchall():
            counts[row["source"]] = row["count"]
        for row in conn.execute(
            "SELECT source, COUNT(*) AS count FROM login_throttle_pending "
            "WHERE scope = ? AND subject = ? GROUP BY source",
            (self._scope, subject),
        ).fetchall():
            counts[row["source"]] = counts.get(row["source"], 0) + row["count"]
        return any(count >= self._per_source for count in counts.values())


# Policy: targeted guessing against one account vs. spraying from one address.
# One source may fail EMAIL_MAX_FAILURES_PER_SOURCE times for an account and is
# then refused; the account-wide lockout needs failures from
# EMAIL_LOCKOUT_MIN_SOURCES distinct sources, so one connection can never lock a
# known user out.
EMAIL_MAX_FAILURES = 5
EMAIL_MAX_FAILURES_PER_SOURCE = 5
EMAIL_LOCKOUT_MIN_SOURCES = 3
EMAIL_WINDOW_SECONDS = 15 * 60
EMAIL_LOCKOUT_SECONDS = 15 * 60

IP_MAX_FAILURES = 20
IP_WINDOW_SECONDS = 15 * 60
IP_LOCKOUT_SECONDS = 15 * 60


def build_email_throttle(
    database: str, clock: Callable[[], float] = time.time
) -> LoginThrottle:
    return LoginThrottle(
        database,
        scope="email",
        max_failures=EMAIL_MAX_FAILURES,
        window_seconds=EMAIL_WINDOW_SECONDS,
        lockout_seconds=EMAIL_LOCKOUT_SECONDS,
        clock=clock,
        per_source_max_failures=EMAIL_MAX_FAILURES_PER_SOURCE,
        lockout_min_sources=EMAIL_LOCKOUT_MIN_SOURCES,
    )


def build_ip_throttle(
    database: str, clock: Callable[[], float] = time.time
) -> LoginThrottle:
    return LoginThrottle(
        database,
        scope="ip",
        max_failures=IP_MAX_FAILURES,
        window_seconds=IP_WINDOW_SECONDS,
        lockout_seconds=IP_LOCKOUT_SECONDS,
        clock=clock,
    )
