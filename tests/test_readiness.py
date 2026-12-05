"""Readiness endpoint and request-correlation-ID tests."""

from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fastapi.testclient import TestClient  # noqa: E402

from media_house_api import request_id as request_id_state  # noqa: E402
from media_house_api.config import Settings, load_settings  # noqa: E402
from media_house_api.jobs import JobStore  # noqa: E402
from media_house_api.main import create_app  # noqa: E402
from media_house.errors import ValidationError  # noqa: E402

from test_api import ADMIN_EMAIL, ADMIN_PASSWORD, _app  # noqa: E402


def _isolated_app():
    """An app whose job queue is this test's own, never the repo's stale file."""
    client, tmp = _app()
    client.app.state.jobs.close()
    client.app.state.jobs = JobStore(str(Path(tmp.name) / "jobs.sqlite3"))
    return client, tmp


class RequestIDTests(unittest.TestCase):
    def setUp(self):
        self.client, self.tmp = _isolated_app()
        self.addCleanup(self.tmp.cleanup)
    def test_every_response_carries_an_id_and_ids_differ(self):
        first = self.client.get("/api/health")
        second = self.client.get("/api/health")
        self.assertTrue(first.headers["X-Request-ID"])
        self.assertTrue(second.headers["X-Request-ID"])
        self.assertNotEqual(first.headers["X-Request-ID"], second.headers["X-Request-ID"])

    def test_id_is_present_on_error_and_auth_responses(self):
        # An error envelope and a 401 are the responses operators chase most.
        self.assertTrue(self.client.get("/api/companies").headers["X-Request-ID"])
        self.assertTrue(
            self.client.post("/api/auth/login", json={"email": "a@b", "password": "x"}).headers[
                "X-Request-ID"
            ]
        )

    def test_a_reasonable_client_id_is_echoed(self):
        supplied = "checkout-7f3a2b19"
        response = self.client.get("/api/health", headers={"X-Request-ID": supplied})
        self.assertEqual(response.headers["X-Request-ID"], supplied)

    def test_log_lines_carry_the_request_id(self):
        supplied = "trace-me-1234abcd"
        # An unhandled failure must be traceable to its request in the logs.
        original = self.client.app.state.store.write_probe
        self.client.app.state.store.write_probe = mock.Mock(
            side_effect=RuntimeError("boom")
        )
        try:
            with self.assertLogs("media_house_api", level="ERROR") as captured:
                # Starlette turns an unhandled error into a plain 500, and only
                # the non-raising client surfaces it instead of propagating.
                client = TestClient(self.client.app, raise_server_exceptions=False)
                response = client.get(
                    "/api/admin/readiness",
                    headers={"X-Request-ID": supplied, **self.admin_headers()},
                )
        finally:
            self.client.app.state.store.write_probe = original
        self.assertEqual(response.status_code, 500)
        joined = "\n".join(captured.output)
        self.assertIn(f"request_id={supplied}", joined)
        self.assertIn("request failed", joined)
        # Even a bare Starlette 500 carries the caller's ID back.
        self.assertEqual(response.headers["X-Request-ID"], supplied)

    def admin_headers(self):
        token = self.client.post(
            "/api/auth/login", json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD}
        ).json()["token"]
        return {"Authorization": f"Bearer {token}"}

    def test_a_hostile_client_id_is_replaced(self):
        # The ID reaches log output, so control characters and unbounded values
        # must not be trusted.
        for hostile in ["bad id with spaces", "x" * 500, "line\nbreak", ""]:
            response = self.client.get("/api/health", headers={"X-Request-ID": hostile})
            returned = response.headers["X-Request-ID"]
            self.assertNotEqual(returned, hostile)
            self.assertRegex(returned, r"^[a-z0-9]{32}$")

    def test_id_does_not_leak_to_the_next_request(self):
        self.client.get("/api/health", headers={"X-Request-ID": "leak-canary-1234"})
        # Outside a request no ID is installed, so a background log line cannot
        # inherit the previous request's value.
        self.assertIsNone(request_id_state.current_id())


class ReadinessTests(unittest.TestCase):
    def setUp(self):
        self.client, self.tmp = _isolated_app()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = str(Path(self.tmp.name) / "media.sqlite3")

    def admin_headers(self):
        token = self.client.post(
            "/api/auth/login", json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD}
        ).json()["token"]
        return {"Authorization": f"Bearer {token}"}

    def test_ready_when_the_database_accepts_writes(self):
        response = self.client.get("/api/admin/readiness", headers=self.admin_headers())
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertTrue(body["ready"])
        self.assertEqual(body["status"], "ready")
        self.assertTrue(body["checks"]["database"]["writable"])
        self.assertIsNone(body["checks"]["database"]["error"])
        # The probe must not leave its table behind.
        with sqlite3.connect(self.db_path) as connection:
            names = {r[0] for r in connection.execute("SELECT name FROM sqlite_master")}
        self.assertNotIn("__write_probe", names)

    def test_not_ready_and_503_when_the_database_is_read_only(self):
        # The file mode, not a PRAGMA, is what the probe sees now that it opens
        # its own connection.
        os.chmod(self.db_path, 0o400)
        self.addCleanup(os.chmod, self.db_path, 0o600)

        response = self.client.get("/api/admin/readiness", headers=self.admin_headers())
        self.assertEqual(response.status_code, 503, response.text)
        body = response.json()
        self.assertFalse(body["ready"])
        self.assertEqual(body["status"], "not_ready")
        self.assertFalse(body["checks"]["database"]["writable"])
        self.assertIn("readonly", body["checks"]["database"]["error"].lower())

    def test_all_three_databases_are_probed(self):
        body = self.client.get("/api/admin/readiness", headers=self.admin_headers()).json()
        for name in ("database", "auth_database", "jobs_database"):
            with self.subTest(check=name):
                self.assertIn(name, body["checks"])
                self.assertTrue(body["checks"][name]["writable"])
                self.assertIsNone(body["checks"][name]["error"])

    def test_a_read_only_identity_database_is_not_ready(self):
        """A CRM file that still accepts writes must not mask a broken auth file.

        Nobody can sign in to a read-only ``auth.sqlite3``, so the install is not
        ready even though every CRM write succeeds.
        """
        auth_path = str(Path(self.tmp.name) / "auth.sqlite3")
        os.chmod(auth_path, 0o400)
        self.addCleanup(os.chmod, auth_path, 0o600)

        response = self.client.get("/api/admin/readiness", headers=self.admin_headers())
        self.assertEqual(response.status_code, 503, response.text)
        body = response.json()
        self.assertFalse(body["ready"])
        self.assertTrue(body["checks"]["database"]["writable"])
        self.assertFalse(body["checks"]["auth_database"]["writable"])
        self.assertIn("readonly", body["checks"]["auth_database"]["error"].lower())

    def test_a_read_only_queue_database_is_reported_but_still_ready(self):
        """A queue fault must not take down an install that still serves requests.

        Signing in and working the CRM do not need the queue, so refusing every
        request would break more than the queue fault itself. The state is still
        visible in ``checks.jobs_database``.
        """
        jobs_path = str(Path(self.tmp.name) / "jobs.sqlite3")
        os.chmod(jobs_path, 0o400)
        self.addCleanup(os.chmod, jobs_path, 0o600)

        response = self.client.get("/api/admin/readiness", headers=self.admin_headers())
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertTrue(body["ready"])
        self.assertTrue(body["checks"]["database"]["writable"])
        self.assertTrue(body["checks"]["auth_database"]["writable"])
        self.assertFalse(body["checks"]["jobs_database"]["writable"])
        self.assertIn("readonly", body["checks"]["jobs_database"]["error"].lower())

    def test_backup_age_is_reported_for_the_newest_snapshot(self):
        """A stale backup is invisible until the day it is needed."""
        backups = Path(self.tmp.name) / "backups"
        backups.mkdir(parents=True, exist_ok=True)
        old = backups / "snapshot-old"
        new = backups / "snapshot-new"
        for snapshot, age in ((old, 10 * 86400), (new, 3600)):
            snapshot.mkdir()
            (snapshot / "manifest.json").write_text("{}", encoding="utf-8")
            stamp = time.time() - age
            os.utime(snapshot, (stamp, stamp))

        body = self.client.get("/api/admin/readiness", headers=self.admin_headers()).json()
        backup = body["checks"]["backup"]
        self.assertEqual(backup["snapshot"], "snapshot-new")
        self.assertEqual(backup["age_seconds"], 3600)
        # A stale backup is reported, not fatal: the install still serves.
        self.assertEqual(body["checks"]["database"]["writable"], True)
        self.assertTrue(body["ready"])

    def test_a_missing_backup_dir_is_reported_as_no_snapshot(self):
        """No directory yet, and no snapshot in it, read the same way.

        A missing or unreadable backups directory must not turn into a 500: it
        means nothing has been backed up, which is the thing worth knowing.
        """
        body = self.client.get("/api/admin/readiness", headers=self.admin_headers()).json()
        self.assertIsNone(body["checks"]["backup"]["snapshot"])
        self.assertIsNone(body["checks"]["backup"]["age_seconds"])
        self.assertTrue(body["ready"])

        from media_house.install_backup import newest_snapshot

        self.assertIsNone(newest_snapshot(str(Path(self.tmp.name) / "nope" / "backups")))

    def test_a_crm_only_copy_and_a_staged_snapshot_are_not_counted(self):
        """Only a restorable snapshot set counts.

        A CRM-only copy is one file, and a snapshot still being written is a
        dot-prefixed staging directory; neither can restore an install.
        """
        backups = Path(self.tmp.name) / "backups"
        backups.mkdir(parents=True, exist_ok=True)
        (backups / "crm-only.sqlite3").write_bytes(b"")
        staging = backups / ".backup-abc123"
        staging.mkdir()
        (staging / "manifest.json").write_text("{}", encoding="utf-8")

        body = self.client.get("/api/admin/readiness", headers=self.admin_headers()).json()
        self.assertIsNone(body["checks"]["backup"]["snapshot"])

    def test_a_ten_day_old_backup_is_stale_but_still_ready(self):
        """Staleness is reported, not gated: the install still does its work."""
        backups = Path(self.tmp.name) / "backups"
        snapshot = backups / "snapshot-old"
        snapshot.mkdir(parents=True, exist_ok=True)
        (snapshot / "manifest.json").write_text("{}", encoding="utf-8")
        stamp = time.time() - 10 * 86400
        os.utime(snapshot, (stamp, stamp))

        response = self.client.get("/api/admin/readiness", headers=self.admin_headers())
        body = response.json()
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["checks"]["backup"]["stale"])
        self.assertEqual(body["checks"]["backup"]["max_age_seconds"], 48 * 3600)
        self.assertGreater(
            body["checks"]["backup"]["age_seconds"], body["checks"]["backup"]["max_age_seconds"]
        )
        self.assertTrue(body["ready"])

    def test_a_fresh_backup_is_not_stale(self):
        backups = Path(self.tmp.name) / "backups"
        snapshot = backups / "snapshot-new"
        snapshot.mkdir(parents=True, exist_ok=True)
        (snapshot / "manifest.json").write_text("{}", encoding="utf-8")

        backup = self.client.get(
            "/api/admin/readiness", headers=self.admin_headers()
        ).json()["checks"]["backup"]
        self.assertFalse(backup["stale"])
        self.assertLess(backup["age_seconds"], backup["max_age_seconds"])

    def test_no_snapshot_at_all_counts_as_stale(self):
        backup = self.client.get(
            "/api/admin/readiness", headers=self.admin_headers()
        ).json()["checks"]["backup"]
        self.assertIsNone(backup["age_seconds"])
        self.assertTrue(backup["stale"])

    def test_the_threshold_is_configurable_and_validated(self):
        with mock.patch.dict(os.environ, {"MEDIA_HOUSE_BACKUP_MAX_AGE_HOURS": "6"}):
            self.assertEqual(load_settings().backup_max_age_hours, 6)
        for bad in ("soon", "0", "-3"):
            with self.subTest(bad=bad):
                with mock.patch.dict(
                    os.environ, {"MEDIA_HOUSE_BACKUP_MAX_AGE_HOURS": bad}
                ):
                    with self.assertRaises(ValidationError):
                        load_settings()

    def test_a_damaged_queue_file_is_reported_not_raised(self):
        """``queue_stats`` used to escape as a 500 with no diagnosis."""
        jobs = self.client.app.state.jobs
        original = jobs.queue_stats
        jobs.queue_stats = mock.Mock(side_effect=sqlite3.OperationalError("file is not a database"))
        try:
            response = self.client.get("/api/admin/readiness", headers=self.admin_headers())
        finally:
            jobs.queue_stats = original
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn("file is not a database", response.json()["checks"]["job_queue"]["error"])

    def test_probe_catches_a_database_its_journal_cannot_be_written_to(self):
        """The case a ``BEGIN IMMEDIATE`` check gets wrong.

        With the database file writable but its *directory* not, SQLite begins a
        transaction happily and only fails when it tries to create the rollback
        journal. A probe that stops at ``BEGIN IMMEDIATE`` reports such a store
        as healthy, so this asserts on the real write instead.
        """
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db = Path(tmp.name) / "media.sqlite3"
        settings = Settings(
            database_path=str(db),
            auth_database_path=str(Path(tmp.name) / "auth.sqlite3"),
            jobs_database_path=str(Path(tmp.name) / "jobs.sqlite3"),
            backups_dir=str(Path(tmp.name) / "backups"),
            admin_password=ADMIN_PASSWORD,
        )
        client = TestClient(create_app(settings))
        self.assertTrue(client.app.state.store.write_probe().writable)

        os.chmod(tmp.name, 0o500)
        self.addCleanup(os.chmod, tmp.name, 0o700)
        probe = client.app.state.store.write_probe()
        self.assertFalse(probe.writable, "a read-only directory must fail the probe")
        self.assertIn("readonly", (probe.error or "").lower())
        # And the store is usable again once the directory allows writes.
        os.chmod(tmp.name, 0o700)
        self.assertTrue(client.app.state.store.write_probe().writable)

    def test_readiness_returns_to_ready_when_writes_recover(self):
        os.chmod(self.db_path, 0o400)
        self.assertEqual(
            self.client.get("/api/admin/readiness", headers=self.admin_headers()).status_code,
            503,
        )
        os.chmod(self.db_path, 0o600)
        response = self.client.get("/api/admin/readiness", headers=self.admin_headers())
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["ready"])

    def test_a_concurrent_transaction_does_not_make_the_install_look_broken(self):
        """The false 503: the probe used to borrow the request's connection.

        A write already open on the shared connection made the probe fail with
        "cannot start a transaction within a transaction" and report a healthy
        database as not ready.  A private connection cannot see that state.
        """
        connection = self.client.app.state.store.connection
        connection.execute("BEGIN IMMEDIATE")
        try:
            probe = self.client.app.state.store.write_probe()
        finally:
            connection.execute("ROLLBACK")
        self.assertTrue(probe.writable, probe.error)
        # The open transaction really does hold the write lock, so contention is
        # reported honestly; what must not happen is a not-ready answer.
        self.assertTrue(probe.contended)

    def test_the_probe_answers_a_held_lock_without_waiting(self):
        """A lock is reported at once instead of after the 5 s driver timeout."""
        holder = sqlite3.connect(self.db_path, isolation_level=None)
        holder.execute("BEGIN IMMEDIATE")
        try:
            started = time.monotonic()
            probe = self.client.app.state.store.write_probe()
            elapsed = time.monotonic() - started
        finally:
            holder.execute("ROLLBACK")
            holder.close()
        self.assertTrue(probe.writable)
        self.assertTrue(probe.contended)
        self.assertLess(elapsed, 1.0, f"probe waited {elapsed:.1f}s on a held lock")

    def test_queue_depth_and_oldest_age_are_reported(self):
        jobs = self.client.app.state.jobs
        for index in range(3):
            jobs.create_job(
                company_id=None,
                job_type="prune_audit_logs",
                payload={"before": "2026-01-01T00:00:00Z"},
            )
        # One running job holds a slot and must be counted in the backlog.
        claimed = jobs.claim_job(worker_id="worker-1")
        self.assertIsNotNone(claimed)

        body = self.client.get("/api/admin/readiness", headers=self.admin_headers()).json()
        queue = body["checks"]["job_queue"]
        self.assertEqual(queue["queued"], 2)
        self.assertEqual(queue["running"], 1)
        self.assertEqual(queue["backlog"], 3)
        self.assertIsNotNone(queue["oldest_queued_age_seconds"])
        self.assertGreaterEqual(queue["oldest_queued_age_seconds"], 0)

    def test_oldest_age_is_null_on_an_empty_queue(self):
        body = self.client.get("/api/admin/readiness", headers=self.admin_headers()).json()
        queue = body["checks"]["job_queue"]
        self.assertEqual(queue["backlog"], 0)
        self.assertIsNone(queue["oldest_queued_age_seconds"])

    def test_readiness_is_admin_only(self):
        self.assertEqual(self.client.get("/api/admin/readiness").status_code, 401)
        created = self.client.post(
            "/api/auth/register",
            headers=self.admin_headers(),
            json={
                "email": "viewer-ready@local",
                "password": "correct-horse",
                "name": "viewer",
                "role": "viewer",
            },
        )
        self.assertEqual(created.status_code, 201, created.text)
        token = self.client.post(
            "/api/auth/login", json={"email": "viewer-ready@local", "password": "correct-horse"}
        ).json()["token"]
        response = self.client.get(
            "/api/admin/readiness", headers={"Authorization": f"Bearer {token}"}
        )
        self.assertEqual(response.status_code, 403)


class QueueStatsUnitTests(unittest.TestCase):
    def test_age_uses_the_oldest_queued_job_not_the_newest(self):
        from datetime import datetime, timedelta, timezone

        store = JobStore(":memory:")
        self.addCleanup(store.close)
        now = datetime.now(timezone.utc)
        old = now - timedelta(seconds=90)
        store.create_job(
            company_id=None,
            job_type="prune_audit_logs",
            payload={},
            run_after=old.isoformat(timespec="seconds").replace("+00:00", "Z"),
        )
        store.connection.execute(
            "UPDATE jobs SET created_at = ?", ("2026-01-01T00:00:00Z",)
        )
        stats = store.queue_stats(now=now)
        self.assertEqual(stats["queued"], 1)
        self.assertGreater(stats["oldest_queued_age_seconds"], 300)

    def test_age_is_not_clamped_when_created_at_is_ahead_of_the_clock(self):
        from datetime import datetime, timedelta, timezone

        store = JobStore(":memory:")
        self.addCleanup(store.close)
        store.create_job(company_id=None, job_type="prune_audit_logs", payload={})
        now = datetime.now(timezone.utc) - timedelta(seconds=120)
        # A tag in the future must read as skew, not as a healthy age of zero.
        stats = store.queue_stats(now=now)
        self.assertLess(stats["oldest_queued_age_seconds"], 0)


if __name__ == "__main__":
    unittest.main()
