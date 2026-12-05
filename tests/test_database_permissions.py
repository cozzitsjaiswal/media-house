"""Every store keeps its own database file owner-only.

The identity store holds password hashes and live session rows, and the CRM and
queue files hold tenant data. SQLite creates a file with the process umask
(0644 on a typical install), so each store restricts its own file on open.
"""

from __future__ import annotations

import os
import sqlite3
import stat
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from media_house.permissions import DATABASE_FILE_MODE, ensure_owner_only  # noqa: E402
from media_house.store import MediaHouseStore  # noqa: E402
from media_house_api.db import AuthStore  # noqa: E402
from media_house_api.jobs import JobStore  # noqa: E402


def _open_store(kind: str, path: Path):
    return {
        "crm": lambda: MediaHouseStore(path),
        "auth": lambda: AuthStore(str(path)),
        "jobs": lambda: JobStore(str(path)),
    }[kind]()


class DatabasePermissionTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)

    def mode(self, path: Path) -> int:
        return stat.S_IMODE(path.stat().st_mode)

    def test_each_store_creates_an_owner_only_file(self) -> None:
        for kind in ("crm", "auth", "jobs"):
            with self.subTest(store=kind):
                path = self.directory / f"{kind}.sqlite3"
                store = _open_store(kind, path)
                try:
                    self.assertEqual(self.mode(path), 0o600, kind)
                finally:
                    store.close()

    def test_an_existing_world_readable_file_is_tightened_on_open(self) -> None:
        """A database created before this rule is fixed the next time it opens."""
        for kind in ("crm", "auth", "jobs"):
            with self.subTest(store=kind):
                path = self.directory / f"{kind}.sqlite3"
                path.write_bytes(b"")
                os.chmod(path, 0o644)
                store = _open_store(kind, path)
                try:
                    self.assertEqual(self.mode(path), 0o600, kind)
                finally:
                    store.close()

    def test_a_permissive_umask_does_not_reopen_the_hole(self) -> None:
        """The file is created owner-only regardless of the process umask."""
        previous = os.umask(0)
        self.addCleanup(os.umask, previous)
        for kind in ("crm", "auth", "jobs"):
            with self.subTest(store=kind):
                path = self.directory / f"umask-{kind}.sqlite3"
                store = _open_store(kind, path)
                try:
                    self.assertEqual(self.mode(path), 0o600, kind)
                finally:
                    store.close()

    def test_an_in_memory_database_has_no_file_to_restrict(self) -> None:
        # The helper runs on every open, including the in-memory stores the CLI
        # and the restore path use for a scratch database.
        ensure_owner_only(":memory:")
        ensure_owner_only("")
        with MediaHouseStore(":memory:") as store:
            self.assertTrue(store.write_probe().writable)
        queue = JobStore(":memory:")
        try:
            self.assertEqual(queue.queue_stats()["backlog"], 0)
        finally:
            queue.close()

    def test_a_new_sidecar_inherits_the_database_mode(self) -> None:
        """Verified against SQLite rather than assumed.

        SQLite creates ``-wal``/``-shm``/``-journal`` with the database file's
        mode, so a ``0600`` database produces private sidecars.
        """
        path = self.directory / "wal.sqlite3"
        ensure_owner_only(path)
        connection = sqlite3.connect(path, isolation_level=None)
        self.addCleanup(connection.close)
        self.assertEqual(connection.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
        connection.execute("CREATE TABLE t (x INTEGER)")
        connection.execute("INSERT INTO t VALUES (1)")
        for suffix in ("-wal", "-shm"):
            with self.subTest(suffix=suffix):
                self.assertTrue(
                    Path(f"{path}{suffix}").exists(), "WAL mode should create a sidecar"
                )
                self.assertEqual(self.mode(Path(f"{path}{suffix}")), 0o600)

    def test_a_stale_sidecar_is_tightened(self) -> None:
        """The case a newly created sidecar does not cover.

        A ``-wal`` left behind by a crash keeps whatever mode it had, and
        reopening the database does not tighten it, so the store restricts
        existing sidecars explicitly. (An *empty* ``-journal`` is deleted by
        SQLite on open, which is why this asserts on the helper directly.)
        """
        path = self.directory / "stale.sqlite3"
        path.write_bytes(b"")
        os.chmod(path, 0o644)
        sidecars = [Path(f"{path}{suffix}") for suffix in ("-journal", "-wal", "-shm")]
        for sidecar in sidecars:
            sidecar.write_bytes(b"x")
            os.chmod(sidecar, 0o644)

        ensure_owner_only(path)

        self.assertEqual(self.mode(path), 0o600)
        for sidecar in sidecars:
            with self.subTest(sidecar=sidecar.suffix):
                self.assertEqual(self.mode(sidecar), 0o600)

    def test_a_sidecar_disappearing_before_the_chmod_is_not_an_error(self) -> None:
        path = self.directory / "vanishing.sqlite3"
        path.write_bytes(b"")
        # No sidecars exist here at all, which is the normal case.
        ensure_owner_only(path)
        self.assertEqual(self.mode(path), 0o600)

    def test_snapshots_and_restores_share_the_same_mode_constant(self) -> None:
        # One constant, so a snapshot cannot be stricter than the live file.
        from media_house import install_backup

        self.assertEqual(install_backup.DATABASE_FILE_MODE, DATABASE_FILE_MODE)
        self.assertEqual(DATABASE_FILE_MODE, 0o600)


if __name__ == "__main__":
    unittest.main()
