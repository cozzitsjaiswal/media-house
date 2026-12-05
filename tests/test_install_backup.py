"""Install-wide snapshots and the readiness answer under lock contention.

The gap these cover: a CRM-only snapshot restores into an install nobody can
sign in to, and a database merely locked by another writer used to be reported
as not ready.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fastapi.testclient import TestClient  # noqa: E402

from media_house import install_backup  # noqa: E402
from media_house.errors import NotFoundError, ValidationError  # noqa: E402
from media_house.store import MediaHouseStore  # noqa: E402
from media_house_api.config import Settings  # noqa: E402
from media_house_api.db import AuthStore  # noqa: E402
from media_house_api.jobs import JobStore  # noqa: E402
from media_house_api.main import create_app  # noqa: E402

from test_api import ADMIN_EMAIL, ADMIN_PASSWORD, _app  # noqa: E402

COMPANY = "SnapshotCo"
ACCOUNT = "kept@local"
ACCOUNT_PASSWORD = "correct-horse-battery"


def _build_install(directory: Path) -> dict[str, Path]:
    crm = directory / "crm.sqlite3"
    auth = directory / "auth.sqlite3"
    jobs = directory / "jobs.sqlite3"

    with MediaHouseStore(crm) as store:
        store.create_company(
            name=COMPANY, region="Maharashtra", industry="industrial-services"
        )

    auth_store = AuthStore(str(auth))
    try:
        auth_store.create_user(
            email=ACCOUNT,
            password=ACCOUNT_PASSWORD,
            name="Kept Account",
            role="admin",
            company_id=None,
        )
    finally:
        auth_store.connection.close()

    queue = JobStore(str(jobs))
    try:
        queue.create_job(
            company_id=None,
            job_type="prune_audit_logs",
            payload={"before": "2026-01-01T00:00:00Z"},
        )
    finally:
        queue.close()
    return {"crm": crm, "auth": auth, "jobs": jobs}


class InstallBackupTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.sources = _build_install(self.directory)

    def test_snapshot_captures_all_three_databases(self) -> None:
        snapshot = self.directory / "snapshot"
        summary = install_backup.backup_install(self.sources, snapshot)
        for key in ("crm", "auth", "jobs"):
            self.assertTrue(summary["components"][key]["present"], key)
            self.assertGreater(summary["components"][key]["tables"], 0, key)
            self.assertTrue((snapshot / f"{key}.sqlite3").is_file(), key)
        self.assertTrue((snapshot / install_backup.MANIFEST_NAME).is_file())

    def test_snapshot_files_are_not_world_readable(self) -> None:
        """A snapshot carries password hashes and live sessions."""
        snapshot = self.directory / "snapshot"
        install_backup.backup_install(self.sources, snapshot)
        files = [snapshot / f"{key}.sqlite3" for key in ("crm", "auth", "jobs")]
        files.append(snapshot / install_backup.MANIFEST_NAME)
        for path in files:
            mode = path.stat().st_mode & 0o777
            self.assertEqual(mode & 0o077, 0, f"{path.name} is group/other readable: {oct(mode)}")
            self.assertTrue(mode & 0o400, f"{path.name} must stay readable by its owner")

    def test_restored_files_keep_the_owner_only_mode(self) -> None:
        """A restore must not hand back a world-readable auth database."""
        snapshot = self.directory / "snapshot"
        install_backup.backup_install(self.sources, snapshot)
        restored = self.directory / "restored"
        install_backup.restore_install(snapshot, restored)
        for key in ("crm", "auth", "jobs"):
            mode = (restored / f"{key}.sqlite3").stat().st_mode & 0o777
            self.assertEqual(
                mode, 0o600, f"restored {key} database has mode {oct(mode)}"
            )

    def test_restore_brings_back_identities_and_the_queue(self) -> None:
        """The bug this fixes: a restore used to lose every account and job."""
        snapshot = self.directory / "snapshot"
        install_backup.backup_install(self.sources, snapshot)
        restored = self.directory / "restored"
        result = install_backup.restore_install(snapshot, restored)
        self.assertTrue(result["restored"])
        self.assertEqual(
            set(result["components"]), {"crm", "auth", "jobs"}
        )

        connection = sqlite3.connect(restored / "auth.sqlite3")
        try:
            users = connection.execute(
                "SELECT COUNT(*) FROM users WHERE email = ?", (ACCOUNT,)
            ).fetchone()[0]
        finally:
            connection.close()
        self.assertEqual(users, 1, "the restored auth database must keep its accounts")

        queue = JobStore(str(restored / "jobs.sqlite3"))
        try:
            self.assertEqual(queue.queue_stats()["queued"], 1)
        finally:
            queue.close()

    def test_restored_install_can_be_signed_into(self) -> None:
        """Prove the restored set is a working install, not just files on disk."""
        snapshot = self.directory / "snapshot"
        install_backup.backup_install(self.sources, snapshot)
        restored = self.directory / "restored"
        install_backup.restore_install(snapshot, restored)

        client = TestClient(
            create_app(
                Settings(
                    database_path=str(restored / "crm.sqlite3"),
                    auth_database_path=str(restored / "auth.sqlite3"),
                    jobs_database_path=str(restored / "jobs.sqlite3"),
                    backups_dir=str(self.directory / "backups"),
                )
            )
        )
        # No bootstrap password: this account exists only in the snapshot.
        login = client.post(
            "/api/auth/login",
            json={"email": ACCOUNT, "password": ACCOUNT_PASSWORD},
        )
        self.assertEqual(login.status_code, 200, login.text)
        headers = {"Authorization": f"Bearer {login.json()['token']}"}
        names = [row["name"] for row in client.get("/api/companies", headers=headers).json()]
        self.assertIn(COMPANY, names)

    def test_backup_refuses_to_omit_identities(self) -> None:
        """A CRM-only snapshot looks restorable but is not; refuse it."""
        with self.assertRaises(ValidationError) as ctx:
            install_backup.backup_install(
                {"crm": self.sources["crm"]}, self.directory / "partial"
            )
        self.assertIn("missing or empty", str(ctx.exception))
        self.assertFalse((self.directory / "partial").exists())

    def test_backup_keeps_no_partial_snapshot_on_failure(self) -> None:
        empty_auth = self.directory / "empty-auth.sqlite3"
        empty_auth.write_bytes(b"")
        with self.assertRaises(ValidationError):
            install_backup.backup_install(
                {"crm": self.sources["crm"], "auth": empty_auth},
                self.directory / "partial",
            )
        self.assertFalse((self.directory / "partial").exists())

    def test_backup_refuses_an_existing_destination(self) -> None:
        existing = self.directory / "taken"
        existing.mkdir()
        with self.assertRaises(ValidationError) as ctx:
            install_backup.backup_install(self.sources, existing)
        self.assertIn("refusing to overwrite", str(ctx.exception))

    def test_restore_refuses_an_existing_target(self) -> None:
        snapshot = self.directory / "snapshot"
        install_backup.backup_install(self.sources, snapshot)
        restored = self.directory / "restored"
        restored.mkdir()
        (restored / "crm.sqlite3").write_bytes(b"keep me")
        with self.assertRaises(ValidationError) as ctx:
            install_backup.restore_install(snapshot, restored)
        self.assertIn("refusing to overwrite", str(ctx.exception))
        self.assertEqual((restored / "crm.sqlite3").read_bytes(), b"keep me")

    def test_restore_refuses_an_incomplete_snapshot(self) -> None:
        snapshot = self.directory / "snapshot"
        install_backup.backup_install(self.sources, snapshot)
        (snapshot / "auth.sqlite3").unlink()
        with self.assertRaises(ValidationError) as ctx:
            install_backup.restore_install(snapshot, self.directory / "out")
        self.assertIn("incomplete", str(ctx.exception))

    def test_restore_reports_a_missing_snapshot(self) -> None:
        with self.assertRaises(NotFoundError):
            install_backup.restore_install(
                self.directory / "absent", self.directory / "out"
            )

    def test_a_directory_without_a_manifest_is_not_a_snapshot(self) -> None:
        not_a_snapshot = self.directory / "random"
        not_a_snapshot.mkdir()
        with self.assertRaises(ValidationError) as ctx:
            install_backup.read_manifest(not_a_snapshot)
        self.assertIn("not a Media House snapshot", str(ctx.exception))


class InstallBackupAPITests(unittest.TestCase):
    def setUp(self) -> None:
        self.client, self.tmp = _app()
        self.addCleanup(self.tmp.cleanup)
        self.directory = Path(self.tmp.name)
        self.backups = self.directory / "backups"
        self.backups.mkdir(exist_ok=True)

    def admin_headers(self) -> dict[str, str]:
        response = self.client.post(
            "/api/auth/login", json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD}
        )
        self.assertEqual(response.status_code, 200, response.text)
        return {"Authorization": f"Bearer {response.json()['token']}"}

    def test_install_backup_and_restore_round_trip(self) -> None:
        headers = self.admin_headers()
        self.client.post(
            "/api/companies",
            json={"name": "ApiSnapshotCo", "region": "Maharashtra", "industry": "agri-tech"},
            headers=headers,
        )
        snapshot = self.backups / "install-snapshot"
        backup = self.client.post(
            "/api/admin/backup", json={"destination": str(snapshot)}, headers=headers
        )
        self.assertEqual(backup.status_code, 201, backup.text)
        self.assertEqual(set(backup.json()["components"]), {"crm", "auth", "jobs"})

        restored = self.backups / "install-restored"
        restore = self.client.post(
            "/api/admin/restore",
            json={"source": str(snapshot), "destination": str(restored)},
            headers=headers,
        )
        self.assertEqual(restore.status_code, 201, restore.text)
        self.assertEqual(set(restore.json()["components"]), {"crm", "auth", "jobs"})

        # The restored auth database holds the account that made these calls.
        connection = sqlite3.connect(restored / "auth.sqlite3")
        try:
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM users WHERE email = ?", (ADMIN_EMAIL,)
                ).fetchone()[0],
                1,
            )
        finally:
            connection.close()

    def test_crm_scope_still_writes_a_single_file(self) -> None:
        headers = self.admin_headers()
        snapshot = self.backups / "crm-only.sqlite3"
        response = self.client.post(
            "/api/admin/backup",
            json={"destination": str(snapshot), "scope": "crm"},
            headers=headers,
        )
        self.assertEqual(response.status_code, 201, response.text)
        self.assertIn("companies", response.json()["tables"])
        self.assertTrue(snapshot.is_file())

    def test_an_unknown_scope_is_rejected(self) -> None:
        response = self.client.post(
            "/api/admin/backup",
            json={"destination": str(self.backups / "x"), "scope": "everything"},
            headers=self.admin_headers(),
        )
        self.assertEqual(response.status_code, 400, response.text)
        self.assertEqual(response.json()["detail"]["code"], "invalid_scope")
        self.assertFalse((self.backups / "x").exists())


class ReadinessUnderContentionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.client, self.tmp = _app()
        self.addCleanup(self.tmp.cleanup)
        self.client.app.state.jobs.close()
        self.client.app.state.jobs = JobStore(str(Path(self.tmp.name) / "jobs.sqlite3"))

    def admin_headers(self) -> dict[str, str]:
        token = self.client.post(
            "/api/auth/login", json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD}
        ).json()["token"]
        return {"Authorization": f"Bearer {token}"}

    def _hold_write_lock(self):
        """A second connection holding the write lock, as a concurrent writer would."""
        connection = sqlite3.connect(self.client.app.state.store.database, isolation_level=None)
        connection.execute("BEGIN IMMEDIATE")
        return connection

    def test_a_locked_database_still_reports_ready(self) -> None:
        """``SQLITE_BUSY`` means retry, not broken: readiness must not go 503."""
        holder = self._hold_write_lock()
        try:
            response = self.client.get(
                "/api/admin/readiness", headers=self.admin_headers()
            )
        finally:
            holder.execute("ROLLBACK")
            holder.close()
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertTrue(body["ready"])
        self.assertTrue(body["checks"]["database"]["writable"])
        self.assertTrue(body["checks"]["database"]["contended"])

    def test_the_probe_reports_contention_without_raising(self) -> None:
        holder = self._hold_write_lock()
        try:
            probe = self.client.app.state.store.write_probe()
        finally:
            holder.execute("ROLLBACK")
            holder.close()
        self.assertTrue(probe.writable)
        self.assertTrue(probe.contended)
        self.assertIn("locked", (probe.note or "").lower())
        # And a clean probe is not marked contended.
        self.assertFalse(self.client.app.state.store.write_probe().contended)

    def test_a_read_only_database_is_still_not_ready(self) -> None:
        """The fix must not turn a genuinely broken database into a false ready."""
        # The probe has its own connection, so the file itself has to be made
        # unwritable; a PRAGMA on the store's connection would no longer reach it.
        database = Path(self.client.app.state.store.database)
        os.chmod(database, 0o400)
        self.addCleanup(os.chmod, database, 0o600)
        response = self.client.get("/api/admin/readiness", headers=self.admin_headers())
        self.assertEqual(response.status_code, 503, response.text)
        body = response.json()["checks"]["database"]
        self.assertFalse(body["writable"])
        self.assertFalse(body["contended"])


if __name__ == "__main__":
    unittest.main()
