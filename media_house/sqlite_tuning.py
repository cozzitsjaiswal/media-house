"""Connection-level SQLite settings every store opens with.

One install keeps three SQLite files (CRM, identity, queue), and the API and the
job worker are separate processes writing them. SQLite's defaults assume a
single writer: a second one gets ``SQLITE_BUSY`` immediately instead of waiting,
and the rollback journal blocks readers while a writer commits. Those defaults
turn ordinary overlap between the two processes into intermittent ``500``
responses, so both settings are applied here once rather than repeated in each
store, where one copy could drift.

``busy_timeout`` is per connection and must be set on every open.
A copy made from a live database needs the opposite treatment: see
``make_self_contained``.
``journal_mode=WAL`` is stored in the database file, so setting it is
idempotent, and it is skipped for in-memory databases, which cannot have one.
"""

from __future__ import annotations

import sqlite3

BUSY_TIMEOUT_MS = 5000
"""How long a blocked writer waits for the lock before raising ``SQLITE_BUSY``.

Five seconds is far longer than any write this application performs, so a
contending request waits instead of failing, and short enough that a genuinely
stuck lock still surfaces as an error rather than a hung request.
"""


def make_self_contained(connection: sqlite3.Connection) -> None:
    """Fold a WAL-mode copy back into a single file.

    A database written with the online backup API inherits the source's journal
    mode, so a connection left open on the copy holds data in a ``-wal`` beside
    it. Anything that moves that copy by taking only the ``.sqlite3`` file --
    which is exactly what the restore runbook promotes -- would then drop
    whatever the log still held. Switching to a rollback journal checkpoints the
    log and removes both sidecars, so the copy is one self-contained file.

    ``configure_connection`` puts the live database back into WAL the next time
    it is opened, so this is only ever applied to copies, never to a store.
    """
    connection.execute("PRAGMA journal_mode = DELETE")


def configure_connection(connection: sqlite3.Connection, *, database: str) -> None:
    """Apply the settings shared by every store connection.

    ``database`` is the path the connection was opened with; ``:memory:`` (and
    an empty path) skip WAL because there is no file to put it in.
    """
    connection.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
    if database and database != ":memory:":
        connection.execute("PRAGMA journal_mode = WAL")
