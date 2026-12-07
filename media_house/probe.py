"""The write probe shared by every SQLite store in an install.

The CRM store, the identity store and the job queue each answer the same
readiness question, so the probe lives here once instead of being reimplemented
per store. ``MediaHouseStore``, ``AuthStore`` and ``JobStore`` all delegate to
``probe_write``.
"""

from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass


@dataclass(frozen=True)
class WriteProbe:
    """Outcome of probing whether a database accepts writes.

    ``writable`` answers the readiness question.  ``contended`` separates "busy
    right now" from "cannot be written at all", so a caller can report a lock
    without declaring the install broken.
    """

    writable: bool
    error: str | None = None
    contended: bool = False
    note: str | None = None


def _is_busy(exc: sqlite3.Error) -> bool:
    """True when SQLite is reporting lock contention rather than real damage."""
    code = getattr(exc, "sqlite_errorcode", None)
    if code is not None:
        # SQLITE_BUSY (5), SQLITE_LOCKED (6), and their extended codes.
        return code & 0xFF in {5, 6}
    return "locked" in str(exc).lower() or "busy" in str(exc).lower()


def probe_write(database: str, connection: sqlite3.Connection) -> WriteProbe:
    """Report whether ``database`` accepts writes, without changing it.

    A probe is required: opening a connection and ``BEGIN IMMEDIATE`` both
    succeed against a read-only file, so only a real write reveals it. The probe
    creates a table inside a transaction that is always rolled back, which
    exercises the write path (including the file's permissions and free space)
    and leaves the schema untouched.

    The directory is checked separately because the stores run in WAL mode. A
    write then lands in the existing ``-wal`` file, which stays writable even
    when its directory is not, so a store whose directory has become read-only
    (a remounted volume, a full disk) would report a successful write while
    checkpointing, recovery after a crash and removing the log all fail. A
    directory that cannot be written is therefore not a ready install, even if
    one more write would squeeze through.

    The probe runs on its own connection, opened with no busy timeout.  It
    cannot borrow the store's connection: a request that is already inside a
    transaction holds it, and a probe sharing it would fail with "cannot start a
    transaction within a transaction" and report a healthy install as not ready.
    Opening a private connection also means a held lock is measured rather than
    waited out, so contention is answered immediately instead of after the
    store connection's five-second timeout.

    A lock held by another writer is *not* a failure.  ``SQLITE_BUSY`` means
    "try again", not "this database is broken": reporting it as unusable would
    take a healthy, merely busy instance out of service exactly when traffic is
    highest.  It is reported as writable but contended.

    ``connection`` is the store's own connection, used only for an in-memory
    database: a second connection to one would be a different, empty database.
    """
    if database in {"", ":memory:"}:
        return _attempt(connection)
    directory = os.path.dirname(os.path.abspath(database)) or "."
    if not os.access(directory, os.W_OK | os.X_OK):
        # Named for the cause rather than the operation: the write itself may
        # still succeed in WAL mode, and an operator reading this needs to know
        # which directory to look at.
        return WriteProbe(
            writable=False, error=f"readonly database directory: {directory}"
        )
    try:
        private = sqlite3.connect(database, timeout=0)
    except sqlite3.Error as exc:
        # A file the process cannot open for writing is not ready, and this must
        # read as a probe result rather than escape as a 500.
        return WriteProbe(writable=False, error=str(exc))
    try:
        return _attempt(private)
    finally:
        private.close()


def _attempt(connection: sqlite3.Connection) -> WriteProbe:
    """Run one write against ``connection`` and always roll it back."""
    try:
        connection.execute("BEGIN IMMEDIATE")
        # The table is created and rolled back in this one transaction, so it
        # never survives in the schema.
        connection.execute("CREATE TABLE IF NOT EXISTS __write_probe (x INTEGER)")
    except sqlite3.Error as exc:
        if _is_busy(exc):
            return WriteProbe(writable=True, contended=True, note=str(exc))
        return WriteProbe(writable=False, error=str(exc))
    finally:
        # Never keep the probe, whether it succeeded or failed.  A failed BEGIN
        # leaves no transaction, so only an open one is rolled back.
        if connection.in_transaction:
            connection.execute("ROLLBACK")
    return WriteProbe(writable=True)
