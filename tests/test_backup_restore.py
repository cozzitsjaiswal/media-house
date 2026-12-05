"""Operator-facing backup and restore: CLI commands and the admin API.

The store's ``backup``/``restore`` methods already had coverage in
``tests/test_api.py``. These tests cover the operator surface added on top of
them: the CLI verbs and the admin-only HTTP endpoints.
"""

from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_api import ADMIN_EMAIL, ADMIN_PASSWORD, _app  # noqa: E402

from media_house.cli import main  # noqa: E402
from media_house.store import MediaHouseStore  # noqa: E402


class BackupCLITests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.source = self.directory / "source.sqlite3"
        with MediaHouseStore(self.source) as store:
            store.create_company(
                name="CliCo", region="Maharashtra", industry="industrial-services"
            )

    def run_cli(self, *args: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            status = main(list(args))
        return status, out.getvalue(), err.getvalue()

    def test_backup_writes_a_snapshot(self) -> None:
        snapshot = self.directory / "snapshot.sqlite3"
        status, out, err = self.run_cli("--db", str(self.source), "backup", str(snapshot))
        self.assertEqual(status, 0, err)
        payload = json.loads(out)
        self.assertTrue(snapshot.is_file())
        self.assertIn("companies", payload["tables"])
        self.assertGreater(payload["count"], 0)

    def test_restore_creates_a_new_database(self) -> None:
        snapshot = self.directory / "snapshot.sqlite3"
        self.assertEqual(
            self.run_cli("--db", str(self.source), "backup", str(snapshot))[0], 0
        )
        restored = self.directory / "restored.sqlite3"
        status, out, err = self.run_cli("restore", str(snapshot), str(restored))
        self.assertEqual(status, 0, err)
        self.assertTrue(json.loads(out)["restored"])
        self.assertTrue(restored.is_file())
        with MediaHouseStore(restored) as store:
            names = [row["name"] for row in store.list_companies()]
        self.assertEqual(names, ["CliCo"])

    def test_restore_does_not_create_the_default_database(self) -> None:
        """A restore must not leave a stray empty file at the default --db path."""
        snapshot = self.directory / "snapshot.sqlite3"
        self.assertEqual(
            self.run_cli("--db", str(self.source), "backup", str(snapshot))[0], 0
        )
        restored = self.directory / "restored.sqlite3"
        status, _, err = self.run_cli(
            "--db", str(self.directory / "unused.sqlite3"),
            "restore", str(snapshot), str(restored),
        )
        self.assertEqual(status, 0, err)
        self.assertFalse((self.directory / "unused.sqlite3").exists())

    def test_restore_refuses_to_overwrite(self) -> None:
        snapshot = self.directory / "snapshot.sqlite3"
        self.assertEqual(
            self.run_cli("--db", str(self.source), "backup", str(snapshot))[0], 0
        )
        existing = self.directory / "existing.sqlite3"
        existing.write_bytes(b"keep me")
        status, _, err = self.run_cli("restore", str(snapshot), str(existing))
        self.assertEqual(status, 2)
        self.assertIn("refusing to overwrite", err)
        self.assertEqual(existing.read_bytes(), b"keep me")

    def test_restore_reports_a_missing_snapshot(self) -> None:
        status, _, err = self.run_cli(
            "restore",
            str(self.directory / "absent.sqlite3"),
            str(self.directory / "new.sqlite3"),
        )
        self.assertEqual(status, 2)
        self.assertIn("backup not found", err)


class BackupAPITests(unittest.TestCase):
    def setUp(self) -> None:
        self.client, self.tmp = _app()
        self.addCleanup(self.tmp.cleanup)
        self.directory = Path(self.tmp.name)
        # ``_app`` confines the backup API to this directory; request paths are
        # resolved relative to it, so a bare filename lands here.
        self.backups = self.directory / "backups"
        self.backups.mkdir(exist_ok=True)

    def admin_headers(self) -> dict[str, str]:
        response = self.client.post(
            "/api/auth/login", json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD}
        )
        self.assertEqual(response.status_code, 200, response.text)
        return {"Authorization": f"Bearer {response.json()['token']}"}

    def test_backup_and_restore_round_trip(self) -> None:
        headers = self.admin_headers()
        created = self.client.post(
            "/api/companies",
            json={"name": "ApiCo", "region": "Maharashtra", "industry": "agri-tech"},
            headers=headers,
        )
        self.assertEqual(created.status_code, 201, created.text)

        snapshot = self.backups / "api-snapshot.sqlite3"
        backup = self.client.post(
            "/api/admin/backup", json={"destination": str(snapshot)}, headers=headers
        )
        self.assertEqual(backup.status_code, 201, backup.text)
        self.assertIn("companies", backup.json()["tables"])
        self.assertTrue(snapshot.is_file())

        restored = self.backups / "api-restored.sqlite3"
        restore = self.client.post(
            "/api/admin/restore",
            json={"source": str(snapshot), "destination": str(restored)},
            headers=headers,
        )
        self.assertEqual(restore.status_code, 201, restore.text)
        self.assertEqual(
            restore.json(),
            {"source": str(snapshot), "destination": str(restored), "restored": True},
        )
        self.assertTrue(restored.is_file())

        with MediaHouseStore(restored) as store:
            names = [row["name"] for row in store.list_companies()]
        self.assertIn("ApiCo", names)

    def test_restore_leaves_the_live_database_in_place(self) -> None:
        """The API validates a restore; it must not repoint the running app."""
        headers = self.admin_headers()
        live = self.client.app.state.store
        live_database = live.database
        self.client.post(
            "/api/companies",
            json={"name": "LiveCo", "region": "Maharashtra", "industry": "agri-tech"},
            headers=headers,
        )
        snapshot = self.backups / "live-snapshot.sqlite3"
        self.client.post(
            "/api/admin/backup", json={"destination": str(snapshot)}, headers=headers
        )
        self.client.post(
            "/api/admin/restore",
            json={"source": str(snapshot), "destination": str(self.backups / "r.sqlite3")},
            headers=headers,
        )
        self.assertEqual(self.client.app.state.store.database, live_database)
        # And the live data is still served.
        names = [row["name"] for row in self.client.get("/api/companies", headers=headers).json()]
        self.assertIn("LiveCo", names)

    def test_backup_requires_authentication(self) -> None:
        response = self.client.post(
            "/api/admin/backup", json={"destination": str(self.backups / "x.sqlite3")}
        )
        self.assertEqual(response.status_code, 401)
        self.assertFalse((self.backups / "x.sqlite3").exists())

    def test_backup_is_refused_for_a_company_scoped_admin(self) -> None:
        headers = self.admin_headers()
        company = self.client.post(
            "/api/companies",
            json={"name": "ScopedCo", "region": "Maharashtra", "industry": "agri-tech"},
            headers=headers,
        )
        self.assertEqual(company.status_code, 201, company.text)
        registered = self.client.post(
            "/api/auth/register",
            json={
                "email": "scoped@local",
                "password": "correct-horse",
                "name": "Scoped",
                # An administrator scoped to one company passes ``admin_only``
                # but must still be refused: a snapshot spans every tenant.
                "role": "admin",
                "company_id": company.json()["id"],
            },
            headers=headers,
        )
        self.assertEqual(registered.status_code, 201, registered.text)
        login = self.client.post(
            "/api/auth/login", json={"email": "scoped@local", "password": "correct-horse"}
        )
        scoped = {"Authorization": f"Bearer {login.json()['token']}"}
        response = self.client.post(
            "/api/admin/backup",
            json={"destination": str(self.backups / "scoped.sqlite3")},
            headers=scoped,
        )
        self.assertEqual(response.status_code, 403, response.text)
        self.assertFalse((self.backups / "scoped.sqlite3").exists())

    def test_restore_refuses_an_existing_destination(self) -> None:
        headers = self.admin_headers()
        snapshot = self.backups / "dup-snapshot.sqlite3"
        self.client.post(
            "/api/admin/backup", json={"destination": str(snapshot)}, headers=headers
        )
        existing = self.backups / "occupied.sqlite3"
        existing.write_bytes(b"keep me")
        response = self.client.post(
            "/api/admin/restore",
            json={"source": str(snapshot), "destination": str(existing)},
            headers=headers,
        )
        self.assertEqual(response.status_code, 400, response.text)
        self.assertEqual(response.json()["detail"]["code"], "invalid_restore")
        self.assertEqual(existing.read_bytes(), b"keep me")

    def test_restore_reports_a_missing_snapshot(self) -> None:
        headers = self.admin_headers()
        response = self.client.post(
            "/api/admin/restore",
            json={
                "source": str(self.backups / "absent.sqlite3"),
                "destination": str(self.backups / "new.sqlite3"),
            },
            headers=headers,
        )
        self.assertEqual(response.status_code, 404, response.text)
        self.assertEqual(response.json()["detail"]["code"], "backup_not_found")

    # -- confinement ------------------------------------------------------ #

    def assert_rejected(self, endpoint: str, body: dict, headers: dict) -> None:
        response = self.client.post(endpoint, json=body, headers=headers)
        self.assertEqual(response.status_code, 400, response.text)
        self.assertEqual(
            response.json()["detail"]["code"], "path_outside_backups_dir"
        )

    def test_backup_rejects_a_relative_traversal(self) -> None:
        self.assert_rejected(
            "/api/admin/backup",
            {"destination": "../escaped.sqlite3"},
            self.admin_headers(),
        )
        self.assertFalse((self.directory / "escaped.sqlite3").exists())

    def test_backup_rejects_an_absolute_path_outside_the_directory(self) -> None:
        outside = self.directory / "outside.sqlite3"
        self.assert_rejected(
            "/api/admin/backup", {"destination": str(outside)}, self.admin_headers()
        )
        self.assertFalse(outside.exists())

    def test_backup_rejects_a_symlink_that_points_outside(self) -> None:
        outside = self.directory / "secret.sqlite3"
        outside.write_bytes(b"do not touch")
        link = self.backups / "linked.sqlite3"
        link.symlink_to(outside)
        response = self.client.post(
            "/api/admin/backup",
            json={"destination": str(link)},
            headers=self.admin_headers(),
        )
        self.assertEqual(response.status_code, 400, response.text)
        self.assertEqual(
            response.json()["detail"]["code"], "path_outside_backups_dir"
        )
        self.assertEqual(outside.read_bytes(), b"do not touch")

    def test_restore_rejects_a_source_outside_the_directory(self) -> None:
        outside = self.directory / "outside.sqlite3"
        outside.write_bytes(b"not a database")
        self.assert_rejected(
            "/api/admin/restore",
            {"source": str(outside), "destination": str(self.backups / "out.sqlite3")},
            self.admin_headers(),
        )

    def test_restore_rejects_a_destination_outside_the_directory(self) -> None:
        snapshot = self.backups / "confine-snapshot.sqlite3"
        headers = self.admin_headers()
        self.client.post(
            "/api/admin/backup", json={"destination": str(snapshot)}, headers=headers
        )
        outside = self.directory / "elsewhere.sqlite3"
        self.assert_rejected(
            "/api/admin/restore",
            {"source": str(snapshot), "destination": str(outside)},
            headers,
        )
        self.assertFalse(outside.exists())

    def test_backup_accepts_a_bare_filename_inside_the_directory(self) -> None:
        """A relative name is anchored at the backups directory, not the cwd."""
        headers = self.admin_headers()
        response = self.client.post(
            "/api/admin/backup", json={"destination": "relative.sqlite3"}, headers=headers
        )
        self.assertEqual(response.status_code, 201, response.text)
        self.assertTrue((self.backups / "relative.sqlite3").is_file())


if __name__ == "__main__":
    unittest.main()
