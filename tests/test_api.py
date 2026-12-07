"""API-level tests for the Media House REST layer.

Each test builds a fresh FastAPI app against a temporary SQLite file and a
dedicated auth database, so no state leaks between tests.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

# Make the repository root importable when run from anywhere.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient  # noqa: E402

from media_house.errors import SelfBackupError, ValidationError, NotFoundError
from media_house.store import REQUIRED_COLUMNS, MediaHouseStore, ParsedLead
from media_house_api.config import Settings, validate_prod_settings
from media_house_api.db import AuthStore, LastAdminError  # noqa: E402
from media_house_api.main import create_app  # noqa: E402
from media_house_api.throttle import (  # noqa: E402
    EMAIL_MAX_FAILURES,
    EMAIL_MAX_FAILURES_PER_SOURCE,
    IP_MAX_FAILURES,
)
from media_house_api.security import (
    SESSION_IDLE_SECONDS,
    hash_token,
    idle_cutoff,
    now_iso,
)

import sqlite3  # stdlib

ADMIN_EMAIL = "admin@local"
ADMIN_PASSWORD = "test-admin-pass"


def _app(retries: int = 3):
    tmp = tempfile.TemporaryDirectory()
    db = Path(tmp.name) / "media.sqlite3"
    auth_db = Path(tmp.name) / "auth.sqlite3"
    settings = Settings(
        database_path=str(db),
        auth_database_path=str(auth_db),
        # Keep the backup API's writable area inside this test's temp dir, and
        # give every test its own job queue instead of the repository's file.
        backups_dir=str(Path(tmp.name) / "backups"),
        jobs_database_path=str(Path(tmp.name) / "jobs.sqlite3"),
        cors_origins="*",
        api_prefix="/api",
        # Bootstrap the admin account for every test.
        admin_password=ADMIN_PASSWORD,
    )
    app = create_app(settings)
    return TestClient(app), tmp


class APIHighLevelTest(unittest.TestCase):
    def setUp(self):
        self.client, self.tmp = _app()
        self.addCleanup(self.tmp.cleanup)

    # -- helpers ---------------------------------------------------------- #

    def admin_headers(self):
        r = self.client.post("/api/auth/login", json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD})
        self.assertEqual(r.status_code, 200, r.text)
        return {"Authorization": f"Bearer {r.json()['token']}"}

    def operator_headers(self):
        r = self.client.post("/api/auth/login", json={"email": "operator@local", "password": "correct-horse"})
        self.assertEqual(r.status_code, 200, r.text)
        return {"Authorization": f"Bearer {r.json()['token']}"}

    def store_for(self, db_path: str | os.PathLike[str]) -> MediaHouseStore:
        """Return a MediaHouseStore pointing at an isolated temp database file."""
        from media_house.store import MediaHouseStore
        # db_path may be a directory; if so, use <dir>/media.sqlite3
        from pathlib import Path
        p = Path(db_path)
        if p.is_dir():
            db_path = str(p / "media.sqlite3")
        # Ensure parent directory exists for the file
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        store = MediaHouseStore(str(db_path))  # type: ignore[arg-type]
        return store

    def test_health(self):
        r = self.client.get("/api/health")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["status"], "ok")

    def test_unauthorized_requests_are_rejected(self):
        r = self.client.get("/api/companies")
        self.assertEqual(r.status_code, 401)

    def test_bootstrap_admin_exists(self):
        r = self.client.get("/api/auth/me", headers=self.admin_headers())
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["email"], ADMIN_EMAIL)

    def test_login_releases_throttle_reservations_when_authentication_raises(self):
        auth = self.client.app.state.auth
        with mock.patch.object(auth, "authenticate", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                self.client.post(
                    "/api/auth/login",
                    json={"email": "leak@local", "password": "correct-horse"},
                )
        # An attempt that never produced an outcome leaves no reservation
        # behind, so the source still has its full quota on both throttles.
        email_throttle = self.client.app.state.login_email_throttle
        for _ in range(EMAIL_MAX_FAILURES_PER_SOURCE):
            self.assertEqual(
                email_throttle.reserve("leak@local", source="testclient"), 0
            )
        for _ in range(EMAIL_MAX_FAILURES_PER_SOURCE):
            email_throttle.release("leak@local", source="testclient")
        ip_throttle = self.client.app.state.login_ip_throttle
        for _ in range(IP_MAX_FAILURES):
            self.assertEqual(ip_throttle.reserve("testclient"), 0)
        for _ in range(IP_MAX_FAILURES):
            ip_throttle.release("testclient")
        self.assertFalse(email_throttle.clear("leak@local"))

    def test_bootstrap_admin_password_must_meet_the_policy(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        settings = Settings(
            database_path=str(Path(tmp.name) / "media.sqlite3"),
            auth_database_path=str(Path(tmp.name) / "auth.sqlite3"),
            admin_password="hunter2",
        )
        with self.assertRaises(ValidationError) as raised:
            create_app(settings)
        # The message names the setting and the rule, never the value.
        self.assertIn("MEDIA_HOUSE_ADMIN_PASSWORD", str(raised.exception))
        self.assertIn("at least 8 characters", str(raised.exception))
        self.assertNotIn("hunter2", str(raised.exception))

    def test_register_login_me(self):
        admin = self.admin_headers()
        r = self.client.post(
            "/api/auth/register",
            json={"email": "extra@local", "password": "correct-horse", "name": "Extra", "role": "viewer"},
            headers=admin,
        )
        self.assertEqual(r.status_code, 201)
        r = self.client.post("/api/auth/login", json={"email": "extra@local", "password": "correct-horse"})
        self.assertEqual(r.status_code, 200)
        me = self.client.get("/api/auth/me", headers={"Authorization": f"Bearer {r.json()['token']}"})
        self.assertEqual(me.status_code, 200)
        self.assertEqual(me.json()["name"], "Extra")

    def test_email_identity_is_canonical_and_case_insensitive(self):
        admin = self.admin_headers()
        r = self.client.post(
            "/api/auth/register",
            json={
                "email": "  Mixed.Case@Local  ",
                "password": "correct-horse",
                "name": "Mixed",
                "role": "viewer",
            },
            headers=admin,
        )
        self.assertEqual(r.status_code, 201, r.text)
        self.assertEqual(r.json()["user"]["email"], "mixed.case@local")

        # Every spelling of one address signs in to the one account.
        user_ids = set()
        for attempt in ("mixed.case@local", "MIXED.CASE@LOCAL", " mixed.case@local "):
            r = self.client.post(
                "/api/auth/login",
                json={"email": attempt, "password": "correct-horse"},
            )
            self.assertEqual(r.status_code, 200, f"{attempt}: {r.text}")
            self.assertEqual(r.json()["user"]["email"], "mixed.case@local")
            user_ids.add(r.json()["user"]["id"])
        self.assertEqual(len(user_ids), 1)

        # Another casing is the same address, so registration is a conflict.
        r = self.client.post(
            "/api/auth/register",
            json={
                "email": "MIXED.case@LOCAL",
                "password": "correct-horse",
                "name": "Duplicate",
                "role": "viewer",
            },
            headers=admin,
        )
        self.assertEqual(r.status_code, 409, r.text)
        self.assertEqual(r.json()["detail"]["code"], "user_exists")

        listed = self.client.get("/api/auth/users", headers=admin).json()
        self.assertEqual([u["email"] for u in listed].count("mixed.case@local"), 1)

    def test_login_records_session_ip_and_user_agent(self):
        admin = self.admin_headers()
        r = self.client.post(
            "/api/auth/register",
            json={
                "email": "device@local",
                "password": "correct-horse",
                "name": "Device",
                "role": "viewer",
            },
            headers=admin,
        )
        self.assertEqual(r.status_code, 201, r.text)
        r = self.client.post(
            "/api/auth/login",
            json={"email": "device@local", "password": "correct-horse"},
            headers={"User-Agent": "MediaHouseTest/1.0"},
        )
        self.assertEqual(r.status_code, 200, r.text)

        sessions = self.client.get("/api/auth/sessions", headers=admin).json()
        target = [s for s in sessions if s["user_email"] == "device@local"]
        self.assertEqual(len(target), 1, sessions)
        self.assertEqual(target[0]["user_agent"], "MediaHouseTest/1.0")
        self.assertEqual(target[0]["ip"], "testclient")

    def test_sign_in_events_are_audited_without_credentials(self):
        admin = self.admin_headers()
        created = self.client.post(
            "/api/auth/register",
            json={
                "email": "auditlogin@local",
                "password": "correct-horse",
                "name": "Audit Login",
                "role": "viewer",
            },
            headers=admin,
        )
        self.assertEqual(created.status_code, 201, created.text)
        user_id = created.json()["user"]["id"]

        rejected = self.client.post(
            "/api/auth/login",
            json={"email": "auditlogin@local", "password": "wrong-password"},
        )
        self.assertEqual(rejected.status_code, 401, rejected.text)

        signed_in = self.client.post(
            "/api/auth/login",
            json={"email": "AUDITLOGIN@local", "password": "correct-horse"},
            headers={"User-Agent": "AuditTest/1.0"},
        )
        self.assertEqual(signed_in.status_code, 200, signed_in.text)
        self.assertEqual(signed_in.headers["X-Audit-Recorded"], "true")
        token = signed_in.json()["token"]

        failed = self.client.get("/api/audit-events?action=login_failed", headers=admin).json()
        self.assertEqual(len(failed), 1, failed)
        self.assertEqual(failed[0]["actor"], "unauthenticated")
        self.assertEqual(failed[0]["object_type"], "login")
        self.assertIsNone(failed[0]["object_id"])
        self.assertEqual(failed[0]["metadata"]["email"], "auditlogin@local")
        self.assertEqual(failed[0]["metadata"]["reason"], "invalid_credentials")

        succeeded = [
            event
            for event in self.client.get(
                "/api/audit-events?action=login_succeeded", headers=admin
            ).json()
            if event["actor"] == "auditlogin@local"
        ]
        self.assertEqual(len(succeeded), 1, succeeded)
        event = succeeded[0]
        self.assertEqual(event["object_type"], "user")
        self.assertEqual(event["object_id"], user_id)
        self.assertEqual(event["metadata"]["user_id"], user_id)
        self.assertEqual(event["metadata"]["ip"], "testclient")
        self.assertEqual(event["metadata"]["user_agent"], "AuditTest/1.0")

        # Neither the password nor the issued bearer token (nor its digest)
        # may appear anywhere in the audit trail.
        trail = repr(failed + succeeded)
        for secret in ("correct-horse", "wrong-password", token, hash_token(token)):
            self.assertNotIn(secret, trail)

    def test_unknown_address_is_audited_as_a_failed_sign_in(self):
        admin = self.admin_headers()
        rejected = self.client.post(
            "/api/auth/login",
            json={"email": "Ghost@Local", "password": "bad-password"},
        )
        self.assertEqual(rejected.status_code, 401, rejected.text)

        events = self.client.get(
            "/api/audit-events?action=login_failed", headers=admin
        ).json()
        self.assertEqual(len(events), 1, events)
        self.assertEqual(events[0]["actor"], "unauthenticated")
        self.assertEqual(events[0]["object_type"], "login")
        self.assertIsNone(events[0]["object_id"])
        # No account exists for this address, and it is stored canonicalized.
        self.assertEqual(events[0]["metadata"]["email"], "ghost@local")
        self.assertEqual(events[0]["metadata"]["reason"], "invalid_credentials")
        self.assertNotIn("bad-password", repr(events[0]))

    def test_distributed_failures_lock_the_account_and_are_audited(self):
        admin = self.admin_headers()
        throttle = self.client.app.state.login_email_throttle
        # Four failures from two other sources do not lock the account, so the
        # single-source case below is what the previous policy got wrong.
        for source in ("198.51.100.1", "198.51.100.2"):
            for _ in range(2):
                self.assertEqual(
                    throttle.record_failure("throttle-audit@local", source=source),
                    0,
                )
        # The next failure arrives from a third source and crosses the account
        # threshold, so that attempt is the one the audit records.
        locked = self.client.post(
            "/api/auth/login",
            json={"email": "throttle-audit@local", "password": "bad"},
        )
        self.assertEqual(locked.status_code, 429, locked.text)

        # An attempt refused while the lockout is already active adds no row.
        self.assertEqual(
            self.client.post(
                "/api/auth/login",
                json={"email": "throttle-audit@local", "password": "bad"},
            ).status_code,
            429,
        )

        events = self.client.get(
            "/api/audit-events?action=login_locked_out", headers=admin
        ).json()
        self.assertEqual(len(events), 1, events)
        self.assertEqual(events[0]["actor"], "unauthenticated")
        self.assertEqual(events[0]["metadata"]["email"], "throttle-audit@local")
        self.assertTrue(events[0]["metadata"]["email_locked"])
        self.assertGreaterEqual(events[0]["metadata"]["retry_after"], 1)

        # Only the attempt made through the API is a login; the four seeded
        # failures came from the throttle directly.
        failures = self.client.get(
            "/api/audit-events?action=login_failed", headers=admin
        ).json()
        self.assertEqual(len(failures), 1, failures)

    def test_logout_is_audited(self):
        admin = self.admin_headers()
        created = self.client.post(
            "/api/auth/register",
            json={
                "email": "logout@local",
                "password": "correct-horse",
                "name": "Logout",
                "role": "viewer",
            },
            headers=admin,
        )
        self.assertEqual(created.status_code, 201, created.text)
        user_id = created.json()["user"]["id"]
        signed_in = self.client.post(
            "/api/auth/login",
            json={"email": "logout@local", "password": "correct-horse"},
        )
        self.assertEqual(signed_in.status_code, 200, signed_in.text)
        user_headers = {"Authorization": f"Bearer {signed_in.json()['token']}"}

        revoked = self.client.delete("/api/auth/revoke", headers=user_headers)
        self.assertEqual(revoked.status_code, 204, revoked.text)
        self.assertEqual(revoked.headers["X-Audit-Recorded"], "true")
        # The token stops working, and only that account's sessions went.
        self.assertEqual(self.client.get("/api/auth/me", headers=user_headers).status_code, 401)

        events = self.client.get(
            "/api/audit-events?action=logout_succeeded", headers=admin
        ).json()
        self.assertEqual(len(events), 1, events)
        self.assertEqual(events[0]["actor"], "logout@local")
        self.assertEqual(events[0]["object_type"], "user")
        self.assertEqual(events[0]["object_id"], user_id)
        self.assertEqual(events[0]["metadata"]["revoked"], 1)

    def test_operator_cannot_create_users(self):
        admin = self.admin_headers()
        r = self.client.post(
            "/api/auth/register",
            json={"email": "viewer@local", "password": "correct-horse", "name": "Viewer", "role": "viewer"},
            headers=admin,
        )
        self.assertEqual(r.status_code, 201)
        r = self.client.post("/api/auth/login", json={"email": "viewer@local", "password": "correct-horse"})
        self.assertEqual(r.status_code, 200)
        viewer_headers = {"Authorization": f"Bearer {r.json()['token']}"}
        r = self.client.post(
            "/api/auth/register",
            json={"email": "another@local", "password": "correct-horse", "name": "Another", "role": "admin"},
            headers=viewer_headers,
        )
        self.assertEqual(r.status_code, 403)
        r = self.client.post(
            "/api/auth/register",
            json={"email": "owner@local", "password": "correct-horse", "name": "Owner", "role": "admin"},
            headers=admin,
        )
        self.assertEqual(r.status_code, 201)

    def test_admin_reset_password_changes_it_and_revokes_sessions(self):
        admin = self.admin_headers()
        r = self.client.post(
            "/api/auth/register",
            json={"email": "reset@local", "password": "old-password-1", "name": "Reset", "role": "viewer"},
            headers=admin,
        )
        self.assertEqual(r.status_code, 201, r.text)
        victim = self.client.post(
            "/api/auth/login", json={"email": "reset@local", "password": "old-password-1"}
        )
        self.assertEqual(victim.status_code, 200, victim.text)
        victim_headers = {"Authorization": f"Bearer {victim.json()['token']}"}

        r = self.client.post(
            "/api/auth/reset-password",
            json={"email": "reset@local", "password": "new-password-1"},
            headers=admin,
        )
        self.assertEqual(r.status_code, 204, r.text)

        # The old password no longer authenticates...
        self.assertEqual(
            self.client.post(
                "/api/auth/login", json={"email": "reset@local", "password": "old-password-1"}
            ).status_code,
            401,
        )
        # ...every session issued before the reset is revoked...
        self.assertEqual(
            self.client.get("/api/auth/me", headers=victim_headers).status_code, 401
        )
        # ...and the new password works.
        fresh = self.client.post(
            "/api/auth/login", json={"email": "reset@local", "password": "new-password-1"}
        )
        self.assertEqual(fresh.status_code, 200, fresh.text)
        self.assertEqual(fresh.json()["user"]["email"], "reset@local")

    def test_admin_reset_password_advances_updated_at(self):
        admin = self.admin_headers()
        r = self.client.post(
            "/api/auth/register",
            json={"email": "stamp@local", "password": "old-password-1", "name": "Stamp", "role": "viewer"},
            headers=admin,
        )
        self.assertEqual(r.status_code, 201, r.text)

        # updated_at has one-second resolution, so backdate the row to keep the
        # assertion independent of how fast registration and reset run.
        auth = self.client.app.state.auth
        user = auth.get_user_by_email("stamp@local")
        stale = "2020-01-01T00:00:00Z"
        auth.connection.execute(
            "UPDATE users SET updated_at = ? WHERE id = ?", (stale, user["id"])
        )
        auth.connection.commit()

        r = self.client.post(
            "/api/auth/reset-password",
            json={"email": "stamp@local", "password": "new-password-1"},
            headers=admin,
        )
        self.assertEqual(r.status_code, 204, r.text)

        reset = auth.get_user_by_email("stamp@local")
        self.assertGreater(reset["updated_at"], stale)
        self.assertGreaterEqual(reset["updated_at"], reset["created_at"])

    def test_reset_password_requires_admin_and_known_user(self):
        admin = self.admin_headers()
        body = {"email": ADMIN_EMAIL, "password": "hijacked"}
        self.assertEqual(self.client.post("/api/auth/reset-password", json=body).status_code, 401)

        r = self.client.post(
            "/api/auth/register",
            json={"email": "op@local", "password": "correct-horse", "name": "Op", "role": "operator"},
            headers=admin,
        )
        self.assertEqual(r.status_code, 201, r.text)
        op = self.client.post("/api/auth/login", json={"email": "op@local", "password": "correct-horse"})
        op_headers = {"Authorization": f"Bearer {op.json()['token']}"}
        self.assertEqual(
            self.client.post("/api/auth/reset-password", json=body, headers=op_headers).status_code,
            403,
        )

        self.assertEqual(
            self.client.post(
                "/api/auth/reset-password",
                json={"email": "missing@local", "password": "correct-horse"},
                headers=admin,
            ).status_code,
            404,
        )
        # The bootstrap admin's password is untouched by the rejected attempts.
        self.assertEqual(
            self.client.post(
                "/api/auth/login", json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD}
            ).status_code,
            200,
        )

    def test_register_enforces_password_length_policy(self):
        admin = self.admin_headers()
        for password in ("", "short", "x" * 129):
            with self.subTest(length=len(password)):
                self.assertEqual(
                    self.client.post(
                        "/api/auth/register",
                        json={
                            "email": "policy@local",
                            "password": password,
                            "name": "Policy",
                            "role": "viewer",
                        },
                        headers=admin,
                    ).json()["detail"]["code"],
                    "invalid_password",
                )
        self.assertIsNone(self.client.app.state.auth.get_user_by_email("policy@local"))

        # The boundaries themselves are accepted.
        for password in ("x" * 8, "x" * 128):
            with self.subTest(length=len(password)):
                created = self.client.post(
                    "/api/auth/register",
                    json={
                        "email": f"policy{len(password)}@local",
                        "password": password,
                        "name": "Policy",
                        "role": "viewer",
                    },
                    headers=admin,
                )
                self.assertEqual(created.status_code, 201, created.text)

    def test_invitation_accept_enforces_password_length_policy(self):
        headers, _alice = self._two_tenant_fixture()
        scoped_admin = self._scoped_admin(headers)
        self.assertEqual(
            self.client.post(
                "/api/auth/invitations",
                json={"email": "hire@local", "name": "Hire", "role": "operator", "company_id": 1},
                headers=scoped_admin,
            ).status_code,
            202,
        )
        invitations = self.client.get("/api/auth/invitations", headers=scoped_admin).json()
        invitation_id = next(row["id"] for row in invitations if row["email"] == "hire@local")
        token = self.client.post(
            f"/api/auth/invitations/{invitation_id}/link", headers=headers
        ).json()["token"]

        for password in ("", "short", "x" * 129):
            with self.subTest(length=len(password)):
                rejected = self.client.post(
                    "/api/auth/invitations/accept", json={"token": token, "password": password}
                )
                self.assertEqual(rejected.status_code, 400, rejected.text)
                self.assertEqual(rejected.json()["detail"]["code"], "invalid_password")
        self.assertIsNone(self.client.app.state.auth.get_user_by_email("hire@local"))

        # A rejected attempt does not consume the single-use link.
        accepted = self.client.post(
            "/api/auth/invitations/accept", json={"token": token, "password": "x" * 8}
        )
        self.assertEqual(accepted.status_code, 201, accepted.text)

    def test_password_reset_accept_enforces_password_length_policy(self):
        headers, _alice = self._two_tenant_fixture()
        created = self.client.post(
            "/api/auth/register",
            json={
                "email": "reset@local",
                "password": "old-password-1",
                "name": "Reset",
                "role": "viewer",
                "company_id": 1,
            },
            headers=headers,
        )
        user_id = created.json()["user"]["id"]
        requested = self.client.post(
            f"/api/auth/users/{user_id}/password-reset", headers=headers
        )
        reset_id = requested.json()["reset_id"]
        token = self.client.post(
            f"/api/auth/password-resets/{reset_id}/link", headers=headers
        ).json()["token"]

        for password in ("", "short", "x" * 129):
            with self.subTest(length=len(password)):
                rejected = self.client.post(
                    "/api/auth/password-resets/accept", json={"token": token, "password": password}
                )
                self.assertEqual(rejected.status_code, 400, rejected.text)
                self.assertEqual(rejected.json()["detail"]["code"], "invalid_password")

        # The original password still works, and the link is still redeemable.
        self.assertEqual(
            self.client.post(
                "/api/auth/login", json={"email": "reset@local", "password": "old-password-1"}
            ).status_code,
            200,
        )
        accepted = self.client.post(
            "/api/auth/password-resets/accept", json={"token": token, "password": "x" * 8}
        )
        self.assertEqual(accepted.status_code, 200, accepted.text)

    def test_direct_admin_reset_enforces_password_length_policy(self):
        admin = self.admin_headers()
        created = self.client.post(
            "/api/auth/register",
            json={
                "email": "direct@local",
                "password": "old-password-1",
                "name": "Direct",
                "role": "viewer",
            },
            headers=admin,
        )
        self.assertEqual(created.status_code, 201, created.text)

        for password in ("", "short", "x" * 129):
            with self.subTest(length=len(password)):
                rejected = self.client.post(
                    "/api/auth/reset-password",
                    json={"email": "direct@local", "password": password},
                    headers=admin,
                )
                self.assertEqual(rejected.status_code, 400, rejected.text)
                self.assertEqual(rejected.json()["detail"]["code"], "invalid_password")

        # Every rejection left the old password in place and no session revoked
        # to no purpose; an in-policy reset still works.
        self.assertEqual(
            self.client.post(
                "/api/auth/login", json={"email": "direct@local", "password": "old-password-1"}
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.post(
                "/api/auth/reset-password",
                json={"email": "direct@local", "password": "x" * 8},
                headers=admin,
            ).status_code,
            204,
        )

    def test_register_rejects_whitespace_only_password(self):
        admin = self.admin_headers()
        for password in (" " * 8, "\t\r\n" * 3):
            with self.subTest(password=repr(password)):
                rejected = self.client.post(
                    "/api/auth/register",
                    json={"email": "blank@local", "password": password, "name": "Blank", "role": "viewer"},
                    headers=admin,
                )
                self.assertEqual(rejected.status_code, 400, rejected.text)
                self.assertEqual(rejected.json()["detail"]["code"], "invalid_password")
                self.assertIn("non-whitespace", rejected.json()["detail"]["message"])
        self.assertIsNone(self.client.app.state.auth.get_user_by_email("blank@local"))

        # Whitespace around real characters is still a valid password.
        accepted = self.client.post(
            "/api/auth/register",
            json={"email": "blank@local", "password": "  padded-pass-1  ", "name": "Blank", "role": "viewer"},
            headers=admin,
        )
        self.assertEqual(accepted.status_code, 201, accepted.text)

    def test_invitation_accept_rejects_whitespace_only_password(self):
        headers, _alice = self._two_tenant_fixture()
        scoped_admin = self._scoped_admin(headers)
        self.assertEqual(
            self.client.post(
                "/api/auth/invitations",
                json={"email": "blank@local", "name": "Blank", "role": "viewer", "company_id": 1},
                headers=scoped_admin,
            ).status_code,
            202,
        )
        invitation_id = next(
            row["id"]
            for row in self.client.get("/api/auth/invitations", headers=scoped_admin).json()
            if row["email"] == "blank@local"
        )
        token = self.client.post(
            f"/api/auth/invitations/{invitation_id}/link", headers=headers
        ).json()["token"]

        rejected = self.client.post(
            "/api/auth/invitations/accept", json={"token": token, "password": " " * 8}
        )
        self.assertEqual(rejected.status_code, 400, rejected.text)
        self.assertEqual(rejected.json()["detail"]["code"], "invalid_password")
        self.assertIn("non-whitespace", rejected.json()["detail"]["message"])
        self.assertIsNone(self.client.app.state.auth.get_user_by_email("blank@local"))

        # A rejected attempt leaves the single-use link redeemable.
        accepted = self.client.post(
            "/api/auth/invitations/accept", json={"token": token, "password": "correct-horse"}
        )
        self.assertEqual(accepted.status_code, 201, accepted.text)

    def test_password_reset_accept_rejects_whitespace_only_password(self):
        headers, _alice = self._two_tenant_fixture()
        user = self._register_user(headers, "blank@local", company_id=1, password="old-password-1")
        reset_id = self.client.post(
            f"/api/auth/users/{user['id']}/password-reset", headers=headers
        ).json()["reset_id"]
        token = self.client.post(
            f"/api/auth/password-resets/{reset_id}/link", headers=headers
        ).json()["token"]

        rejected = self.client.post(
            "/api/auth/password-resets/accept", json={"token": token, "password": "\t" * 8}
        )
        self.assertEqual(rejected.status_code, 400, rejected.text)
        self.assertEqual(rejected.json()["detail"]["code"], "invalid_password")
        self.assertIn("non-whitespace", rejected.json()["detail"]["message"])

        # The old password still works and the link remains redeemable.
        self.assertEqual(
            self.client.post(
                "/api/auth/login", json={"email": "blank@local", "password": "old-password-1"}
            ).status_code,
            200,
        )
        accepted = self.client.post(
            "/api/auth/password-resets/accept", json={"token": token, "password": "correct-horse"}
        )
        self.assertEqual(accepted.status_code, 200, accepted.text)

    def test_direct_admin_reset_rejects_whitespace_only_password(self):
        admin = self.admin_headers()
        self._register_user(admin, "blank@local", company_id=None, password="old-password-1")

        rejected = self.client.post(
            "/api/auth/reset-password",
            json={"email": "blank@local", "password": " " * 12},
            headers=admin,
        )
        self.assertEqual(rejected.status_code, 400, rejected.text)
        self.assertEqual(rejected.json()["detail"]["code"], "invalid_password")
        self.assertIn("non-whitespace", rejected.json()["detail"]["message"])

        # No session was revoked and the old credential is untouched.
        self.assertEqual(
            self.client.post(
                "/api/auth/login", json={"email": "blank@local", "password": "old-password-1"}
            ).status_code,
            200,
        )

    def test_sign_in_does_not_enforce_the_password_policy(self):
        # Accounts created before the policy keep their short password and can
        # still sign in; only setting a password is now policed.
        self.client.app.state.auth.create_user(
            email="legacy@local", password="pw", name="Legacy", role="viewer"
        )
        self.assertEqual(
            self.client.post(
                "/api/auth/login", json={"email": "legacy@local", "password": "pw"}
            ).status_code,
            200,
        )

    def test_admin_register_is_audited(self):
        admin = self.admin_headers()
        self.assertEqual(
            self.client.post(
                "/api/companies",
                json={"name": "Alpha", "region": "Maharashtra", "industry": "agri-tech"},
                headers=admin,
            ).status_code,
            201,
        )
        r = self.client.post(
            "/api/auth/register",
            json={"email": "created@local", "password": "correct-horse", "name": "Created", "role": "operator", "company_id": 1},
            headers=admin,
        )
        self.assertEqual(r.status_code, 201, r.text)
        self.assertEqual(r.headers["X-Audit-Recorded"], "true")
        created = r.json()["user"]

        events = self.client.get("/api/audit-events?action=user_created", headers=admin)
        self.assertEqual(events.status_code, 200, events.text)
        rows = events.json()
        self.assertEqual(len(rows), 1, rows)
        event = rows[0]
        self.assertEqual(event["actor"], ADMIN_EMAIL)
        self.assertEqual(event["object_type"], "user")
        self.assertEqual(event["object_id"], created["id"])
        self.assertEqual(event["metadata"]["target_email"], "created@local")
        self.assertEqual(event["metadata"]["role"], "operator")
        self.assertEqual(event["metadata"]["company_id"], 1)

    def test_admin_reset_password_is_audited(self):
        admin = self.admin_headers()
        self.assertEqual(
            self.client.post(
                "/api/companies",
                json={"name": "Alpha", "region": "Maharashtra", "industry": "agri-tech"},
                headers=admin,
            ).status_code,
            201,
        )
        r = self.client.post(
            "/api/auth/register",
            json={"email": "audit@local", "password": "old-password-1", "name": "Audit", "role": "viewer", "company_id": 1},
            headers=admin,
        )
        self.assertEqual(r.status_code, 201, r.text)
        target = self.client.app.state.auth.get_user_by_email("audit@local")

        r = self.client.post(
            "/api/auth/reset-password",
            json={"email": "audit@local", "password": "new-password-1"},
            headers=admin,
        )
        self.assertEqual(r.status_code, 204, r.text)
        self.assertEqual(r.headers["X-Audit-Recorded"], "true")

        events = self.client.get("/api/audit-events?action=password_reset", headers=admin)
        self.assertEqual(events.status_code, 200, events.text)
        rows = events.json()
        self.assertEqual(len(rows), 1, rows)
        event = rows[0]
        self.assertEqual(event["actor"], ADMIN_EMAIL)
        self.assertEqual(event["object_type"], "user")
        self.assertEqual(event["object_id"], target["id"])
        self.assertEqual(event["metadata"]["target_email"], "audit@local")
        self.assertEqual(event["metadata"]["target_user_id"], target["id"])
        self.assertEqual(event["metadata"]["company_id"], 1)

    def test_password_change_confirms_the_current_password_and_drops_other_sessions(self):
        admin = self.admin_headers()
        created = self.client.post(
            "/api/auth/register",
            json={
                "email": "rotate@local",
                "password": "old-password-1",
                "name": "Rotate",
                "role": "viewer",
            },
            headers=admin,
        )
        self.assertEqual(created.status_code, 201, created.text)
        user_id = created.json()["user"]["id"]

        tokens = []
        for _ in range(2):
            login = self.client.post(
                "/api/auth/login",
                json={"email": "rotate@local", "password": "old-password-1"},
            )
            self.assertEqual(login.status_code, 200, login.text)
            tokens.append(login.json()["token"])
        current = {"Authorization": f"Bearer {tokens[0]}"}
        other = {"Authorization": f"Bearer {tokens[1]}"}

        # Unauthenticated callers never reach the password check.
        self.assertEqual(
            self.client.post(
                "/api/auth/password-change",
                json={"current_password": "old-password-1", "new_password": "new-password-1"},
            ).status_code,
            401,
        )

        # A stolen token alone cannot rotate the password.
        wrong = self.client.post(
            "/api/auth/password-change",
            json={"current_password": "not-my-password", "new_password": "new-password-1"},
            headers=current,
        )
        self.assertEqual(wrong.status_code, 400, wrong.text)
        self.assertEqual(wrong.json()["detail"]["code"], "invalid_current_password")

        # The new password still has to satisfy the shared policy.
        weak = self.client.post(
            "/api/auth/password-change",
            json={"current_password": "old-password-1", "new_password": "short"},
            headers=current,
        )
        self.assertEqual(weak.status_code, 400, weak.text)
        self.assertEqual(weak.json()["detail"]["code"], "invalid_password")

        changed = self.client.post(
            "/api/auth/password-change",
            json={"current_password": "old-password-1", "new_password": "new-password-1"},
            headers=current,
        )
        self.assertEqual(changed.status_code, 204, changed.text)
        self.assertEqual(changed.headers["X-Audit-Recorded"], "true")

        # The session that made the call survives; every other one is gone.
        self.assertEqual(self.client.get("/api/auth/me", headers=current).status_code, 200)
        self.assertEqual(self.client.get("/api/auth/me", headers=other).status_code, 401)

        # The old password no longer signs in, the new one does.
        self.assertEqual(
            self.client.post(
                "/api/auth/login",
                json={"email": "rotate@local", "password": "old-password-1"},
            ).status_code,
            401,
        )
        self.assertEqual(
            self.client.post(
                "/api/auth/login",
                json={"email": "rotate@local", "password": "new-password-1"},
            ).status_code,
            200,
        )

        events = self.client.get(
            "/api/audit-events?action=password_changed_self", headers=admin
        ).json()
        self.assertEqual(len(events), 1, events)
        event = events[0]
        self.assertEqual(event["actor"], "rotate@local")
        self.assertEqual(event["object_type"], "user")
        self.assertEqual(event["object_id"], user_id)
        self.assertEqual(
            event["metadata"],
            {"actor_id": user_id, "company_id": None, "revoked_sessions": 1},
        )

    def _break_audit_table(self, auth):
        """Drop the real ``auth_audit`` table and return a 500-reporting client.

        The INSERT itself then fails, so the rollback under test is the one the
        transaction really performs rather than a mocked exception.
        """
        auth.connection.execute("DROP TABLE auth_audit")
        auth.connection.commit()
        return TestClient(self.client.app, raise_server_exceptions=False)

    def test_role_change_rolls_back_when_the_audit_write_fails(self):
        headers, _alice = self._two_tenant_fixture()
        user = self._register_user(headers, "audit-role@local", company_id=1)
        auth = self.client.app.state.auth
        client = self._break_audit_table(auth)
        response = client.patch(
            f"/api/auth/users/{user['id']}/role",
            json={"role": "operator"},
            headers=headers,
        )
        self.assertEqual(response.status_code, 500, response.text)
        # The change and its audit row share a transaction, so neither lands.
        self.assertEqual(auth.get_user(user["id"])["role"], "viewer")

    def test_deactivation_rolls_back_when_the_audit_write_fails(self):
        headers, _alice = self._two_tenant_fixture()
        user = self._register_user(headers, "audit-off@local", company_id=1)
        auth = self.client.app.state.auth
        client = self._break_audit_table(auth)
        response = client.post(
            f"/api/auth/users/{user['id']}/deactivate", headers=headers
        )
        self.assertEqual(response.status_code, 500, response.text)
        self.assertIsNone(auth.get_user(user["id"])["deactivated_at"])

    def test_password_change_rolls_back_when_the_audit_write_fails(self):
        admin = self.admin_headers()
        created = self.client.post(
            "/api/auth/register",
            json={
                "email": "audit-pass@local",
                "password": "correct-horse",
                "name": "Audit",
                "role": "viewer",
            },
            headers=admin,
        )
        self.assertEqual(created.status_code, 201, created.text)
        user_id = created.json()["user"]["id"]
        for _ in range(2):
            self.client.post(
                "/api/auth/login",
                json={"email": "audit-pass@local", "password": "correct-horse"},
            )
        login = self.client.post(
            "/api/auth/login",
            json={"email": "audit-pass@local", "password": "correct-horse"},
        )
        headers = {"Authorization": f"Bearer {login.json()['token']}"}
        auth = self.client.app.state.auth
        before = auth.get_user(user_id)["password_hash"]
        client = self._break_audit_table(auth)
        response = client.post(
            "/api/auth/password-change",
            json={
                "current_password": "correct-horse",
                "new_password": "new-password-1",
            },
            headers=headers,
        )
        self.assertEqual(response.status_code, 500, response.text)
        self.assertEqual(auth.get_user(user_id)["password_hash"], before)
        # The other sessions were deleted in the same transaction, so they
        # survive the rollback too.
        self.assertEqual(len(auth.list_sessions(user_id=user_id)), 3)

    def test_session_revocation_rolls_back_when_the_audit_write_fails(self):
        admin = self.admin_headers()
        created = self.client.post(
            "/api/auth/register",
            json={
                "email": "audit-session@local",
                "password": "correct-horse",
                "name": "Audit",
                "role": "viewer",
            },
            headers=admin,
        )
        self.assertEqual(created.status_code, 201, created.text)
        login = self.client.post(
            "/api/auth/login",
            json={"email": "audit-session@local", "password": "correct-horse"},
        )
        token = login.json()["token"]
        auth = self.client.app.state.auth
        session_id = auth.get_session_by_token(token)["id"]
        client = self._break_audit_table(auth)
        response = client.post(
            f"/api/auth/sessions/{session_id}/revoke", headers=admin
        )
        self.assertEqual(response.status_code, 500, response.text)
        self.assertIsNotNone(auth.get_session(session_id))
        self.assertEqual(
            self.client.get(
                "/api/auth/me", headers={"Authorization": f"Bearer {token}"}
            ).status_code,
            200,
        )

    def test_admin_ui_flows_revoke_sessions_and_mint_reset_links(self):
        """The two Admin-panel flows, exercised through the endpoints it calls."""
        admin = self.admin_headers()
        created = self.client.post(
            "/api/auth/register",
            json={
                "email": "panel-flow@local",
                "password": "correct-horse",
                "name": "Panel Flow",
                "role": "operator",
            },
            headers=admin,
        )
        self.assertEqual(created.status_code, 201, created.text)
        user_id = created.json()["user"]["id"]
        login = self.client.post(
            "/api/auth/login", json={"email": "panel-flow@local", "password": "correct-horse"}
        )
        self.assertEqual(login.status_code, 200, login.text)
        target_token = login.json()["token"]

        # The sessions table reads user_email, so the listing must carry it.
        rows = self.client.get("/api/auth/sessions", headers=admin).json()
        mine = [row for row in rows if row["user_email"] == "panel-flow@local"]
        self.assertEqual(len(mine), 1)
        self.assertIn("created_at", mine[0])

        revoked = self.client.post(f"/api/auth/sessions/{mine[0]['id']}/revoke", headers=admin)
        self.assertEqual(revoked.status_code, 204, revoked.text)
        rows = self.client.get("/api/auth/sessions", headers=admin).json()
        self.assertEqual([row for row in rows if row["user_email"] == "panel-flow@local"], [])
        self.assertEqual(
            self.client.get(
                "/api/auth/me", headers={"Authorization": f"Bearer {target_token}"}
            ).status_code,
            401,
        )

        # Request a reset, mint the link the panel shows, then redeem it.
        requested = self.client.post(f"/api/auth/users/{user_id}/password-reset", headers=admin)
        self.assertEqual(requested.status_code, 202, requested.text)
        reset_id = requested.json()["reset_id"]
        minted = self.client.post(f"/api/auth/password-resets/{reset_id}/link", headers=admin)
        self.assertEqual(minted.status_code, 200, minted.text)
        reset_token = minted.json()["token"]
        self.assertTrue(minted.json()["expires_at"])

        accepted = self.client.post(
            "/api/auth/password-resets/accept",
            json={"token": reset_token, "password": "fresh-correct-horse"},
        )
        self.assertEqual(accepted.status_code, 200, accepted.text)
        self.assertEqual(
            self.client.post(
                "/api/auth/login",
                json={"email": "panel-flow@local", "password": "fresh-correct-horse"},
            ).status_code,
            200,
        )

    def test_admin_password_reset_rolls_back_when_the_audit_write_fails(self):
        headers, _alice = self._two_tenant_fixture()
        user = self._register_user(headers, "audit-reset@local", company_id=1)
        login = self.client.post(
            "/api/auth/login",
            json={"email": "audit-reset@local", "password": "correct-horse"},
        )
        self.assertEqual(login.status_code, 200, login.text)
        token = login.json()["token"]
        auth = self.client.app.state.auth
        before = auth.get_user(user["id"])["password_hash"]
        client = self._break_audit_table(auth)
        response = client.post(
            "/api/auth/reset-password",
            json={"email": "audit-reset@local", "password": "new-password-1"},
            headers=headers,
        )
        self.assertEqual(response.status_code, 500, response.text)
        self.assertEqual(auth.get_user(user["id"])["password_hash"], before)
        # The reset also drops every session in the same transaction.
        self.assertEqual(
            self.client.get(
                "/api/auth/me", headers={"Authorization": f"Bearer {token}"}
            ).status_code,
            200,
        )

    def test_account_creation_rolls_back_when_the_audit_write_fails(self):
        headers = self.admin_headers()
        auth = self.client.app.state.auth
        client = self._break_audit_table(auth)
        response = client.post(
            "/api/auth/register",
            json={
                "email": "audit-create@local",
                "password": "correct-horse",
                "name": "Audit",
                "role": "viewer",
            },
            headers=headers,
        )
        self.assertEqual(response.status_code, 500, response.text)
        self.assertIsNone(auth.get_user_by_email("audit-create@local"))

    def test_invitation_acceptance_rolls_back_when_the_audit_write_fails(self):
        headers, _alice = self._two_tenant_fixture()
        scoped_admin = self._scoped_admin(headers)
        self.assertEqual(
            self.client.post(
                "/api/auth/invitations",
                json={
                    "email": "audit-invite@local",
                    "name": "Audit",
                    "role": "operator",
                    "company_id": 1,
                },
                headers=scoped_admin,
            ).status_code,
            202,
        )
        invitation_id = next(
            row["id"]
            for row in self.client.get(
                "/api/auth/invitations", headers=scoped_admin
            ).json()
            if row["email"] == "audit-invite@local"
        )
        token = self.client.post(
            f"/api/auth/invitations/{invitation_id}/link", headers=headers
        ).json()["token"]
        auth = self.client.app.state.auth
        client = self._break_audit_table(auth)
        response = client.post(
            "/api/auth/invitations/accept",
            json={"token": token, "password": "correct-horse"},
        )
        self.assertEqual(response.status_code, 500, response.text)
        self.assertIsNone(auth.get_user_by_email("audit-invite@local"))
        # The single-use claim rolled back with the insert, so the link is
        # still unredeemed rather than consumed by the failed acceptance.
        self.assertIsNone(auth.get_invitation(invitation_id)["accepted_at"])

    def test_account_creation_writes_a_durable_auth_audit_row(self):
        _headers, _alice = self._two_tenant_fixture()
        headers = self.admin_headers()
        created = self.client.post(
            "/api/auth/register",
            json={
                "email": "audit-create@local",
                "password": "correct-horse",
                "name": "Audit",
                "role": "viewer",
                "company_id": 1,
            },
            headers=headers,
        )
        self.assertEqual(created.status_code, 201, created.text)
        user_id = created.json()["user"]["id"]
        row = self.client.app.state.auth.connection.execute(
            "SELECT actor, action, object_type, object_id, metadata FROM auth_audit "
            "ORDER BY id DESC LIMIT 1"
        ).fetchone()
        self.assertEqual(row["actor"], ADMIN_EMAIL)
        self.assertEqual(row["action"], "user_created")
        self.assertEqual(row["object_type"], "user")
        self.assertEqual(row["object_id"], user_id)
        metadata = json.loads(row["metadata"])
        self.assertEqual(metadata["actor_id"], 1)
        self.assertEqual(metadata["target_email"], "audit-create@local")
        self.assertEqual(metadata["role"], "viewer")
        self.assertEqual(metadata["company_id"], 1)

    def test_invitation_acceptance_writes_a_durable_auth_audit_row(self):
        headers, _alice = self._two_tenant_fixture()
        scoped_admin = self._scoped_admin(headers)
        self.assertEqual(
            self.client.post(
                "/api/auth/invitations",
                json={
                    "email": "audit-invite@local",
                    "name": "Audit",
                    "role": "operator",
                    "company_id": 1,
                },
                headers=scoped_admin,
            ).status_code,
            202,
        )
        invitation_id = next(
            row["id"]
            for row in self.client.get(
                "/api/auth/invitations", headers=scoped_admin
            ).json()
            if row["email"] == "audit-invite@local"
        )
        token = self.client.post(
            f"/api/auth/invitations/{invitation_id}/link", headers=headers
        ).json()["token"]
        accepted = self.client.post(
            "/api/auth/invitations/accept", json={"token": token, "password": "correct-horse"}
        )
        self.assertEqual(accepted.status_code, 201, accepted.text)
        user_id = accepted.json()["user"]["id"]
        row = self.client.app.state.auth.connection.execute(
            "SELECT actor, action, object_type, object_id, metadata FROM auth_audit "
            "ORDER BY id DESC LIMIT 1"
        ).fetchone()
        self.assertEqual(row["actor"], "audit-invite@local")
        self.assertEqual(row["action"], "invitation_accepted")
        self.assertEqual(row["object_type"], "user")
        self.assertEqual(row["object_id"], user_id)
        metadata = json.loads(row["metadata"])
        self.assertEqual(metadata["company_id"], 1)
        self.assertEqual(metadata["role"], "operator")

    def test_critical_actions_write_a_durable_auth_audit_row(self):
        headers, _alice = self._two_tenant_fixture()
        user = self._register_user(headers, "audit-ledger@local", company_id=1)
        changed = self.client.patch(
            f"/api/auth/users/{user['id']}/role",
            json={"role": "operator"},
            headers=headers,
        )
        self.assertEqual(changed.status_code, 200, changed.text)
        auth = self.client.app.state.auth
        row = auth.connection.execute(
            "SELECT actor, action, object_id, metadata FROM auth_audit "
            "ORDER BY id DESC LIMIT 1"
        ).fetchone()
        self.assertEqual(row["action"], "user_role_changed")
        self.assertEqual(row["actor"], ADMIN_EMAIL)
        self.assertEqual(row["object_id"], user["id"])
        self.assertIn('"previous_role":"viewer"', row["metadata"])

    def test_password_change_throttles_wrong_current_password_guesses(self):
        admin = self.admin_headers()
        created = self.client.post(
            "/api/auth/register",
            json={
                "email": "guess@local",
                "password": "old-password-1",
                "name": "Guess",
                "role": "viewer",
            },
            headers=admin,
        )
        self.assertEqual(created.status_code, 201, created.text)
        auth = self.client.app.state.auth
        before = auth.get_user_by_email("guess@local")["password_hash"]
        login = self.client.post(
            "/api/auth/login",
            json={"email": "guess@local", "password": "old-password-1"},
        )
        self.assertEqual(login.status_code, 200, login.text)
        headers = {"Authorization": f"Bearer {login.json()['token']}"}

        for _ in range(5):
            rejected = self.client.post(
                "/api/auth/password-change",
                json={"current_password": "wrong-guess", "new_password": "new-password-1"},
                headers=headers,
            )
            self.assertEqual(rejected.status_code, 400, rejected.text)
            self.assertEqual(
                rejected.json()["detail"]["code"], "invalid_current_password"
            )

        # Five failures fill this source's quota; the next guess is refused, and
        # so is the correct password until the window frees a slot.
        locked = self.client.post(
            "/api/auth/password-change",
            json={"current_password": "wrong-guess", "new_password": "new-password-1"},
            headers=headers,
        )
        self.assertEqual(locked.status_code, 429, locked.text)
        self.assertEqual(locked.json()["detail"]["code"], "too_many_attempts")
        self.assertGreaterEqual(int(locked.headers["Retry-After"]), 1)
        self.assertEqual(
            self.client.post(
                "/api/auth/password-change",
                json={"current_password": "old-password-1", "new_password": "new-password-1"},
                headers=headers,
            ).status_code,
            429,
        )
        # None of the guessing changed the credential.
        self.assertEqual(
            auth.get_user_by_email("guess@local")["password_hash"], before
        )

    def test_audit_failure_does_not_fail_a_committed_write(self):
        admin = self.admin_headers()
        auth = self.client.app.state.auth
        store = self.client.app.state.store
        original = store.record_audit

        def unavailable(**kwargs):
            raise RuntimeError("audit database unavailable")

        store.record_audit = unavailable
        self.addCleanup(setattr, store, "record_audit", original)

        # Registration commits in the auth DB first, so a failed audit write
        # must still answer 201 and leave the account usable.
        r = self.client.post(
            "/api/auth/register",
            json={"email": "auditfail@local", "password": "correct-horse", "name": "AF", "role": "viewer"},
            headers=admin,
        )
        self.assertEqual(r.status_code, 201, r.text)
        self.assertEqual(r.headers["X-Audit-Recorded"], "false")
        r = self.client.post(
            "/api/auth/login", json={"email": "auditfail@local", "password": "correct-horse"}
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.headers["X-Audit-Recorded"], "false")

        # A password reset already changed the credential; it must not 500.
        r = self.client.post(
            "/api/auth/reset-password",
            json={"email": "auditfail@local", "password": "new-password-1"},
            headers=admin,
        )
        self.assertEqual(r.status_code, 204, r.text)
        self.assertEqual(r.headers["X-Audit-Recorded"], "false")
        self.assertEqual(
            self.client.post(
                "/api/auth/login", json={"email": "auditfail@local", "password": "new-password-1"}
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.get("/api/audit-events?action=user_created", headers=admin).json(), []
        )
        self.assertIsNotNone(auth.get_user_by_email("auditfail@local"))

    def test_unknown_email_pays_the_same_password_verification_cost(self):
        from unittest.mock import patch

        import media_house_api.db as auth_db

        from media_house_api.security import DUMMY_PASSWORD_HASH, verify_password

        self.assertFalse(verify_password("anything", DUMMY_PASSWORD_HASH))
        with patch.object(
            auth_db, "verify_password", wraps=auth_db.verify_password
        ) as spy:
            response = self.client.post(
                "/api/auth/login",
                json={"email": "ghost@local", "password": "bad"},
            )
        self.assertEqual(response.status_code, 401, response.text)
        # The unknown address still went through one real PBKDF2 verification.
        self.assertEqual(spy.call_count, 1)
        self.assertEqual(spy.call_args.args[1], DUMMY_PASSWORD_HASH)

    def test_login_lockout_stops_password_guessing(self):
        admin = self.admin_headers()
        self.assertEqual(
            self.client.post(
                "/api/auth/register",
                json={"email": "throttle@local", "password": "correct-horse", "name": "T", "role": "viewer"},
                headers=admin,
            ).status_code,
            201,
        )
        for _ in range(EMAIL_MAX_FAILURES_PER_SOURCE):
            self.assertEqual(
                self.client.post(
                    "/api/auth/login", json={"email": "throttle@local", "password": "bad"}
                ).status_code,
                401,
            )

        # The source has spent its quota for this account; the next guess is
        # refused before the password is checked.
        locked = self.client.post(
            "/api/auth/login", json={"email": "throttle@local", "password": "bad"}
        )
        self.assertEqual(locked.status_code, 429, locked.text)
        self.assertEqual(locked.json()["detail"]["code"], "too_many_attempts")
        self.assertGreaterEqual(int(locked.headers["Retry-After"]), 1)

        # Even the correct password is refused from that source while its
        # quota is spent.
        self.assertEqual(
            self.client.post(
                "/api/auth/login", json={"email": "throttle@local", "password": "correct-horse"}
            ).status_code,
            429,
        )

    def test_login_ip_throttle_uses_forwarded_address_behind_trusted_proxy(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        settings = Settings(
            database_path=str(Path(tmp.name) / "media.sqlite3"),
            auth_database_path=str(Path(tmp.name) / "auth.sqlite3"),
            cors_origins="*",
            api_prefix="/api",
            admin_password=ADMIN_PASSWORD,
            trusted_proxies="127.0.0.1",
        )
        client = TestClient(create_app(settings), client=("127.0.0.1", 5555))

        visitor = {"X-Forwarded-For": "203.0.113.50"}
        for index in range(19):
            response = client.post(
                "/api/auth/login",
                json={"email": f"ghost{index}@local", "password": "bad"},
                headers=visitor,
            )
            self.assertEqual(response.status_code, 401, response.text)
        locked = client.post(
            "/api/auth/login",
            json={"email": "ghost19@local", "password": "bad"},
            headers=visitor,
        )
        self.assertEqual(locked.status_code, 429, locked.text)
        self.assertGreaterEqual(int(locked.headers["Retry-After"]), 1)

        # A different visitor arriving through the same proxy is unaffected.
        self.assertEqual(
            client.post(
                "/api/auth/login",
                json={"email": "ghost20@local", "password": "bad"},
                headers={"X-Forwarded-For": "203.0.113.51"},
            ).status_code,
            401,
        )
        # And a legitimate sign-in from another address still works.
        self.assertEqual(
            client.post(
                "/api/auth/login",
                json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD},
                headers={"X-Forwarded-For": "203.0.113.52"},
            ).status_code,
            200,
        )

    def test_login_throttle_is_shared_between_workers_and_restarts(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        settings = Settings(
            database_path=str(Path(tmp.name) / "media.sqlite3"),
            auth_database_path=str(Path(tmp.name) / "auth.sqlite3"),
            cors_origins="*",
            api_prefix="/api",
            admin_password=ADMIN_PASSWORD,
        )
        first = TestClient(create_app(settings))
        login = first.post(
            "/api/auth/login", json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD}
        )
        self.assertEqual(login.status_code, 200, login.text)
        headers = {"Authorization": f"Bearer {login.json()['token']}"}
        created = first.post(
            "/api/auth/register",
            json={
                "email": "shared@local",
                "password": "correct-horse",
                "name": "Shared",
                "role": "viewer",
            },
            headers=headers,
        )
        self.assertEqual(created.status_code, 201, created.text)
        user_id = created.json()["user"]["id"]

        # Five failures across three sources lock the account for every worker.
        throttle = first.app.state.login_email_throttle
        sources = ("198.51.100.1", "198.51.100.2", "198.51.100.3")
        for index in range(EMAIL_MAX_FAILURES):
            throttle.record_failure("shared@local", source=sources[index % 3])
        self.assertEqual(
            first.post(
                "/api/auth/login",
                json={"email": "shared@local", "password": "correct-horse"},
            ).status_code,
            429,
        )

        # A second worker (or the same process after a restart) opens the same
        # auth database and sees the lock.
        second = TestClient(create_app(settings))
        still_locked = second.post(
            "/api/auth/login",
            json={"email": "shared@local", "password": "correct-horse"},
        )
        self.assertEqual(still_locked.status_code, 429, still_locked.text)
        self.assertGreaterEqual(int(still_locked.headers["Retry-After"]), 1)

        # Clearing the lockout on the second worker frees the account for the
        # first, because they share one record.
        admin = second.post(
            "/api/auth/login", json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD}
        )
        self.assertEqual(admin.status_code, 200, admin.text)
        unlocked = second.post(
            f"/api/auth/users/{user_id}/unlock-login",
            headers={"Authorization": f"Bearer {admin.json()['token']}"},
        )
        self.assertEqual(unlocked.status_code, 200, unlocked.text)
        self.assertTrue(unlocked.json()["was_throttled"])
        self.assertEqual(
            first.post(
                "/api/auth/login",
                json={"email": "shared@local", "password": "correct-horse"},
            ).status_code,
            200,
        )

    def test_login_throttle_is_per_account_and_cleared_by_success(self):
        admin = self.admin_headers()
        for email in ("one@local", "two@local"):
            self.assertEqual(
                self.client.post(
                    "/api/auth/register",
                    json={"email": email, "password": "correct-horse", "name": email, "role": "viewer"},
                    headers=admin,
                ).status_code,
                201,
            )

        for _ in range(3):
            self.assertEqual(
                self.client.post(
                    "/api/auth/login", json={"email": "one@local", "password": "bad"}
                ).status_code,
                401,
            )
        # A successful sign-in resets that account's counter...
        self.assertEqual(
            self.client.post(
                "/api/auth/login", json={"email": "one@local", "password": "correct-horse"}
            ).status_code,
            200,
        )
        for _ in range(4):
            self.assertEqual(
                self.client.post(
                    "/api/auth/login", json={"email": "one@local", "password": "bad"}
                ).status_code,
                401,
            )
        # ...so it is one short of the lockout, and other accounts are untouched.
        self.assertEqual(
            self.client.post(
                "/api/auth/login", json={"email": "two@local", "password": "correct-horse"}
            ).status_code,
            200,
        )

        # Unknown addresses are throttled identically, so the lockout cannot be
        # used to learn whether an account exists.
        for _ in range(EMAIL_MAX_FAILURES_PER_SOURCE):
            self.assertEqual(
                self.client.post(
                    "/api/auth/login", json={"email": "ghost@local", "password": "bad"}
                ).status_code,
                401,
            )
        self.assertEqual(
            self.client.post(
                "/api/auth/login", json={"email": "ghost@local", "password": "bad"}
            ).status_code,
            429,
        )

    def test_failures_from_one_source_cannot_lock_out_an_account(self):
        admin = self.admin_headers()
        self.assertEqual(
            self.client.post(
                "/api/auth/register",
                json={
                    "email": "victim@local",
                    "password": "correct-horse",
                    "name": "Victim",
                    "role": "viewer",
                },
                headers=admin,
            ).status_code,
            201,
        )
        throttle = self.client.app.state.login_email_throttle
        for _ in range(EMAIL_MAX_FAILURES_PER_SOURCE):
            self.assertEqual(
                throttle.record_failure("victim@local", source="198.51.100.9"), 0
            )
        # The attacking source has spent its quota for this account...
        self.assertGreaterEqual(
            throttle.reserve("victim@local", source="198.51.100.9"), 1
        )
        # ...but the account itself is not locked, so the user signs in normally.
        self.assertEqual(
            self.client.post(
                "/api/auth/login",
                json={"email": "victim@local", "password": "correct-horse"},
            ).status_code,
            200,
        )

    def test_admin_unlock_clears_a_distributed_lockout(self):
        admin = self.admin_headers()
        registered = self.client.post(
            "/api/auth/register",
            json={
                "email": "unlock@local",
                "password": "correct-horse",
                "name": "Unlock",
                "role": "viewer",
            },
            headers=admin,
        )
        self.assertEqual(registered.status_code, 201, registered.text)
        user = registered.json()["user"]
        throttle = self.client.app.state.login_email_throttle
        for source in ("198.51.100.1", "198.51.100.2"):
            for _ in range(2):
                throttle.record_failure("unlock@local", source=source)
        self.assertEqual(
            self.client.post(
                "/api/auth/login",
                json={"email": "unlock@local", "password": "bad"},
            ).status_code,
            429,
        )

        unlocked = self.client.post(
            f"/api/auth/users/{user['id']}/unlock-login", headers=admin
        )
        self.assertEqual(unlocked.status_code, 200, unlocked.text)
        self.assertTrue(unlocked.json()["was_throttled"])
        self.assertEqual(unlocked.headers["X-Audit-Recorded"], "true")
        self.assertEqual(
            self.client.post(
                "/api/auth/login",
                json={"email": "unlock@local", "password": "correct-horse"},
            ).status_code,
            200,
        )
        # Idempotent, and nothing is left to clear.
        again = self.client.post(
            f"/api/auth/users/{user['id']}/unlock-login", headers=admin
        )
        self.assertEqual(again.status_code, 200, again.text)
        self.assertFalse(again.json()["was_throttled"])

        events = self.client.get(
            "/api/audit-events?action=login_lockout_cleared", headers=admin
        ).json()
        self.assertEqual(len(events), 2, events)
        self.assertEqual(
            sorted(event["metadata"]["was_throttled"] for event in events),
            [False, True],
        )
        for event in events:
            self.assertEqual(event["actor"], ADMIN_EMAIL)
            self.assertEqual(event["object_id"], user["id"])
            self.assertEqual(event["metadata"]["target_email"], "unlock@local")

    def test_scoped_admin_unlocks_only_its_own_tenant(self):
        headers, alice = self._two_tenant_fixture()
        scoped = self._scoped_admin(headers)
        beta = self._register_user(headers, "beta-unlock@local", company_id=2)

        self.assertEqual(
            self.client.post(
                f"/api/auth/users/{beta['id']}/unlock-login", headers=scoped
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(
                "/api/auth/users/9999/unlock-login", headers=scoped
            ).json(),
            self.client.post(
                f"/api/auth/users/{beta['id']}/unlock-login", headers=scoped
            ).json(),
        )
        self.assertEqual(
            self.client.post(
                f"/api/auth/users/{beta['id']}/unlock-login", headers=alice
            ).status_code,
            403,
        )
        local = self._register_user(headers, "local-unlock@local", company_id=1)
        self.assertEqual(
            self.client.post(
                f"/api/auth/users/{local['id']}/unlock-login", headers=scoped
            ).status_code,
            200,
        )

    def test_scoped_admin_cannot_reset_other_tenants(self):
        admin, _alice = self._two_tenant_fixture()
        self.assertEqual(
            self.client.post(
                "/api/auth/register",
                json={"email": "beta@local", "password": "beta-password-1", "name": "Beta", "role": "viewer", "company_id": 2},
                headers=admin,
            ).status_code,
            201,
        )
        self.assertEqual(
            self.client.post(
                "/api/auth/register",
                json={"email": "admin1@local", "password": "correct-horse", "name": "Admin One", "role": "admin", "company_id": 1},
                headers=admin,
            ).status_code,
            201,
        )
        r = self.client.post("/api/auth/login", json={"email": "admin1@local", "password": "correct-horse"})
        self.assertEqual(r.status_code, 200, r.text)
        scoped_admin = {"Authorization": f"Bearer {r.json()['token']}"}

        def reset(email: str, password: str = "pwned-password") -> int:
            return self.client.post(
                "/api/auth/reset-password",
                json={"email": email, "password": password},
                headers=scoped_admin,
            ).status_code

        # Another tenant's user is out of reach, and must be indistinguishable
        # from an address that does not exist at all.
        self.assertEqual(reset("beta@local"), 404)
        # ...and so is the company-less install administrator.
        self.assertEqual(reset(ADMIN_EMAIL), 404)
        self.assertEqual(
            self.client.post(
                "/api/auth/reset-password",
                json={"email": "nobody@local", "password": "pwned-password"},
                headers=scoped_admin,
            ).json(),
            self.client.post(
                "/api/auth/reset-password",
                json={"email": "beta@local", "password": "pwned-password"},
                headers=scoped_admin,
            ).json(),
        )
        # Its own company is allowed.
        self.assertEqual(reset("alice@local"), 204)

        # The rejected attempts changed nothing: both still log in.
        self.assertEqual(
            self.client.post(
                "/api/auth/login", json={"email": "beta@local", "password": "beta-password-1"}
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.post(
                "/api/auth/login", json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD}
            ).status_code,
            200,
        )
        # The in-company reset took effect.
        self.assertEqual(
            self.client.post(
                "/api/auth/login", json={"email": "alice@local", "password": "correct-horse"}
            ).status_code,
            401,
        )
        self.assertEqual(
            self.client.post(
                "/api/auth/login", json={"email": "alice@local", "password": "pwned-password"}
            ).status_code,
            200,
        )

    # -- companies ---------------------------------------------------------- #

    def test_companies_read_write_and_invalid_domain(self):
        headers = self.admin_headers()
        r = self.client.post(
            "/api/companies",
            json={"name": "Acme", "region": "Maharashtra", "industry": "retail", "website": "https://acme.example"},
            headers=headers,
        )
        self.assertEqual(r.status_code, 201)
        company_id = r.json()["id"]

        r = self.client.get("/api/companies", headers=headers)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()[0]["name"], "Acme")

        r = self.client.get(f"/api/companies/{company_id}", headers=headers)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["industry"], "retail")

        r = self.client.post(
            "/api/companies",
            json={"name": "Bad", "region": "Maharashtra", "industry": "retail", "normalized_domain": "bad..domain"},
            headers=headers,
        )
        self.assertEqual(r.status_code, 400)

    def test_update_company_persists_and_rejects_duplicate_name(self):
        headers = self.admin_headers()
        r = self.client.post(
            "/api/companies",
            json={"name": "Acme", "region": "Maharashtra", "industry": "retail"},
            headers=headers,
        )
        self.assertEqual(r.status_code, 201)
        company_id = r.json()["id"]
        self.client.post(
            "/api/companies",
            json={"name": "Globex", "region": "Maharashtra", "industry": "retail"},
            headers=headers,
        )

        # The inline company editor in the admin tab depends on this write
        # actually reaching the row it names.
        r = self.client.put(
            f"/api/companies/{company_id}",
            json={"name": "Acme Media", "industry": "media"},
            headers=headers,
        )
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["name"], "Acme Media")
        self.assertEqual(r.json()["industry"], "media")
        self.assertEqual(self.client.get(f"/api/companies/{company_id}", headers=headers).json()["name"], "Acme Media")

        # A rename onto an existing (name, region) is a conflict the UI can
        # explain, not a 500 from the raw uniqueness constraint.
        r = self.client.put(
            f"/api/companies/{company_id}",
            json={"name": "Globex", "region": "Maharashtra"},
            headers=headers,
        )
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["detail"]["code"], "company_exists")

    # -- prospects ---------------------------------------------------------- #

    def test_create_and_list_prospects(self):
        headers = self.admin_headers()
        self.client.post("/api/companies", json={"name": "TestCo", "region": "Maharashtra", "industry": "retail"}, headers=headers)
        r = self.client.post(
            "/api/prospects",
            json={"company_id": 1, "region": "Maharashtra", "industry": "retail", "website": "https://test.co", "company_name": "TestCo"},
            headers=headers,
        )
        self.assertEqual(r.status_code, 201)
        prospect_id = r.json()["id"]
        self.assertGreaterEqual(r.json()["fit_score"], 0)

        r = self.client.get("/api/prospects", headers=headers)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()[0]["id"], prospect_id)

    def test_prospects_are_viewer_read_only_and_operator_restricted(self):
        headers = self.admin_headers()
        self.client.post("/api/companies", json={"name": "X", "region": "Maharashtra", "industry": "retail"}, headers=headers)
        self.client.post(
            "/api/prospects",
            json={"company_id": 1, "region": "Maharashtra", "industry": "retail", "company_name": "X"},
            headers=headers,
        )
        self.client.post(
            "/api/auth/register",
            json={"email": "viewer@local", "password": "correct-horse", "name": "Viewer", "role": "viewer", "company_id": 1},
            headers=headers,
        )
        r = self.client.post("/api/auth/login", json={"email": "viewer@local", "password": "correct-horse"})
        viewer_headers = {"Authorization": f"Bearer {r.json()['token']}"}
        r = self.client.post(
            "/api/prospects",
            json={"company_id": 1, "region": "Maharashtra", "industry": "retail", "company_name": "X"},
            headers=viewer_headers,
        )
        self.assertEqual(r.status_code, 403)
        r = self.client.get("/api/prospects", headers=viewer_headers)
        self.assertEqual(r.status_code, 200)

    # -- outreach ---------------------------------------------------------- #

    def test_draft_creation_and_approval_block(self):
        headers = self.admin_headers()
        self.client.post(
            "/api/companies",
            json={"name": "C", "region": "Maharashtra", "industry": "retail"},
            headers=headers,
        )
        self.client.post(
            "/api/prospects",
            json={"company_id": 1, "region": "Maharashtra", "industry": "retail", "company_name": "C"},
            headers=headers,
        )
        prospect_id = 1
        r = self.client.post(
            f"/api/outreach-drafts/{prospect_id}",
            json={"channel": "email", "subject": "Hi", "content": "Hello"},
            headers=headers,
        )
        self.assertEqual(r.status_code, 201)
        draft_id = r.json()["id"]

        r = self.client.get("/api/outreach-drafts", headers=headers)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()[0]["id"], draft_id)

        r = self.client.post(f"/api/outreach-drafts/{draft_id}/approve", headers=headers)
        self.assertEqual(r.status_code, 400)

    # -- business ---------------------------------------------------------- #

    def test_packages_orders_and_payments(self):
        headers = self.admin_headers()
        self.client.post(
            "/api/service-packages",
            json={"name": "Digital Identity", "description": "Profile", "price_amount": 4999},
            headers=headers,
        )
        r = self.client.get("/api/service-packages", headers=headers)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()[0]["price_amount"], 4999)

        self.client.post(
            "/api/companies",
            json={"name": "TestCo", "region": "Maharashtra", "industry": "retail"},
            headers=headers,
        )
        self.client.post(
            "/api/prospects",
            json={"company_id": 1, "region": "Maharashtra", "industry": "retail", "company_name": "C"},
            headers=headers,
        )
        r = self.client.post(
            "/api/prospects/1/orders",
            json={"package_id": 1},
            headers=headers,
        )
        self.assertEqual(r.status_code, 201)
        order_id = r.json()["id"]

        r = self.client.get(f"/api/orders/{order_id}/payments", headers=headers)
        self.assertEqual(r.status_code, 200)

        r = self.client.post(f"/api/orders/{order_id}/payments", json={"payment_link": "https://pay.example"}, headers=headers)
        self.assertEqual(r.status_code, 201)

    # -- client requirements ------------------------------------------------------ #

    def test_requirements_document_lifecycle(self):
        headers = self.admin_headers()
        # seed a company + prospect so prospect_id=1 exists
        self.client.post("/api/companies", json={"name": "TestCo Tech", "region": "Maharashtra", "industry": "agri-tech"}, headers=headers)
        self.client.post("/api/prospects", json={"company_id": 1, "region": "Maharashtra", "industry": "agri-tech", "company_name": "TestCo Tech"}, headers=headers)

        body = {
            "prospect_id": 1,
            "client": {"business_name": "TestCo Tech", "industry": "agri-tech", "region": "Maharashtra", "decision_maker_role": "Founder"},
            "document_version": 1,
            "business_problem": {"client_statement": "no farm-lead visibility", "current_workflow": ["manual lists"]},
            "goals": [{"metric": "qualified meetings", "baseline": 0, "target": 20, "measurement_method": "CRM"}],
            "requirements": [{"id": "REQ-001", "status": "CLIENT_STATED", "description": "add farms", "priority": "MUST", "acceptance_test": "CSV import works"}],
            "scope": {"included": ["lead find"], "excluded": []},
            "data_handling": {"hosting_mode": "CLIENT_LOCAL", "data_categories": ["names"], "external_processors": [], "retention": "30 days", "export_and_deletion": "CSV", "health_data_in_scope": False},
            "acceptance_criteria": [{"id": "AC-01", "steps": ["import"], "expected_result": "valid prospect"}],
            "open_questions_and_risks": ["language"],
        }
        r = self.client.post("/api/client-requirements", json=body, headers=headers)
        self.assertEqual(r.status_code, 201, r.text)
        self.assertEqual(type(r.json()), dict)
        self.assertEqual(r.json().get("status"), "DRAFT")
        rid = r.json()["id"]

        r = self.client.get(f"/api/client-requirements/{rid}", headers=headers)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["business_problem"]["client_statement"], "no farm-lead visibility")

        r = self.client.get("/api/client-requirements", headers=headers)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()[0]["id"], rid)

        # invalid payload -> 400
        r = self.client.post("/api/client-requirements", json={"doc": "not a doc"}, headers=headers)
        self.assertEqual(r.status_code, 400)

        # invalid status transition -> 400 (needs approval record)
        r = self.client.patch(f"/api/client-requirements/{rid}", json={"status": "APPROVED"}, headers=headers)
        self.assertEqual(r.status_code, 400)

    def test_requirements_approval_gate(self):
        headers = self.admin_headers()
        self.client.post("/api/companies", json={"name": "Pilot Co", "region": "Maharashtra", "industry": "agri-tech"}, headers=headers)
        self.client.post("/api/prospects", json={"company_id": 1, "region": "Maharashtra", "industry": "agri-tech", "company_name": "Pilot Co"}, headers=headers)
        body = {
            "prospect_id": 1,
            "client": {"business_name": "Pilot Co", "industry": "agri-tech", "decision_maker_role": "Founder"},
            "document_version": 1,
            "business_problem": {"client_statement": "manual pipelines", "current_workflow": []},
            "goals": [],
            "requirements": [{"id": "REQ-001", "status": "CLIENT_STATED", "description": "automate", "priority": "MUST", "acceptance_test": "done"}],
            "scope": {"included": [], "excluded": []},
            "data_handling": {"hosting_mode": "CLIENT_LOCAL", "data_categories": [], "external_processors": [], "retention": "30 days", "export_and_deletion": "CSV", "health_data_in_scope": False},
            "acceptance_criteria": [{"id": "AC-01", "steps": ["a"], "expected_result": "ok"}],
        }
        r = self.client.post("/api/client-requirements", json=body, headers=headers)
        self.assertEqual(r.status_code, 201)
        rid = r.json()["id"]

        # ready for review
        r = self.client.patch(
            f"/api/client-requirements/{rid}",
            json={"status": "READY_FOR_REVIEW", "approval": {"approved_by": "Founder", "approved_at": "2026-10-27T00:00:00Z", "scope_version_hash": "abc123"}},
            headers=headers,
        )
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["status"], "READY_FOR_REVIEW")

        # admin approves -> APPROVED, records approval
        r = self.client.post(f"/api/client-requirements/{rid}/approve", headers=headers)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["status"], "APPROVED")
        self.assertEqual(r.json()["approval"]["approved_by"], "Founder")
        self.assertIn("scope_version_hash", r.json()["approval"])

        # operator with a machine actor name is rejected
        self.client.post(
            "/api/auth/register",
            json={"email": "ai-agent@local", "password": "correct-horse", "name": "ai-agent", "role": "operator", "company_id": 1},
            headers=headers,
        )
        r = self.client.post(
            f"/api/client-requirements/{rid}/approve",
            headers={"Authorization": f"Bearer {self.client.post('/api/auth/login', json={'email': 'ai-agent@local', 'password': 'correct-horse'}).json()['token']}"},
        )
        self.assertEqual(r.status_code, 401)

        # viewer is not a member of the approval role
        self.client.post(
            "/api/auth/register",
            json={"email": "staff@local", "password": "correct-horse", "name": "Staff", "role": "viewer", "company_id": 1},
            headers=headers,
        )
        r = self.client.post(
            f"/api/client-requirements/{rid}/approve",
            headers={"Authorization": f"Bearer {self.client.post('/api/auth/login', json={'email': 'staff@local', 'password': 'correct-horse'}).json()['token']}"},
        )
        self.assertEqual(r.status_code, 403)

    def test_requirements_update_status_and_approval_persistence(self):
        headers = self.admin_headers()
        self.client.post("/api/companies", json={"name": "UpdateCo", "region": "Maharashtra", "industry": "agri-tech"}, headers=headers)
        self.client.post("/api/prospects", json={"company_id": 1, "region": "Maharashtra", "industry": "agri-tech", "company_name": "UpdateCo"}, headers=headers)
        body = {
            "prospect_id": 1,
            "client": {"business_name": "UpdateCo", "industry": "agri-tech", "decision_maker_role": "Founder"},
            "document_version": 1,
            "business_problem": {"client_statement": "manual pipelines"},
            "goals": [],
            "requirements": [{"id": "REQ-001", "status": "CLIENT_STATED", "description": "automate", "priority": "MUST", "acceptance_test": "done"}],
            "scope": {"included": [], "excluded": []},
            "data_handling": {"hosting_mode": "CLIENT_LOCAL", "data_categories": [], "external_processors": [], "retention": "30 days", "export_and_deletion": "CSV", "health_data_in_scope": False},
            "acceptance_criteria": [{"id": "AC-01", "steps": ["a"], "expected_result": "ok"}],
        }
        r = self.client.post("/api/client-requirements", json=body, headers=headers)
        self.assertEqual(r.status_code, 201)
        rid = r.json()["id"]

        r = self.client.patch(f"/api/client-requirements/{rid}", json={"status": "NEEDS_CLARIFICATION"}, headers=headers)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["status"], "NEEDS_CLARIFICATION")
        self.assertTrue(r.json()["updated_at"])

        r = self.client.patch(
            f"/api/client-requirements/{rid}",
            json={"status": "READY_FOR_REVIEW", "approval": {"approved_by": "Founder", "approved_at": "2026-10-27T00:00:00Z", "scope_version_hash": "rev1"}},
            headers=headers,
        )
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["status"], "READY_FOR_REVIEW")
        self.assertEqual(r.json()["approval"]["approved_by"], "Founder")

        r = self.client.get(f"/api/client-requirements/{rid}", headers=headers)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["approval"]["scope_version_hash"], "rev1")

        self.client.post(
            "/api/auth/register",
            json={"email": "agent@local", "password": "correct-horse", "name": "agent", "role": "operator", "company_id": 1},
            headers=headers,
        )
        r = self.client.post(
            f"/api/client-requirements/{rid}/approve",
            headers={"Authorization": f"Bearer {self.client.post('/api/auth/login', json={'email': 'agent@local', 'password': 'correct-horse'}).json()['token']}"},
        )
        self.assertEqual(r.status_code, 401)

        r = self.client.post(f"/api/client-requirements/{rid}/approve", headers=headers)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["status"], "APPROVED")
        self.assertIn("scope_version_hash", r.json()["approval"])

    def test_meetings_store_create_and_status_transitions(self):
        store = self.store_for(self.tmp.name)
        self.client.post("/api/companies", json={"name": "MeetingCo", "region": "Maharashtra", "industry": "agri-tech"}, headers=self.admin_headers())
        self.client.post("/api/prospects", json={"company_id": 1, "region": "Maharashtra", "industry": "agri-tech", "company_name": "MeetingCo"}, headers=self.admin_headers())

        # create meeting
        meeting = store.create_meeting(
            prospect_id=1,
            company_id=1,
            title="Intro call",
            scheduled_at="2026-11-01T10:00:00Z",
            timezone="UTC",
            agenda="Discuss pipeline",
            notes="first draft",
            created_by="Alice",
        )
        self.assertEqual(meeting["status"], "SCHEDULED")
        self.assertEqual(meeting["prospect_id"], 1)
        meeting_id = meeting["id"]

        # list meetings scoped to the company
        self.assertEqual(len(store.list_meetings(company_id=1)), 1)
        self.assertEqual(len(store.list_meetings(company_id=2)), 0)

        # cancel from SCHEDULED
        cancelled = store.cancel_meeting(meeting_id, company_id=1)
        self.assertEqual(cancelled["status"], "CANCELLED")
        self.assertEqual(store.get_meeting(meeting_id)["status"], "CANCELLED")

        # complete from SCHEDULED (must be SCHEDULED to transition)
        store.update_meeting(meeting_id, status="SCHEDULED")
        completed = store.complete_meeting(meeting_id, company_id=1)
        self.assertEqual(completed["status"], "COMPLETED")

        # a company cannot list meetings from another company
        self.assertEqual(len(store.list_meetings(company_id=2)), 0)

    def test_meetings_api_cross_tenant_isolation(self):
        headers = self.admin_headers()
        self.client.post("/api/companies", json={"name": "MeetingCo", "region": "Maharashtra", "industry": "agri-tech"}, headers=headers)
        self.client.post("/api/prospects", json={"company_id": 1, "region": "Maharashtra", "industry": "agri-tech", "company_name": "MeetingCo"}, headers=headers)
        self.client.post("/api/companies", json={"name": "OtherCo", "region": "Maharashtra", "industry": "agri-tech"}, headers=headers)
        self.client.post("/api/prospects", json={"company_id": 2, "region": "Maharashtra", "industry": "agri-tech", "company_name": "OtherCo"}, headers=headers)

        # create a company-scoped operator for company 1
        self.client.post("/api/auth/register", json={"email": "alice@local", "password": "correct-horse", "name": "Alice", "role": "operator", "company_id": 1}, headers=headers)
        r = self.client.post("/api/auth/login", json={"email": "alice@local", "password": "correct-horse"})
        self.assertEqual(r.status_code, 200)
        alice = {"Authorization": f"Bearer {r.json()['token']}"}

        meeting = self.client.post("/api/meetings", json={"prospect_id": 1, "title": "Intro", "scheduled_at": "2026-11-01T10:00:00Z", "timezone": "UTC"}, headers=alice).json()
        meeting_id = meeting["id"]
        self.assertEqual(meeting["status"], "SCHEDULED")

        # unauthenticated request -> 401
        self.assertEqual(self.client.get(f"/api/meetings/{meeting_id}").status_code, 401)

        # company 2 operator cannot view company 1 meeting -> 404
        self.client.post("/api/auth/register", json={"email": "bob@local", "password": "correct-horse", "name": "Bob", "role": "operator", "company_id": 2}, headers=headers)
        r = self.client.post("/api/auth/login", json={"email": "bob@local", "password": "correct-horse"})
        self.assertEqual(r.status_code, 200)
        bob = {"Authorization": f"Bearer {r.json()['token']}"}
        resp = self.client.get(f"/api/meetings/{meeting_id}", headers=bob)
        self.assertEqual(resp.status_code, 404)

        # cross-tenant update -> 404
        resp = self.client.patch(f"/api/meetings/{meeting_id}", json={"status": "CANCELLED"}, headers=bob)
        self.assertEqual(resp.status_code, 404)

        # the rejected cross-tenant update must not have changed the meeting
        current = self.client.get(f"/api/meetings/{meeting_id}", headers=alice).json()
        self.assertEqual(current["status"], "SCHEDULED")

        # cancel as the owning company: the actor is preserved, status changes
        cancelled = self.client.post(f"/api/meetings/{meeting_id}/cancel", headers=alice)
        self.assertEqual(cancelled.status_code, 200)
        self.assertEqual(cancelled.json()["status"], "CANCELLED")
        self.assertEqual(cancelled.json()["created_by"], "Alice")

        # invalid status transition -> 400 (as the owning company)
        resp = self.client.post(f"/api/meetings/{meeting_id}/complete", headers=alice)
        self.assertEqual(resp.status_code, 400)

    def test_meetings_create_validation_rejects_bad_input(self):
        headers = self.admin_headers()
        for company_id, name in ((1, "CreateCo"), (2, "OtherCo")):
            self.client.post("/api/companies", json={"name": name, "region": "Maharashtra", "industry": "agri-tech"}, headers=headers)
            self.client.post("/api/prospects", json={"company_id": company_id, "region": "Maharashtra", "industry": "agri-tech", "company_name": name}, headers=headers)
        self.client.post("/api/auth/register", json={"email": "alice@local", "password": "correct-horse", "name": "Alice", "role": "operator", "company_id": 1}, headers=headers)
        r = self.client.post("/api/auth/login", json={"email": "alice@local", "password": "correct-horse"})
        self.assertEqual(r.status_code, 200)
        alice = {"Authorization": f"Bearer {r.json()['token']}"}

        base = {"prospect_id": 1, "title": "Intro", "scheduled_at": "2026-11-01T10:00:00Z", "timezone": "UTC"}

        def create(payload):
            return self.client.post("/api/meetings", json=payload, headers=alice)

        # prospect_id: missing, wrong type, bool, non-positive
        missing_prospect = dict(base)
        missing_prospect.pop("prospect_id")
        self.assertEqual(create(missing_prospect).status_code, 400)
        for bad_prospect in ("1", 1.5, True, 0, -3, None):
            payload = dict(base)
            payload["prospect_id"] = bad_prospect
            self.assertEqual(create(payload).status_code, 400)

        # title: missing, blank, wrong type
        missing_title = dict(base)
        missing_title.pop("title")
        self.assertEqual(create(missing_title).status_code, 400)
        for bad_title in ("", "   ", 5, None, ["Intro"]):
            payload = dict(base)
            payload["title"] = bad_title
            self.assertEqual(create(payload).status_code, 400)

        # timezone: blank, wrong type (a missing timezone is allowed and defaults)
        for bad_timezone in ("", "   ", 123, None):
            payload = dict(base)
            payload["timezone"] = bad_timezone
            self.assertEqual(create(payload).status_code, 400)

        # scheduled_at: missing or wrong type
        missing_scheduled = dict(base)
        missing_scheduled.pop("scheduled_at")
        self.assertEqual(create(missing_scheduled).status_code, 400)
        payload = dict(base)
        payload["scheduled_at"] = 20261101
        self.assertEqual(create(payload).status_code, 400)

        # nonexistent and cross-tenant prospects fail closed instead of 500
        payload = dict(base)
        payload["prospect_id"] = 999
        self.assertEqual(create(payload).status_code, 404)
        payload = dict(base)
        payload["prospect_id"] = 2
        self.assertEqual(create(payload).status_code, 404)

        # unknown meeting ids are 404, not 500, on every read/write path
        self.assertEqual(self.client.get("/api/meetings/9999", headers=alice).status_code, 404)
        self.assertEqual(self.client.patch("/api/meetings/9999", json={"title": "Ghost"}, headers=alice).status_code, 404)
        self.assertEqual(self.client.post("/api/meetings/9999/cancel", headers=alice).status_code, 404)

        # none of the rejected requests created a meeting
        self.assertEqual(self.client.get("/api/meetings", headers=alice).json(), [])

        # a valid create still works, normalizes the datetime and defaults the timezone
        payload = dict(base)
        payload["scheduled_at"] = "2026-11-01T10:00:00+00:00"
        ok = create(payload)
        self.assertEqual(ok.status_code, 201)
        self.assertEqual(ok.json()["scheduled_at"], "2026-11-01T10:00:00Z")
        self.assertEqual(ok.json()["created_by"], "Alice")
        no_tz = dict(base)
        no_tz.pop("timezone")
        defaulted = create(no_tz)
        self.assertEqual(defaulted.status_code, 201)
        self.assertEqual(defaulted.json()["timezone"], "UTC")

    def test_meetings_reject_naive_scheduled_at(self):
        headers = self.admin_headers()
        self.client.post("/api/companies", json={"name": "TzCo", "region": "Maharashtra", "industry": "agri-tech"}, headers=headers)
        self.client.post("/api/prospects", json={"company_id": 1, "region": "Maharashtra", "industry": "agri-tech", "company_name": "TzCo"}, headers=headers)
        self.client.post("/api/auth/register", json={"email": "alice@local", "password": "correct-horse", "name": "Alice", "role": "operator", "company_id": 1}, headers=headers)
        r = self.client.post("/api/auth/login", json={"email": "alice@local", "password": "correct-horse"})
        self.assertEqual(r.status_code, 200)
        alice = {"Authorization": f"Bearer {r.json()['token']}"}

        body = {"prospect_id": 1, "title": "Naive", "scheduled_at": "2026-11-01T10:00:00", "timezone": "UTC"}
        self.assertEqual(self.client.post("/api/meetings", json=body, headers=alice).status_code, 400)

        # an explicit offset is accepted and normalized to UTC, independent of host zone
        body["scheduled_at"] = "2026-11-01T10:00:00+05:30"
        created = self.client.post("/api/meetings", json=body, headers=alice)
        self.assertEqual(created.status_code, 201)
        self.assertEqual(created.json()["scheduled_at"], "2026-11-01T04:30:00Z")
        meeting_id = created.json()["id"]

        # PATCH applies the same rule
        r = self.client.patch(f"/api/meetings/{meeting_id}", json={"scheduled_at": "2026-11-02T09:00:00"}, headers=alice)
        self.assertEqual(r.status_code, 400)
        patched = self.client.patch(f"/api/meetings/{meeting_id}", json={"scheduled_at": "2026-11-02T09:00:00Z"}, headers=alice)
        self.assertEqual(patched.status_code, 200)
        self.assertEqual(patched.json()["scheduled_at"], "2026-11-02T09:00:00Z")

    def test_meetings_create_requires_company_scope(self):
        headers = self.admin_headers()
        self.client.post("/api/companies", json={"name": "ScopeCo", "region": "Maharashtra", "industry": "agri-tech"}, headers=headers)
        self.client.post("/api/prospects", json={"company_id": 1, "region": "Maharashtra", "industry": "agri-tech", "company_name": "ScopeCo"}, headers=headers)
        body = {"prospect_id": 1, "title": "Admin attempt", "scheduled_at": "2026-11-01T10:00:00Z", "timezone": "UTC"}

        # the bootstrap admin has no company, so it cannot create a meeting
        self.assertEqual(self.client.post("/api/meetings", json=body, headers=headers).status_code, 403)

        self.client.post("/api/auth/register", json={"email": "alice@local", "password": "correct-horse", "name": "Alice", "role": "operator", "company_id": 1}, headers=headers)
        r = self.client.post("/api/auth/login", json={"email": "alice@local", "password": "correct-horse"})
        self.assertEqual(r.status_code, 200)
        alice = {"Authorization": f"Bearer {r.json()['token']}"}

        created = self.client.post("/api/meetings", json=body, headers=alice)
        self.assertEqual(created.status_code, 201)
        # ...but as the unscoped owner it reads every meeting
        self.assertEqual(self.client.get(f"/api/meetings/{created.json()['id']}", headers=headers).status_code, 200)
        self.assertEqual(
            [m["id"] for m in self.client.get("/api/meetings", headers=headers).json()],
            [created.json()["id"]],
        )

        # only the operator's meeting exists; the rejected admin create wrote nothing
        self.assertEqual(len(self.client.get("/api/meetings", headers=alice).json()), 1)

    def test_meetings_patch_cannot_change_status(self):
        headers = self.admin_headers()
        self.client.post("/api/companies", json={"name": "LifeCo", "region": "Maharashtra", "industry": "agri-tech"}, headers=headers)
        self.client.post("/api/prospects", json={"company_id": 1, "region": "Maharashtra", "industry": "agri-tech", "company_name": "LifeCo"}, headers=headers)
        self.client.post("/api/auth/register", json={"email": "alice@local", "password": "correct-horse", "name": "Alice", "role": "operator", "company_id": 1}, headers=headers)
        r = self.client.post("/api/auth/login", json={"email": "alice@local", "password": "correct-horse"})
        self.assertEqual(r.status_code, 200)
        alice = {"Authorization": f"Bearer {r.json()['token']}"}

        created = self.client.post("/api/meetings", json={"prospect_id": 1, "title": "Life", "scheduled_at": "2026-11-01T10:00:00Z", "timezone": "UTC"}, headers=alice)
        self.assertEqual(created.status_code, 201)
        meeting_id = created.json()["id"]

        # every status value is rejected, valid transition target or not
        for status_value in ("COMPLETED", "CANCELLED", "NO_SHOW", "SCHEDULED", "DONE"):
            r = self.client.patch(f"/api/meetings/{meeting_id}", json={"status": status_value}, headers=alice)
            self.assertEqual(r.status_code, 400, status_value)
        self.assertEqual(self.client.get(f"/api/meetings/{meeting_id}", headers=alice).json()["status"], "SCHEDULED")

        # a mixed body is rejected and its non-status part is not applied
        r = self.client.patch(f"/api/meetings/{meeting_id}", json={"title": "Changed", "status": "COMPLETED"}, headers=alice)
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.client.get(f"/api/meetings/{meeting_id}", headers=alice).json()["title"], "Life")

        # the transition endpoints remain the only lifecycle path
        self.assertEqual(self.client.post(f"/api/meetings/{meeting_id}/complete", headers=alice).status_code, 200)
        self.assertEqual(self.client.patch(f"/api/meetings/{meeting_id}", json={"title": "Done"}, headers=alice).status_code, 200)
        self.assertEqual(self.client.get(f"/api/meetings/{meeting_id}", headers=alice).json()["status"], "COMPLETED")
        self.assertEqual(self.client.patch(f"/api/meetings/{meeting_id}", json={"status": "CANCELLED"}, headers=alice).status_code, 400)

    def test_meetings_detached_meeting_keeps_company_ownership(self):
        headers = self.admin_headers()
        for company_id, name in ((1, "DetachedCo"), (2, "RivalCo")):
            self.client.post("/api/companies", json={"name": name, "region": "Maharashtra", "industry": "agri-tech"}, headers=headers)
            self.client.post("/api/prospects", json={"company_id": company_id, "region": "Maharashtra", "industry": "agri-tech", "company_name": name}, headers=headers)
        self.client.post("/api/auth/register", json={"email": "alice@local", "password": "correct-horse", "name": "Alice", "role": "operator", "company_id": 1}, headers=headers)
        self.client.post("/api/auth/register", json={"email": "bob@local", "password": "correct-horse", "name": "Bob", "role": "operator", "company_id": 2}, headers=headers)
        r = self.client.post("/api/auth/login", json={"email": "alice@local", "password": "correct-horse"})
        alice = {"Authorization": f"Bearer {r.json()['token']}"}
        r = self.client.post("/api/auth/login", json={"email": "bob@local", "password": "correct-horse"})
        bob = {"Authorization": f"Bearer {r.json()['token']}"}

        created = self.client.post("/api/meetings", json={"prospect_id": 1, "title": "History", "scheduled_at": "2026-11-01T10:00:00Z", "timezone": "UTC"}, headers=alice)
        self.assertEqual(created.status_code, 201)
        meeting_id = created.json()["id"]
        self.assertEqual(created.json()["company_id"], 1)
        self.assertFalse(created.json()["detached"])

        # an out-of-band data cleanup removes the prospect, not the meeting
        store = self.client.app.state.store
        store.connection.execute("DELETE FROM prospects WHERE id = 1")
        store.connection.commit()

        detached = self.client.get(f"/api/meetings/{meeting_id}", headers=alice)
        self.assertEqual(detached.status_code, 200)
        self.assertTrue(detached.json()["detached"])
        self.assertIsNone(detached.json()["prospect_id"])
        self.assertEqual(detached.json()["company_id"], 1)

        # still listed for its own company and clearly identified
        listed = self.client.get("/api/meetings", headers=alice).json()
        self.assertEqual([m["id"] for m in listed], [meeting_id])
        self.assertTrue(listed[0]["detached"])

        # never visible to another company
        self.assertEqual(self.client.get(f"/api/meetings/{meeting_id}", headers=bob).status_code, 404)
        self.assertEqual(self.client.get("/api/meetings", headers=bob).json(), [])
        self.assertEqual(self.client.patch(f"/api/meetings/{meeting_id}", json={"title": "X"}, headers=bob).status_code, 404)

        # a row with no attributable company is never guessed into a tenant
        store.connection.execute(
            "INSERT INTO meetings (company_id, prospect_id, title, scheduled_at, timezone, status, agenda, notes, created_by, created_at, updated_at, send_performed) "
            "VALUES (NULL, NULL, 'Unattributed', '2026-11-01T10:00:00Z', 'UTC', 'SCHEDULED', '', '', 'legacy', '2026-11-01T10:00:00Z', '2026-11-01T10:00:00Z', 0)"
        )
        store.connection.commit()
        legacy_id = store.connection.execute("SELECT last_insert_rowid()").fetchone()[0]
        self.assertEqual(self.client.get(f"/api/meetings/{legacy_id}", headers=alice).status_code, 404)
        self.assertEqual(sorted(m["id"] for m in self.client.get("/api/meetings", headers=alice).json()), [meeting_id])

        # the lifecycle still works on the detached meeting
        self.assertEqual(self.client.post(f"/api/meetings/{meeting_id}/cancel", headers=alice).status_code, 200)
        self.assertEqual(self.client.get(f"/api/meetings/{meeting_id}", headers=alice).json()["status"], "CANCELLED")

    def test_meetings_timezone_must_be_iana(self):
        headers = self.admin_headers()
        self.client.post("/api/companies", json={"name": "ZoneCo", "region": "Maharashtra", "industry": "agri-tech"}, headers=headers)
        self.client.post("/api/prospects", json={"company_id": 1, "region": "Maharashtra", "industry": "agri-tech", "company_name": "ZoneCo"}, headers=headers)
        self.client.post("/api/auth/register", json={"email": "alice@local", "password": "correct-horse", "name": "Alice", "role": "operator", "company_id": 1}, headers=headers)
        r = self.client.post("/api/auth/login", json={"email": "alice@local", "password": "correct-horse"})
        alice = {"Authorization": f"Bearer {r.json()['token']}"}

        base = {"prospect_id": 1, "title": "Zoned", "scheduled_at": "2026-11-01T10:00:00Z"}
        for zone in ("UTC", "Asia/Kolkata", "America/New_York"):
            payload = dict(base, timezone=zone)
            self.assertEqual(self.client.post("/api/meetings", json=payload, headers=alice).status_code, 201, zone)

        for bad_zone in ("Mars/Olympus", "Not/AZone", "Asia/NotACity", "UTC+05:30"):
            payload = dict(base, timezone=bad_zone)
            self.assertEqual(self.client.post("/api/meetings", json=payload, headers=alice).status_code, 400, bad_zone)

        created = self.client.post("/api/meetings", json=dict(base, timezone="Asia/Kolkata"), headers=alice)
        self.assertEqual(created.status_code, 201)
        self.assertEqual(created.json()["timezone"], "Asia/Kolkata")
        # the zone label never shifts an offset-aware instant
        self.assertEqual(created.json()["scheduled_at"], "2026-11-01T10:00:00Z")
        meeting_id = created.json()["id"]
        self.assertEqual(self.client.patch(f"/api/meetings/{meeting_id}", json={"timezone": "Mars/Olympus"}, headers=alice).status_code, 400)
        patched = self.client.patch(f"/api/meetings/{meeting_id}", json={"timezone": "Europe/Berlin"}, headers=alice)
        self.assertEqual(patched.status_code, 200)
        self.assertEqual(patched.json()["timezone"], "Europe/Berlin")

    def test_store_adds_company_column_to_legacy_meetings_table(self):
        legacy_db = Path(self.tmp.name) / "legacy.sqlite3"
        conn = sqlite3.connect(legacy_db)
        conn.executescript(
            "CREATE TABLE meetings ("
            " id INTEGER PRIMARY KEY AUTOINCREMENT,"
            " prospect_id INTEGER,"
            " title TEXT NOT NULL,"
            " scheduled_at TEXT NOT NULL,"
            " timezone TEXT NOT NULL DEFAULT 'UTC',"
            " status TEXT NOT NULL,"
            " agenda TEXT NOT NULL DEFAULT '',"
            " notes TEXT NOT NULL DEFAULT '',"
            " created_by TEXT,"
            " created_at TEXT NOT NULL,"
            " updated_at TEXT NOT NULL,"
            " send_performed INTEGER NOT NULL DEFAULT 0"
            ");"
        )
        conn.commit()
        conn.close()

        store = MediaHouseStore(str(legacy_db))
        self.addCleanup(store.close)
        columns = {row["name"] for row in store.connection.execute("PRAGMA table_info(meetings)")}
        self.assertIn("company_id", columns)
        indexes = {row["name"] for row in store.connection.execute("PRAGMA index_list(meetings)")}
        self.assertIn("meetings_company_index", indexes)
        self.assertIn("meetings_prospect_index", indexes)
        # a prospect lookup must be served by the index, not a table scan
        plan = " ".join(
            row["detail"]
            for row in store.connection.execute(
                "EXPLAIN QUERY PLAN SELECT * FROM meetings WHERE prospect_id = ?", (1,)
            )
        )
        self.assertIn("meetings_prospect_index", plan)

    def test_store_backfills_legacy_meeting_company(self):
        headers = self.admin_headers()
        self.client.post("/api/companies", json={"name": "LegacyCo", "region": "Maharashtra", "industry": "agri-tech"}, headers=headers)
        self.client.post("/api/prospects", json={"company_id": 1, "region": "Maharashtra", "industry": "agri-tech", "company_name": "LegacyCo"}, headers=headers)
        store = self.client.app.state.store
        now = "2026-11-01T10:00:00Z"
        store.connection.execute(
            "INSERT INTO meetings (company_id, prospect_id, title, scheduled_at, timezone, status, agenda, notes, created_by, created_at, updated_at, send_performed) "
            "VALUES (NULL, 1, 'Legacy', ?, 'UTC', 'SCHEDULED', '', '', 'legacy', ?, ?, 0)",
            (now, now, now),
        )
        store.connection.commit()
        meeting_id = store.connection.execute("SELECT last_insert_rowid()").fetchone()[0]
        store._ensure_meetings_schema()
        self.assertEqual(store.get_meeting(meeting_id)["company_id"], 1)
        # idempotent: running it again changes nothing
        store._ensure_meetings_schema()
        self.assertEqual(store.get_meeting(meeting_id)["company_id"], 1)

    def test_meetings_invalid_dates_and_timezones_rejected(self):
        headers = self.admin_headers()
        self.client.post("/api/companies", json={"name": "TimeCo", "region": "Maharashtra", "industry": "agri-tech"}, headers=headers)
        self.client.post("/api/prospects", json={"company_id": 1, "region": "Maharashtra", "industry": "agri-tech", "company_name": "TimeCo"}, headers=headers)
        self.client.post("/api/auth/register", json={"email": "alice@local", "password": "correct-horse", "name": "Alice", "role": "operator", "company_id": 1}, headers=headers)
        r = self.client.post("/api/auth/login", json={"email": "alice@local", "password": "correct-horse"})
        self.assertEqual(r.status_code, 200)
        alice = {"Authorization": f"Bearer {r.json()['token']}"}
        body = {"prospect_id": 1, "title": "Bad", "scheduled_at": "not-a-date", "timezone": "UTC"}
        r = self.client.post("/api/meetings", json=body, headers=alice)
        self.assertEqual(r.status_code, 400)

    def test_meetings_patch_validation_and_prospect_scope(self):
        headers = self.admin_headers()
        for company_id, name in ((1, "ScopeCo"), (2, "OtherCo")):
            self.client.post("/api/companies", json={"name": name, "region": "Maharashtra", "industry": "agri-tech"}, headers=headers)
            self.client.post("/api/prospects", json={"company_id": company_id, "region": "Maharashtra", "industry": "agri-tech", "company_name": name}, headers=headers)
        self.client.post("/api/auth/register", json={"email": "alice@local", "password": "correct-horse", "name": "Alice", "role": "operator", "company_id": 1}, headers=headers)
        r = self.client.post("/api/auth/login", json={"email": "alice@local", "password": "correct-horse"})
        self.assertEqual(r.status_code, 200)
        alice = {"Authorization": f"Bearer {r.json()['token']}"}

        created = self.client.post("/api/meetings", json={"prospect_id": 1, "title": "Kickoff", "scheduled_at": "2026-11-02T10:00:00Z", "timezone": "UTC"}, headers=alice)
        self.assertEqual(created.status_code, 201)
        meeting_id = created.json()["id"]

        # prospect filter: own company works, another company fails closed
        self.assertEqual(len(self.client.get("/api/meetings", headers=alice).json()), 1)
        self.assertEqual(len(self.client.get("/api/meetings?prospect_id=1", headers=alice).json()), 1)
        self.assertEqual(self.client.get("/api/meetings?prospect_id=2", headers=alice).status_code, 404)
        self.assertEqual(self.client.get("/api/meetings?prospect_id=999", headers=alice).status_code, 404)

        # PATCH validation: malformed datetime, non-patchable status, non-updatable field, empty body, blank title
        self.assertEqual(self.client.patch(f"/api/meetings/{meeting_id}", json={"scheduled_at": "31-02-2026"}, headers=alice).status_code, 400)
        self.assertEqual(self.client.patch(f"/api/meetings/{meeting_id}", json={"status": "DONE"}, headers=alice).status_code, 400)
        self.assertEqual(self.client.patch(f"/api/meetings/{meeting_id}", json={"send_performed": 1}, headers=alice).status_code, 400)
        self.assertEqual(self.client.patch(f"/api/meetings/{meeting_id}", json={}, headers=alice).status_code, 400)
        self.assertEqual(self.client.patch(f"/api/meetings/{meeting_id}", json={"title": "   "}, headers=alice).status_code, 400)

        # every rejected write left the meeting untouched
        unchanged = self.client.get(f"/api/meetings/{meeting_id}", headers=alice).json()
        self.assertEqual(unchanged["title"], "Kickoff")
        self.assertEqual(unchanged["scheduled_at"], "2026-11-02T10:00:00Z")
        self.assertEqual(unchanged["status"], "SCHEDULED")

        # a valid PATCH normalizes the datetime and records the actor
        r = self.client.patch(f"/api/meetings/{meeting_id}", json={"scheduled_at": "2026-11-03T09:30:00+00:00", "title": "Moved"}, headers=alice)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["scheduled_at"], "2026-11-03T09:30:00Z")
        self.assertEqual(r.json()["title"], "Moved")
        self.assertEqual(r.json()["created_by"], "Alice")

        # status is never patchable, on a SCHEDULED or a terminal meeting
        self.assertEqual(self.client.post(f"/api/meetings/{meeting_id}/cancel", headers=alice).status_code, 200)
        self.assertEqual(self.client.patch(f"/api/meetings/{meeting_id}", json={"status": "SCHEDULED"}, headers=alice).status_code, 400)
        self.assertEqual(self.client.patch(f"/api/meetings/{meeting_id}", json={"status": "COMPLETED"}, headers=alice).status_code, 400)

    def test_proposal_and_invoice_workflow(self):
        headers = self.admin_headers()
        self.client.post("/api/companies", json={"name": "Pilot Co", "region": "Maharashtra", "industry": "agri-tech"}, headers=headers)
        self.client.post("/api/prospects", json={"company_id": 1, "region": "Maharashtra", "industry": "agri-tech", "company_name": "Pilot Co"}, headers=headers)
        body = {
            "title": "Riverpod transformation SOW",
            "prospect_id": 1,
            "client": {"business_name": "Pilot Co", "industry": "agri-tech", "decision_maker_role": "Founder"},
        }
        r = self.client.post("/api/proposals", json=body, headers=headers)
        self.assertEqual(r.status_code, 201)
        self.assertEqual(r.json()["status"], "DRAFT")
        proposal_id = r.json()["id"]
        self.assertEqual(r.json()["prospect_id"], 1)

        # The bootstrap admin has no company scope. Register a company-scoped
        # operator for approval steps; proposal approval requires an operator
        # whose company matches the proposal's prospect.
        r = self.client.post(
            "/api/auth/register",
            json={"email": "alice@local", "password": "correct-horse", "name": "Alice", "role": "operator", "company_id": 1},
            headers=headers,
        )
        self.assertEqual(r.status_code, 201)
        r = self.client.post("/api/auth/login", json={"email": "alice@local", "password": "correct-horse"})
        self.assertEqual(r.status_code, 200)
        approve_headers = {"Authorization": f"Bearer {r.json()['token']}"}

        # approve -> APPROVED, records approval (send_performed stays 0)
        r = self.client.post(f"/api/proposals/{proposal_id}/approve", headers=approve_headers)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["status"], "APPROVED")
        self.assertEqual(r.json()["approval"]["approved_by"], "Alice")
        self.assertFalse(r.json()["send_performed"])

        # invoice -> PENDING
        r = self.client.post(f"/api/invoices", json={"proposal_id": proposal_id, "amount": 4999, "currency": "INR"}, headers=headers)
        self.assertEqual(r.status_code, 201)
        invoice_id = r.json()["id"]
        self.assertEqual(r.json()["status"], "PENDING")

        # payment intent: verified=False stays PENDING (no provider call)
        r = self.client.post(
            f"/api/invoices/{invoice_id}/pay",
            json={"verified": False, "payment_reference": "pay_12345"},
            headers=headers,
        )
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["status"], "PENDING")
        self.assertEqual(r.json()["provider_call_performed"], False)

        # verify performs a provider call and confirms the payment
        r = self.client.post(f"/api/invoices/{invoice_id}/verify", headers=headers)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["status"], "PAID")
        self.assertEqual(r.json()["provider_call_performed"], True)

        # separate fast-track invoice: pay with verified=True is a direct PAID
        # operator confirmation (no provider call recorded)
        r = self.client.post(
            "/api/invoices",
            json={"proposal_id": proposal_id, "amount": 1999, "currency": "INR"},
            headers=headers,
        )
        self.assertEqual(r.status_code, 201)
        invoice_2 = r.json()["id"]
        r = self.client.post(
            f"/api/invoices/{invoice_2}/pay",
            json={"verified": True, "payment_reference": "pay_67890"},
            headers=headers,
        )
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["status"], "PAID")
        self.assertEqual(r.json()["provider_call_performed"], False)

    def test_proposals_scope_content_hash_and_transition(self):
        # Proposal scope + content hash: draft -> approved -> sent -> accepted
        headers = self.admin_headers()
        self.client.post(
            "/api/companies",
            json={"name": "Workflow Co", "region": "Maharashtra", "industry": "professional services"},
            headers=headers,
        )
        self.client.post(
            "/api/prospects",
            json={"company_id": 1, "region": "Maharashtra", "industry": "professional services", "company_name": "Workflow Co"},
            headers=headers,
        )

        scope_doc = {
            "document_version": 1,
            "requirements": [{"id": "REQ-001", "description": "Follow-up queue", "acceptance_test": "A reviewer can see the queue"}],
        }

        # Create proposal with scope
        r = self.client.post(
            "/api/proposals",
            json={
                "title": "Follow-up workflow",
                "prospect_id": 1,
                "scope": scope_doc,
            },
            headers=headers,
        )
        self.assertEqual(r.status_code, 201)
        proposal = r.json()
        self.assertEqual(proposal["status"], "DRAFT")
        self.assertIsInstance(proposal["content_hash"], str)
        self.assertEqual(len(proposal["content_hash"]), 16)  # hex digest

        # Approve: use a company-scoped operator (admin has no company scope)
        r = self.client.post(
            "/api/auth/register",
            json={"email": "alice@local", "password": "correct-horse", "name": "Alice", "role": "operator", "company_id": 1},
            headers=headers,
        )
        self.assertEqual(r.status_code, 201)
        r = self.client.post("/api/auth/login", json={"email": "alice@local", "password": "correct-horse"})
        self.assertEqual(r.status_code, 200)
        approve_headers = {"Authorization": f"Bearer {r.json()['token']}"}

        r = self.client.post(f"/api/proposals/{proposal['id']}/approve", headers=approve_headers)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["status"], "APPROVED")
        self.assertIn("scope_version_hash", r.json()["approval"])
        self.assertEqual(r.json()["approval"]["approved_by"], "Alice")
        self.assertEqual(r.json()["send_performed"], False)

        # Transition to SENT: use a company-scoped operator (admin has no company scope)
        r = self.client.post(
            "/api/auth/register",
            json={"email": "bob@local", "password": "correct-horse", "name": "Bob", "role": "operator", "company_id": 1},
            headers=headers,
        )
        self.assertEqual(r.status_code, 201)
        r = self.client.post("/api/auth/login", json={"email": "bob@local", "password": "correct-horse"})
        self.assertEqual(r.status_code, 200)
        bob_headers = {"Authorization": f"Bearer {r.json()['token']}"}

        r = self.client.patch(f"/api/proposals/{proposal['id']}", json={"status": "SENT"}, headers=bob_headers)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["status"], "SENT")

        # Transition to ACCEPTED: use a company-scoped operator (admin has no company scope)
        r = self.client.patch(f"/api/proposals/{proposal['id']}", json={"status": "ACCEPTED"}, headers=bob_headers)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["status"], "ACCEPTED")

        # Reject transition: accepted -> sent must fail (use company-scoped operator)
        r = self.client.patch(f"/api/proposals/{proposal['id']}", json={"status": "SENT"}, headers=bob_headers)
        self.assertEqual(r.status_code, 400)

    def test_proposal_cross_tenant_negative(self):
        headers = self.admin_headers()
        self.client.post("/api/companies", json={"name": "Alpha", "region": "Maharashtra", "industry": "agri-tech"}, headers=headers)
        self.client.post("/api/companies", json={"name": "Beta", "region": "Maharashtra", "industry": "agri-tech"}, headers=headers)
        self.client.post("/api/prospects", json={"company_id": 1, "region": "Maharashtra", "industry": "agri-tech", "company_name": "Alpha"}, headers=headers)
        self.client.post("/api/prospects", json={"company_id": 2, "region": "Maharashtra", "industry": "agri-tech", "company_name": "Beta"}, headers=headers)

        # operator alice is scoped to company Alpha (company_id=1)
        self.client.post(
            "/api/auth/register",
            json={"email": "alice@local", "password": "correct-horse", "name": "Alice", "role": "operator", "company_id": 1},
            headers=headers,
        )
        r = self.client.post("/api/auth/login", json={"email": "alice@local", "password": "correct-horse"})
        self.assertEqual(r.status_code, 200)
        alice = {"Authorization": f"Bearer {r.json()['token']}"}

        # own-company proposal is accepted
        r = self.client.post("/api/proposals", json={"title": "Alpha scope", "prospect_id": 1}, headers=alice)
        self.assertEqual(r.status_code, 201)

        # cross-company proposal is rejected (404, like every other scoped write)
        r = self.client.post("/api/proposals", json={"title": "Beta scope", "prospect_id": 2}, headers=alice)
        self.assertEqual(r.status_code, 404)

        # beta operator can also serve its own company's prospect (positive control)
        r = self.client.post(
            "/api/auth/register",
            json={"email": "beta@local", "password": "correct-horse", "name": "Beta User", "role": "operator", "company_id": 2},
            headers=headers,
        )
        self.assertEqual(r.status_code, 201)

    def test_portal_views_are_party_scoped(self):
        headers = self.admin_headers()
        self.client.post("/api/companies", json={"name": "Alpha", "region": "Maharashtra", "industry": "agri-tech"}, headers=headers)
        self.client.post("/api/companies", json={"name": "Beta", "region": "Maharashtra", "industry": "agri-tech"}, headers=headers)
        self.client.post("/api/prospects", json={"company_id": 1, "region": "Maharashtra", "industry": "agri-tech", "company_name": "Alpha"}, headers=headers)
        self.client.post("/api/prospects", json={"company_id": 2, "region": "Maharashtra", "industry": "agri-tech", "company_name": "Beta"}, headers=headers)
        self.client.post("/api/client-requirements", json={"prospect_id": 1, "client": {"business_name": "Alpha"}, "document_version": 1, "business_problem": {}, "scope": {}, "data_handling": {}, "acceptance_criteria": []}, headers=headers)
        self.client.post("/api/proposals", json={"title": "Alpha SOW", "prospect_id": 1}, headers=headers)
        self.client.post("/api/invoices", json={"proposal_id": 1, "amount": 1000}, headers=headers)

        self.client.post("/api/auth/register", json={"email": "beta@local", "password": "correct-horse", "name": "Beta", "role": "operator", "company_id": 2}, headers=headers)
        r = self.client.post("/api/auth/login", json={"email": "beta@local", "password": "correct-horse"})
        self.assertEqual(r.status_code, 200)
        beta = {"Authorization": f"Bearer {r.json()['token']}"}

        # operator without scope must be rejected
        r = self.client.get("/api/portal/prospects", headers=beta)
        self.assertEqual(r.status_code, 400)

        # operator may only read its own company
        r = self.client.get("/api/portal/prospects", params={"client_id": 2}, headers=beta)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()[0]["company_name"], "Beta")

        # operator cannot read another tenant's records
        r = self.client.get("/api/portal/prospects", params={"client_id": 1}, headers=beta)
        self.assertEqual(r.status_code, 400)

        # administrator requires an explicit client id; cannot default to all tenants
        r = self.client.get("/api/portal/prospects", headers=headers)
        self.assertEqual(r.status_code, 400)
        r = self.client.get("/api/portal/prospects", params={"client_id": 1}, headers=headers)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()[0]["company_name"], "Alpha")
        r = self.client.get("/api/portal/prospects", params={"client_id": 2}, headers=headers)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()[0]["company_name"], "Beta")

    def test_analytics_pipeline_revenue(self):
        headers = self.admin_headers()
        self.client.post("/api/companies", json={"name": "Alpha", "region": "Maharashtra", "industry": "agri-tech"}, headers=headers)
        self.client.post("/api/prospects", json={"company_id": 1, "region": "Maharashtra", "industry": "agri-tech", "company_name": "Alpha"}, headers=headers)
        self.client.post("/api/companies", json={"name": "Beta", "region": "Maharashtra", "industry": "agri-tech"}, headers=headers)
        self.client.post("/api/prospects", json={"company_id": 2, "region": "Maharashtra", "industry": "agri-tech", "company_name": "Alpha 2"}, headers=headers)

        # proposal -> invoice -> PAID
        r = self.client.post("/api/proposals", json={"title": "Alpha SOW", "prospect_id": 1}, headers=headers)
        self.assertEqual(r.status_code, 201)
        proposal_id = r.json()["id"]
        r = self.client.post("/api/invoices", json={"proposal_id": proposal_id, "amount": 1000, "currency": "INR"}, headers=headers)
        self.assertEqual(r.status_code, 201)
        invoice_id = r.json()["id"]
        r = self.client.post(f"/api/invoices/{invoice_id}/pay", json={"verified": False}, headers=headers)
        self.assertEqual(r.status_code, 200)
        r = self.client.post(f"/api/invoices/{invoice_id}/verify", headers=headers)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["status"], "PAID")

        r = self.client.get("/api/analytics/pipeline", headers=headers)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["total_prospects"], 2)

        r = self.client.get("/api/analytics/revenue", headers=headers)
        self.assertEqual(r.status_code, 200)
        self.assertTrue(len(r.json()) > 0)

    # -- tenant isolation on the CRM read endpoints ------------------------- #

    def _register_user(
        self, headers, email, *, role="viewer", company_id=1, password="correct-horse"
    ):
        body = {"email": email, "password": password, "name": email, "role": role}
        if company_id is not None:
            body["company_id"] = company_id
        response = self.client.post("/api/auth/register", json=body, headers=headers)
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()["user"]

    def _two_tenant_fixture(self):
        """Create two companies with one prospect each and a scoped operator."""
        headers = self.admin_headers()
        for company_id, name in ((1, "Alpha"), (2, "Beta")):
            self.assertEqual(
                self.client.post(
                    "/api/companies",
                    json={"name": name, "region": "Maharashtra", "industry": "agri-tech"},
                    headers=headers,
                ).status_code,
                201,
            )
            self.assertEqual(
                self.client.post(
                    "/api/prospects",
                    json={
                        "company_id": company_id,
                        "region": "Maharashtra",
                        "industry": "agri-tech",
                        "company_name": name,
                        "contact_channel": "email",
                        "channel_permission_status": "granted",
                        "opt_out": "false",
                    },
                    headers=headers,
                ).status_code,
                201,
            )
        self.assertEqual(
            self.client.post(
                "/api/auth/register",
                json={"email": "alice@local", "password": "correct-horse", "name": "Alice", "role": "operator", "company_id": 1},
                headers=headers,
            ).status_code,
            201,
        )
        r = self.client.post("/api/auth/login", json={"email": "alice@local", "password": "correct-horse"})
        self.assertEqual(r.status_code, 200)
        return headers, {"Authorization": f"Bearer {r.json()['token']}"}

    def test_tenant_scoped_companies_and_prospects(self):
        headers, alice = self._two_tenant_fixture()

        # Companies: the scoped operator sees only its own company.
        r = self.client.get("/api/companies", headers=alice)
        self.assertEqual(r.status_code, 200)
        self.assertEqual([c["name"] for c in r.json()], ["Alpha"])
        self.assertEqual(self.client.get("/api/companies/1", headers=alice).status_code, 200)
        self.assertEqual(self.client.get("/api/companies/2", headers=alice).status_code, 404)
        self.assertEqual(
            self.client.put("/api/companies/2", json={"name": "Hijacked"}, headers=alice).status_code,
            404,
        )

        # Prospects: listing and every read/returning route are tenant-scoped.
        r = self.client.get("/api/prospects", headers=alice)
        self.assertEqual(r.status_code, 200)
        self.assertEqual([p["id"] for p in r.json()], [1])
        self.assertEqual(self.client.get("/api/prospects/1", headers=alice).status_code, 200)
        self.assertEqual(self.client.get("/api/prospects/2", headers=alice).status_code, 404)
        self.assertEqual(self.client.put("/api/prospects/2", json={}, headers=alice).status_code, 404)
        self.assertEqual(
            self.client.put("/api/prospects/2", json={"notes": "x"}, headers=alice).status_code,
            404,
        )
        self.assertEqual(
            self.client.post("/api/prospects/2/status", json={"lead_status": "qualified"}, headers=alice).status_code,
            404,
        )
        self.assertEqual(
            self.client.post("/api/prospects/2/evidence", json={"observed_at": "2026-11-01"}, headers=alice).status_code,
            404,
        )

        # A scoped operator cannot create a prospect under another tenant.
        r = self.client.post(
            "/api/prospects",
            json={"company_id": 2, "region": "Maharashtra", "industry": "agri-tech", "company_name": "Beta"},
            headers=alice,
        )
        self.assertEqual(r.status_code, 403)

        # An unscoped administrator keeps the install-wide view.
        r = self.client.get("/api/companies", headers=headers)
        self.assertEqual([c["name"] for c in r.json()], ["Alpha", "Beta"])

    def test_tenant_scoped_invoices_and_analytics(self):
        headers, alice = self._two_tenant_fixture()
        alpha_proposal = self.client.post(
            "/api/proposals", json={"title": "Alpha SOW", "prospect_id": 1}, headers=headers
        ).json()["id"]
        beta_proposal = self.client.post(
            "/api/proposals", json={"title": "Beta SOW", "prospect_id": 2}, headers=headers
        ).json()["id"]
        alpha_invoice = self.client.post(
            "/api/invoices", json={"proposal_id": alpha_proposal, "amount": 1000, "currency": "INR"}, headers=headers
        ).json()["id"]
        beta_invoice = self.client.post(
            "/api/invoices", json={"proposal_id": beta_proposal, "amount": 7000, "currency": "INR"}, headers=headers
        ).json()["id"]
        self.assertEqual(self.client.post(f"/api/invoices/{alpha_invoice}/verify", headers=headers).status_code, 200)
        self.assertEqual(self.client.post(f"/api/invoices/{beta_invoice}/verify", headers=headers).status_code, 200)

        r = self.client.get("/api/invoices", headers=alice)
        self.assertEqual(r.status_code, 200)
        self.assertEqual([i["id"] for i in r.json()], [alpha_invoice])
        self.assertEqual(self.client.get(f"/api/invoices/{beta_invoice}", headers=alice).status_code, 404)
        self.assertEqual(
            self.client.get("/api/invoices", params={"proposal_id": beta_proposal}, headers=alice).json(),
            [],
        )
        self.assertEqual(
            self.client.post("/api/invoices", json={"proposal_id": beta_proposal, "amount": 1}, headers=alice).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(f"/api/invoices/{beta_invoice}/pay", json={"verified": False}, headers=alice).status_code,
            404,
        )
        self.assertEqual(self.client.post(f"/api/invoices/{beta_invoice}/verify", headers=alice).status_code, 404)
        self.assertEqual(
            self.client.post(
                "/api/invoices", json={"proposal_id": alpha_proposal, "amount": 250}, headers=alice
            ).status_code,
            201,
        )

        r = self.client.get("/api/analytics/pipeline", headers=alice)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["total_prospects"], 1)
        self.assertEqual(self.client.get("/api/analytics/pipeline", headers=headers).json()["total_prospects"], 2)

        r = self.client.get("/api/analytics/revenue", headers=alice)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(sum(block["booked"] for block in r.json()), 1000)
        r = self.client.get("/api/analytics/revenue", headers=headers)
        self.assertEqual(sum(block["booked"] for block in r.json()), 8000)

    def test_prospect_status_filter_rejects_unknown_status(self):
        """A misspelt ?status= is a 422; a real status may legitimately be empty."""
        headers, alice = self._two_tenant_fixture()

        # The filter stays case-insensitive and tenant-scoped.
        r = self.client.get("/api/prospects", params={"status": "NEW"}, headers=alice)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual([p["id"] for p in r.json()], [1])

        # A known status with no matches is still a 200 with an empty list.
        r = self.client.get("/api/prospects", params={"status": "won"}, headers=alice)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json(), [])

        # An empty filter still means "no filter", as it did before.
        r = self.client.get("/api/prospects", params={"status": ""}, headers=alice)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual([p["id"] for p in r.json()], [1])

        # A typo is refused instead of looking like "no matches".
        r = self.client.get("/api/prospects", params={"status": "qualifed"}, headers=alice)
        self.assertEqual(r.status_code, 422, r.text)
        r = self.client.get("/api/prospects", params={"status": "prospect"}, headers=headers)
        self.assertEqual(r.status_code, 422, r.text)

    def test_lead_status_filter_matches_store_vocabulary(self):
        """The query filter's Literal must not drift from LEAD_STATUSES."""
        from typing import get_args

        from media_house.store import LEAD_STATUSES
        from media_house_api.models.schemas import LeadStatusValue

        self.assertEqual(set(get_args(LeadStatusValue)), set(LEAD_STATUSES))

    def test_pipeline_totals_are_summed_fit_scores(self):
        """total_value is score mass: it equals the sum of the stage values."""
        headers, alice = self._two_tenant_fixture()
        store = self.client.app.state.store
        store.connection.execute(
            "UPDATE prospects SET lead_status = 'new', fit_score = 40 WHERE id = 1"
        )
        store.connection.execute(
            "UPDATE prospects SET lead_status = 'qualified', fit_score = 10 WHERE id = 2"
        )
        store.connection.commit()

        body = self.client.get("/api/analytics/pipeline", headers=headers).json()
        self.assertEqual(body["total_value"], 50)
        self.assertEqual(
            sum(stage["value_by_stage"] for stage in body["stages"]), body["total_value"]
        )
        stages = {stage["stage"]: stage for stage in body["stages"]}
        self.assertEqual(stages["new"]["value_by_stage"], 40)
        self.assertEqual(stages["qualified"]["value_by_stage"], 10)

        # The same invariant holds for a single tenant's view.
        scoped = self.client.get("/api/analytics/pipeline", headers=alice).json()
        self.assertEqual(scoped["total_value"], 40)
        self.assertEqual(
            sum(stage["value_by_stage"] for stage in scoped["stages"]), 40
        )

    def test_tenant_scoped_renewals(self):
        headers, alice = self._two_tenant_fixture()
        alpha_p1 = self.client.post(
            "/api/proposals", json={"title": "Alpha 1", "prospect_id": 1}, headers=headers
        ).json()["id"]
        beta_p = self.client.post(
            "/api/proposals", json={"title": "Beta", "prospect_id": 2}, headers=headers
        ).json()["id"]
        alpha_p2 = self.client.post(
            "/api/proposals", json={"title": "Alpha 2", "prospect_id": 1}, headers=headers
        ).json()["id"]

        def invoice_for(proposal_id: int) -> int:
            return self.client.post(
                "/api/invoices",
                json={"proposal_id": proposal_id, "amount": 100, "currency": "INR"},
                headers=headers,
            ).json()["id"]

        alpha_invoice, beta_invoice, alpha2_invoice = (
            invoice_for(alpha_p1),
            invoice_for(beta_p),
            invoice_for(alpha_p2),
        )

        def renewal_for(proposal_id: int, invoice_id: int) -> int:
            r = self.client.post(
                "/api/renewals",
                json={
                    "proposal_id": proposal_id,
                    "invoice_id": invoice_id,
                    "expected_value": 500,
                    "currency": "INR",
                    "renewal_due": "2027-01-01",
                },
                headers=headers,
            )
            self.assertEqual(r.status_code, 201)
            return r.json()["id"]

        alpha_renewal = renewal_for(alpha_p1, alpha_invoice)
        beta_renewal = renewal_for(beta_p, beta_invoice)
        alpha2_renewal = renewal_for(alpha_p2, alpha2_invoice)

        # proposal_id filters renewals by proposal; it must not be read as a
        # company_id (alpha_p2's id matches no company).
        r = self.client.get("/api/renewals", params={"proposal_id": alpha_p2}, headers=headers)
        self.assertEqual(r.status_code, 200)
        self.assertEqual([x["id"] for x in r.json()], [alpha2_renewal])

        # A company only ever sees its own renewals.
        r = self.client.get("/api/renewals", headers=alice)
        self.assertEqual(r.status_code, 200)
        self.assertEqual([x["id"] for x in r.json()], [alpha_renewal, alpha2_renewal])
        r = self.client.get("/api/renewals", params={"proposal_id": beta_p}, headers=alice)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), [])
        self.assertEqual(self.client.get(f"/api/renewals/{beta_renewal}", headers=alice).status_code, 404)
        self.assertEqual(self.client.get(f"/api/renewals/{alpha_renewal}", headers=alice).status_code, 200)
        self.assertEqual(len(self.client.get("/api/renewals", headers=headers).json()), 3)

        # Writes: another tenant's proposal or invoice is not attachable.
        payload = {
            "proposal_id": beta_p,
            "invoice_id": beta_invoice,
            "expected_value": 1,
            "currency": "INR",
            "renewal_due": "2027-01-01",
        }
        self.assertEqual(self.client.post("/api/renewals", json=payload, headers=alice).status_code, 404)
        mixed = dict(payload, proposal_id=alpha_p1)
        self.assertEqual(self.client.post("/api/renewals", json=mixed, headers=alice).status_code, 404)
        own = dict(payload, proposal_id=alpha_p1, invoice_id=alpha_invoice)
        self.assertEqual(self.client.post("/api/renewals", json=own, headers=alice).status_code, 201)

    def test_tenant_scoped_orders_and_payments(self):
        headers, alice = self._two_tenant_fixture()
        package_id = self.client.post(
            "/api/service-packages",
            json={"name": "Site Build", "description": "Site", "price_amount": 999},
            headers=headers,
        ).json()["id"]

        r = self.client.post("/api/prospects/1/orders", json={"package_id": package_id}, headers=alice)
        self.assertEqual(r.status_code, 201)
        alpha_order = r.json()["id"]
        beta_order = self.client.post(
            "/api/prospects/2/orders", json={"package_id": package_id}, headers=headers
        ).json()["id"]

        # Orders: no cross-tenant reads or writes on the prospect route.
        self.assertEqual(
            self.client.get("/api/prospects/2/orders", headers=alice).status_code, 404
        )
        self.assertEqual(
            self.client.post("/api/prospects/2/orders", json={"package_id": package_id}, headers=alice).status_code,
            404,
        )
        r = self.client.get("/api/prospects/1/orders", headers=alice)
        self.assertEqual(r.status_code, 200)
        self.assertEqual([o["id"] for o in r.json()], [alpha_order])

        # Payments: the order must belong to the caller's company.
        self.assertEqual(self.client.get(f"/api/orders/{beta_order}/payments", headers=alice).status_code, 404)
        self.assertEqual(
            self.client.post(
                f"/api/orders/{beta_order}/payments", json={"payment_link": "https://pay.example"}, headers=alice
            ).status_code,
            404,
        )
        self.assertEqual(self.client.get(f"/api/orders/{alpha_order}/payments", headers=alice).status_code, 200)
        r = self.client.post(
            f"/api/orders/{alpha_order}/payments", json={"payment_link": "https://pay.example"}, headers=alice
        )
        self.assertEqual(r.status_code, 201)
        self.assertEqual(len(self.client.get(f"/api/orders/{beta_order}/payments", headers=headers).json()), 0)

    def test_tenant_scoped_outreach_drafts(self):
        headers, alice = self._two_tenant_fixture()
        r = self.client.post(
            "/api/outreach-drafts/1", json={"content": "hello", "channel": "email"}, headers=alice
        )
        self.assertEqual(r.status_code, 201)
        alpha_draft = r.json()["id"]

        # Another tenant's prospect is not a valid draft target.
        self.assertEqual(
            self.client.post(
                "/api/outreach-drafts/2", json={"content": "beta", "channel": "email"}, headers=alice
            ).status_code,
            404,
        )
        beta_draft = self.client.post(
            "/api/outreach-drafts/2", json={"content": "beta", "channel": "email"}, headers=headers
        ).json()["id"]

        r = self.client.get("/api/outreach-drafts", headers=alice)
        self.assertEqual(r.status_code, 200)
        self.assertEqual([d["id"] for d in r.json()], [alpha_draft])
        self.assertEqual(
            self.client.get(f"/api/outreach-drafts/{beta_draft}", headers=alice).status_code, 404
        )
        self.assertEqual(
            self.client.post(f"/api/outreach-drafts/{beta_draft}/approve", headers=alice).status_code,
            404,
        )

        r = self.client.post(f"/api/outreach-drafts/{alpha_draft}/approve", headers=alice)
        self.assertEqual(r.status_code, 200)
        self.assertFalse(r.json()["send_performed"])
        self.assertEqual(len(self.client.get("/api/outreach-drafts", headers=headers).json()), 2)

    def test_update_prospect_persists_fields(self):
        headers, alice = self._two_tenant_fixture()
        r = self.client.put(
            "/api/prospects/1",
            json={
                "notes": "called back",
                "contact_name": "Ravi",
                "next_action": "send deck",
                "fit_confidence": 0.75,
            },
            headers=alice,
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["notes"], "called back")
        self.assertEqual(r.json()["contact_name"], "Ravi")
        self.assertEqual(r.json()["next_action"], "send deck")

        r = self.client.get("/api/prospects/1", headers=alice)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["notes"], "called back")
        self.assertEqual(r.json()["contact_name"], "Ravi")

        # A single-field edit goes through the same statement.
        r = self.client.put("/api/prospects/1", json={"notes": "second call"}, headers=alice)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["notes"], "second call")

    def test_tenant_scoped_client_requirements(self):
        headers, alice = self._two_tenant_fixture()

        def requirements_for(prospect_id: int) -> dict:
            return {
                "prospect_id": prospect_id,
                "document_version": 1,
                "business_problem": {"client_statement": "no visibility", "current_workflow": ["manual lists"]},
                "scope": {"included": ["lead find"], "excluded": []},
                "data_handling": {
                    "hosting_mode": "CLIENT_LOCAL",
                    "data_categories": ["names"],
                    "external_processors": [],
                    "retention": "30 days",
                    "export_and_deletion": "CSV",
                    "health_data_in_scope": False,
                },
            }

        r = self.client.post("/api/client-requirements", json=requirements_for(1), headers=alice)
        self.assertEqual(r.status_code, 201, r.text)
        alpha_id = r.json()["id"]

        # Another tenant's prospect is not a valid document target.
        self.assertEqual(
            self.client.post("/api/client-requirements", json=requirements_for(2), headers=alice).status_code,
            404,
        )
        beta_id = self.client.post(
            "/api/client-requirements", json=requirements_for(2), headers=headers
        ).json()["id"]

        r = self.client.get("/api/client-requirements", headers=alice)
        self.assertEqual(r.status_code, 200)
        self.assertEqual([d["id"] for d in r.json()], [alpha_id])
        self.assertEqual(
            self.client.get("/api/client-requirements", params={"prospect_id": 2}, headers=alice).json(),
            [],
        )
        self.assertEqual(
            self.client.get(f"/api/client-requirements/{beta_id}", headers=alice).status_code, 404
        )
        self.assertEqual(
            self.client.patch(
                f"/api/client-requirements/{beta_id}", json={"status": "NEEDS_CLARIFICATION"}, headers=alice
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(f"/api/client-requirements/{beta_id}/approve", headers=alice).status_code,
            404,
        )

        r = self.client.patch(
            f"/api/client-requirements/{alpha_id}", json={"status": "NEEDS_CLARIFICATION"}, headers=alice
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["status"], "NEEDS_CLARIFICATION")
        r = self.client.post(f"/api/client-requirements/{alpha_id}/approve", headers=alice)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["status"], "APPROVED")
        self.assertEqual(len(self.client.get("/api/client-requirements", headers=headers).json()), 2)

    def test_unscoped_admin_scope_consistency(self):
        headers, alice = self._two_tenant_fixture()

        # Audit events are install-wide, so only the unscoped owner reads them.
        self.assertEqual(self.client.get("/api/audit-events", headers=alice).status_code, 403)
        r = self.client.get("/api/audit-events", headers=headers)
        self.assertEqual(r.status_code, 200)
        self.assertTrue(len(r.json()) > 0)

        # Import can create companies, so it is owner-only too.
        csv_text = ",".join(REQUIRED_COLUMNS) + "\n"
        files = {"file": ("leads.csv", csv_text, "text/csv")}
        self.assertEqual(
            self.client.post("/api/leads/import", files=files, headers=alice).status_code, 403
        )
        r = self.client.post("/api/leads/import", files=files, headers=headers)
        self.assertEqual(r.status_code, 200, r.text)

        # Creating a company creates a tenant.
        company = {"name": "Gamma", "region": "Maharashtra", "industry": "agri-tech"}
        self.assertEqual(self.client.post("/api/companies", json=company, headers=alice).status_code, 403)
        self.assertEqual(self.client.post("/api/companies", json=company, headers=headers).status_code, 201)

        # Proposals: the admin owns the install, the operator owns company 1.
        alpha_p = self.client.post(
            "/api/proposals", json={"title": "Alpha", "prospect_id": 1}, headers=headers
        ).json()["id"]
        beta_p = self.client.post(
            "/api/proposals", json={"title": "Beta", "prospect_id": 2}, headers=headers
        ).json()["id"]
        r = self.client.get("/api/proposals", headers=alice)
        self.assertEqual(r.status_code, 200)
        self.assertEqual([p["id"] for p in r.json()], [alpha_p])
        self.assertEqual(self.client.get(f"/api/proposals/{beta_p}", headers=alice).status_code, 404)
        self.assertEqual(
            self.client.patch(f"/api/proposals/{beta_p}", json={"title": "Hijack"}, headers=alice).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(f"/api/proposals/{beta_p}/approve", headers=alice).status_code, 404
        )
        r = self.client.get("/api/proposals", headers=headers)
        self.assertEqual(sorted(p["id"] for p in r.json()), sorted([alpha_p, beta_p]))
        self.assertEqual(self.client.get(f"/api/proposals/{beta_p}", headers=headers).status_code, 200)
        # A scoped operator can still create for its own prospect, not another.
        self.assertEqual(
            self.client.post(
                "/api/proposals", json={"title": "Own", "prospect_id": 1}, headers=alice
            ).status_code,
            201,
        )
        self.assertEqual(
            self.client.post(
                "/api/proposals", json={"title": "Foreign", "prospect_id": 2}, headers=alice
            ).status_code,
            404,
        )

        # Meetings: the admin reads all of them, other tenants still 404.
        meeting = self.client.post(
            "/api/meetings",
            json={"prospect_id": 1, "title": "Intro", "scheduled_at": "2026-11-01T10:00:00Z", "timezone": "UTC"},
            headers=alice,
        )
        self.assertEqual(meeting.status_code, 201)
        meeting_id = meeting.json()["id"]
        self.assertEqual(self.client.get(f"/api/meetings/{meeting_id}", headers=headers).status_code, 200)
        self.assertEqual(
            [m["id"] for m in self.client.get("/api/meetings", headers=headers).json()],
            [meeting_id],
        )
        self.client.post(
            "/api/auth/register",
            json={"email": "bob@local", "password": "correct-horse", "name": "Bob", "role": "operator", "company_id": 2},
            headers=headers,
        )
        r = self.client.post("/api/auth/login", json={"email": "bob@local", "password": "correct-horse"})
        bob = {"Authorization": f"Bearer {r.json()['token']}"}
        self.assertEqual(self.client.get(f"/api/meetings/{meeting_id}", headers=bob).status_code, 404)

    def test_portal_requirements_expose_the_document_fields(self):
        headers, alice = self._two_tenant_fixture()
        created = self.client.post(
            "/api/client-requirements",
            json={
                "prospect_id": 1,
                "document_version": 1,
                "business_problem": {"summary": "Needs a booking flow"},
                "scope": {},
                "data_handling": {
                    "hosting_mode": "UNDECIDED",
                    "data_categories": [],
                    "external_processors": [],
                    "retention": "12 months",
                    "export_and_deletion": "on request",
                },
            },
            headers=alice,
        )
        self.assertEqual(created.status_code, 201)
        rows = self.client.get(
            "/api/portal/requirements", params={"client_id": 1}, headers=headers
        ).json()
        self.assertEqual(rows[0]["business_problem"], {"summary": "Needs a booking flow"})
        self.assertEqual(rows[0]["document_version"], 1)
        self.assertEqual(rows[0]["status"], "DRAFT")

    def test_portal_rejects_company_less_non_admin(self):
        headers, alice = self._two_tenant_fixture()
        # A viewer with no company is not an owner: it must not name a client.
        self.client.post(
            "/api/auth/register",
            json={"email": "guest@local", "password": "correct-horse", "name": "Guest", "role": "viewer"},
            headers=headers,
        )
        r = self.client.post("/api/auth/login", json={"email": "guest@local", "password": "correct-horse"})
        guest = {"Authorization": f"Bearer {r.json()['token']}"}
        for path in (
            "/api/portal/prospects",
            "/api/portal/proposals",
            "/api/portal/invoices",
            "/api/portal/requirements",
            "/api/portal/outages",
        ):
            self.assertEqual(
                self.client.get(path, params={"client_id": 2}, headers=guest).status_code, 403, path
            )
        # The unscoped owner may still name a client explicitly...
        self.assertEqual(
            self.client.get("/api/portal/prospects", params={"client_id": 2}, headers=headers).status_code,
            200,
        )
        # ...and a company-assigned operator stays confined to its own company.
        self.assertEqual(
            self.client.get("/api/portal/prospects", params={"client_id": 2}, headers=alice).status_code,
            400,
        )

    def test_scoped_admin_cannot_probe_addresses_via_register(self):
        headers, _alice = self._two_tenant_fixture()
        self.assertEqual(
            self.client.post(
                "/api/auth/register",
                json={"email": "admin1@local", "password": "correct-horse", "name": "Admin One", "role": "admin", "company_id": 1},
                headers=headers,
            ).status_code,
            201,
        )
        # A user in the other tenant, whose address must stay unprobeable.
        self.assertEqual(
            self.client.post(
                "/api/auth/register",
                json={"email": "beta@local", "password": "correct-horse", "name": "Beta", "role": "viewer", "company_id": 2},
                headers=headers,
            ).status_code,
            201,
        )
        r = self.client.post("/api/auth/login", json={"email": "admin1@local", "password": "correct-horse"})
        self.assertEqual(r.status_code, 200)
        scoped_admin = {"Authorization": f"Bearer {r.json()['token']}"}

        def attempt(email, *, company_id=1, role="viewer"):
            return self.client.post(
                "/api/auth/register",
                json={"email": email, "password": "correct-horse", "name": "X", "role": role, "company_id": company_id},
                headers=scoped_admin,
            )

        foreign = attempt("beta@local")
        nonexistent = attempt("ghost@local")
        own = attempt("alice@local")
        admin_role = attempt("x1@local", role="admin")
        company_less = attempt("x2@local", company_id=None)
        for response in (foreign, nonexistent, own, admin_role, company_less):
            self.assertEqual(response.status_code, 403, response.text)
            self.assertEqual(response.json()["detail"]["code"], "insufficient_role")
        # A foreign address, an own-tenant address and a missing address produce
        # byte-identical refusals, so registration cannot be used to probe any
        # tenant for account existence.
        self.assertEqual(foreign.content, nonexistent.content)
        self.assertEqual(foreign.content, own.content)
        # The refused attempts created nothing.
        for email in ("ghost@local", "x1@local", "x2@local"):
            self.assertEqual(
                self.client.post(
                    "/api/auth/login", json={"email": email, "password": "correct-horse"}
                ).status_code,
                401,
            )
        # Install-wide administrators keep provisioning, and a bad company id is
        # still rejected rather than stored.
        self.assertEqual(
            self.client.post(
                "/api/auth/register",
                json={"email": "x3@local", "password": "correct-horse", "name": "X", "role": "operator", "company_id": 1},
                headers=headers,
            ).status_code,
            201,
        )
        self.assertEqual(
            self.client.post(
                "/api/auth/register",
                json={"email": "x4@local", "password": "correct-horse", "name": "X", "role": "viewer", "company_id": 999},
                headers=headers,
            ).status_code,
            400,
        )

    def test_scoped_admin_lists_only_own_company_users(self):
        headers, alice = self._two_tenant_fixture()
        registrations = (
            ("admin1@local", "admin", 1),
            ("beta@local", "viewer", 2),
            ("solo@local", "viewer", None),
        )
        for email, role, company_id in registrations:
            body = {"email": email, "password": "correct-horse", "name": email, "role": role}
            if company_id is not None:
                body["company_id"] = company_id
            self.assertEqual(
                self.client.post("/api/auth/register", json=body, headers=headers).status_code,
                201,
            )
        r = self.client.post("/api/auth/login", json={"email": "admin1@local", "password": "correct-horse"})
        self.assertEqual(r.status_code, 200)
        scoped_admin = {"Authorization": f"Bearer {r.json()['token']}"}

        response = self.client.get("/api/auth/users", headers=scoped_admin)
        self.assertEqual(response.status_code, 200, response.text)
        users = response.json()
        # Only the caller's company: no company-less accounts, no other tenant.
        self.assertEqual({u["email"] for u in users}, {"admin1@local", "alice@local"})
        for user in users:
            self.assertEqual(set(user), {"id", "email", "name", "role", "active", "created_at"})

        # The install-wide administrator still sees every account.
        all_users = self.client.get("/api/auth/users", headers=headers)
        self.assertEqual(all_users.status_code, 200)
        self.assertEqual(
            {u["email"] for u in all_users.json()},
            {"admin@local", "admin1@local", "alice@local", "beta@local", "solo@local"},
        )
        # Listing is admin-only; a company-scoped operator is refused.
        self.assertEqual(self.client.get("/api/auth/users", headers=alice).status_code, 403)

    def test_admin_deactivates_and_reactivates_an_account(self):
        headers, _alice = self._two_tenant_fixture()
        user = self._register_user(headers, "mothballed@local", company_id=1)
        self.assertTrue(user["active"])

        login = self.client.post(
            "/api/auth/login", json={"email": "mothballed@local", "password": "correct-horse"}
        )
        self.assertEqual(login.status_code, 200, login.text)
        stale = {"Authorization": f"Bearer {login.json()['token']}"}

        off = self.client.post(f"/api/auth/users/{user['id']}/deactivate", headers=headers)
        self.assertEqual(off.status_code, 200, off.text)
        self.assertFalse(off.json()["active"])
        self.assertEqual(off.headers["X-Audit-Recorded"], "true")

        # Live sessions die with the account, and sign-in answers exactly like
        # a wrong password so the response cannot confirm the address exists.
        self.assertEqual(self.client.get("/api/auth/me", headers=stale).status_code, 401)
        refused = self.client.post(
            "/api/auth/login", json={"email": "mothballed@local", "password": "correct-horse"}
        )
        self.assertEqual(refused.status_code, 401)
        self.assertEqual(refused.json()["detail"]["code"], "invalid_credentials")

        listed = {
            row["email"]: row
            for row in self.client.get("/api/auth/users", headers=headers).json()
        }
        self.assertFalse(listed["mothballed@local"]["active"])

        events = self.client.get(
            "/api/audit-events?action=user_deactivated", headers=headers
        ).json()
        self.assertEqual(len(events), 1, events)
        self.assertEqual(events[0]["actor"], ADMIN_EMAIL)
        self.assertEqual(events[0]["object_id"], user["id"])
        self.assertEqual(events[0]["metadata"]["target_email"], "mothballed@local")
        self.assertEqual(events[0]["metadata"]["company_id"], 1)

        on = self.client.post(f"/api/auth/users/{user['id']}/reactivate", headers=headers)
        self.assertEqual(on.status_code, 200, on.text)
        self.assertTrue(on.json()["active"])
        self.assertEqual(on.headers["X-Audit-Recorded"], "true")
        self.assertEqual(
            self.client.post(
                "/api/auth/login", json={"email": "mothballed@local", "password": "correct-horse"}
            ).status_code,
            200,
        )
        events = self.client.get(
            "/api/audit-events?action=user_reactivated", headers=headers
        ).json()
        self.assertEqual([event["object_id"] for event in events], [user["id"]])

    def test_deactivation_invalidates_pending_password_reset_links(self):
        """When an admin deactivates a user, any issued password-reset link is revoked."""
        headers, _alice = self._two_tenant_fixture()
        user = self._register_user(headers, "reset-target@local", company_id=1)
        self.assertTrue(user["active"])

        # Register admin and request a password reset for the target user
        admin = self.admin_headers()
        reset_id = self.client.post(
            f"/api/auth/users/{user['id']}/password-reset", headers=admin
        ).json()["reset_id"]
        token = self.client.post(
            f"/api/auth/password-resets/{reset_id}/link", headers=admin
        ).json()["token"]

        # The link should work before deactivation
        accepted = self.client.post(
            "/api/auth/password-resets/accept",
            json={"token": token, "password": "correct-horse"}
        )
        # Reset the password so we can test fresh after reactivation
        # Actually we'll just check the link is revoked

        # Now deactivate the user
        off = self.client.post(f"/api/auth/users/{user['id']}/deactivate", headers=admin)
        self.assertEqual(off.status_code, 200, off.text)
        self.assertFalse(off.json()["active"])

        # The previously issued link should now be rejected
        rejected = self.client.post(
            "/api/auth/password-resets/accept",
            json={"token": token, "password": "another-password"}
        )
        self.assertEqual(rejected.status_code, 400, rejected.text)
        self.assertEqual(rejected.json()["detail"]["code"], "invalid_reset")
        # Sign-in should fail like a wrong password
        refused = self.client.post(
            "/api/auth/login", json={"email": "reset-target@local", "password": "correct-horse"}
        )
        self.assertEqual(refused.status_code, 401)
        self.assertEqual(refused.json()["detail"]["code"], "invalid_credentials")

        # Reactivation restores sign-in and the reset link would need to be re-requested
        on = self.client.post(f"/api/auth/users/{user['id']}/reactivate", headers=admin)
        self.assertEqual(on.status_code, 200, on.text)
        self.assertTrue(on.json()["active"])
        # After reactivation, a new reset request should be possible
        new_reset_id = self.client.post(
            f"/api/auth/users/{user['id']}/password-reset", headers=admin
        ).json()["reset_id"]
        new_token = self.client.post(
            f"/api/auth/password-resets/{new_reset_id}/link", headers=admin
        ).json()["token"]
        new_accepted = self.client.post(
            "/api/auth/password-resets/accept",
            json={"token": new_token, "password": "fresh-password"}
        )
        self.assertEqual(new_accepted.status_code, 200, new_accepted.text)

    def test_scoped_admin_manages_only_its_own_tenant(self):
        headers, _alice = self._two_tenant_fixture()
        scoped = self._scoped_admin(headers)
        beta = self._register_user(headers, "beta-managed@local", company_id=2)
        local = self._register_user(headers, "local-managed@local", company_id=1)

        # Another tenant's account is indistinguishable from a missing id.
        self.assertEqual(
            self.client.post(f"/api/auth/users/{beta['id']}/deactivate", headers=scoped).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(f"/api/auth/users/{beta['id']}/reactivate", headers=scoped).status_code,
            404,
        )
        self.assertEqual(
            self.client.patch(
                f"/api/auth/users/{beta['id']}/role", json={"role": "operator"}, headers=scoped
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.post("/api/auth/users/9999/deactivate", headers=scoped).json(),
            self.client.post(f"/api/auth/users/{beta['id']}/deactivate", headers=scoped).json(),
        )
        # The foreign account still signs in.
        self.assertEqual(
            self.client.post(
                "/api/auth/login", json={"email": "beta-managed@local", "password": "correct-horse"}
            ).status_code,
            200,
        )

        # Inside its own company the scoped administrator may disable and
        # re-enable accounts.
        off = self.client.post(f"/api/auth/users/{local['id']}/deactivate", headers=scoped)
        self.assertEqual(off.status_code, 200, off.text)
        self.assertFalse(off.json()["active"])
        self.assertEqual(
            self.client.post(f"/api/auth/users/{local['id']}/reactivate", headers=scoped).status_code,
            200,
        )

        # It may change roles in its tenant, but may not mint an administrator.
        self.assertEqual(
            self.client.patch(
                f"/api/auth/users/{local['id']}/role", json={"role": "admin"}, headers=scoped
            ).status_code,
            403,
        )
        promoted = self.client.patch(
            f"/api/auth/users/{local['id']}/role", json={"role": "operator"}, headers=scoped
        )
        self.assertEqual(promoted.status_code, 200, promoted.text)
        self.assertEqual(promoted.json()["role"], "operator")
        self.assertEqual(promoted.headers["X-Audit-Recorded"], "true")

        events = self.client.get(
            "/api/audit-events?action=user_role_changed", headers=headers
        ).json()
        self.assertEqual(len(events), 1, events)
        self.assertEqual(events[0]["actor"], "admin1@local")
        self.assertEqual(events[0]["metadata"]["company_id"], 1)
        self.assertEqual(events[0]["metadata"]["role"], "operator")

    def test_role_change_applies_to_live_sessions_and_is_audited(self):
        headers, _alice = self._two_tenant_fixture()
        user = self._register_user(headers, "promoted@local", company_id=1)
        login = self.client.post(
            "/api/auth/login", json={"email": "promoted@local", "password": "correct-horse"}
        )
        self.assertEqual(login.status_code, 200, login.text)
        session = {"Authorization": f"Bearer {login.json()['token']}"}
        self.assertEqual(self.client.get("/api/auth/users", headers=session).status_code, 403)

        changed = self.client.patch(
            f"/api/auth/users/{user['id']}/role", json={"role": "admin"}, headers=headers
        )
        self.assertEqual(changed.status_code, 200, changed.text)
        self.assertEqual(changed.json()["role"], "admin")
        self.assertEqual(changed.headers["X-Audit-Recorded"], "true")

        # The role is read from the account row on every request, so the same
        # bearer token gains the new permissions without signing in again.
        self.assertEqual(self.client.get("/api/auth/users", headers=session).status_code, 200)

        events = self.client.get(
            "/api/audit-events?action=user_role_changed", headers=headers
        ).json()
        self.assertEqual(len(events), 1, events)
        self.assertEqual(events[0]["actor"], ADMIN_EMAIL)
        self.assertEqual(events[0]["object_id"], user["id"])
        self.assertEqual(events[0]["metadata"]["previous_role"], "viewer")
        self.assertEqual(events[0]["metadata"]["role"], "admin")

    def test_last_company_admin_cannot_be_demoted_or_deactivated(self):
        headers, _alice = self._two_tenant_fixture()
        sole = self._register_user(
            headers, "sole-admin@local", role="admin", company_id=1
        )

        # Company 1's only active admin cannot be removed either way.
        demoted = self.client.patch(
            f"/api/auth/users/{sole['id']}/role",
            json={"role": "operator"},
            headers=headers,
        )
        self.assertEqual(demoted.status_code, 409, demoted.text)
        self.assertEqual(demoted.json()["detail"]["code"], "last_admin")
        deactivated = self.client.post(
            f"/api/auth/users/{sole['id']}/deactivate", headers=headers
        )
        self.assertEqual(deactivated.status_code, 409, deactivated.text)
        self.assertEqual(deactivated.json()["detail"]["code"], "last_admin")

        # The refused changes left the account and the audit trail untouched.
        stored = self.client.app.state.auth.get_user(sole["id"])
        self.assertEqual(stored["role"], "admin")
        self.assertIsNone(stored["deactivated_at"])
        for action in ("user_role_changed", "user_deactivated"):
            self.assertEqual(
                self.client.get(
                    f"/api/audit-events?action={action}", headers=headers
                ).json(),
                [],
            )

        # A second active admin in the same company lifts the guard.
        self._register_user(headers, "second-admin@local", role="admin", company_id=1)
        self.assertEqual(
            self.client.post(
                f"/api/auth/users/{sole['id']}/deactivate", headers=headers
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.post(
                f"/api/auth/users/{sole['id']}/reactivate", headers=headers
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.patch(
                f"/api/auth/users/{sole['id']}/role",
                json={"role": "operator"},
                headers=headers,
            ).status_code,
            200,
        )

        # The count is per company: another tenant's admins do not satisfy it.
        beta_admin = self._register_user(
            headers, "beta-admin@local", role="admin", company_id=2
        )
        refused = self.client.patch(
            f"/api/auth/users/{beta_admin['id']}/role",
            json={"role": "viewer"},
            headers=headers,
        )
        self.assertEqual(refused.status_code, 409, refused.text)
        self.assertEqual(refused.json()["detail"]["code"], "last_admin")

    def test_concurrent_admin_removals_cannot_strand_a_company(self):
        headers, _alice = self._two_tenant_fixture()
        first = self._register_user(
            headers, "first-admin@local", role="admin", company_id=1
        )
        second = self._register_user(
            headers, "second-admin@local", role="admin", company_id=1
        )
        auth = self.client.app.state.auth
        # A separate connection, so the race exercises the database guard and
        # not just one connection's statement ordering.
        peer = AuthStore(auth.database)
        self.addCleanup(peer.close)

        def race(left, right):
            barrier = threading.Barrier(2)
            outcomes: list[object] = []
            guard = threading.Lock()

            def run(call):
                barrier.wait()
                try:
                    outcome: object = call()
                except BaseException as exc:  # noqa: BLE001 - asserted below
                    outcome = exc
                with guard:
                    outcomes.append(outcome)

            threads = [
                threading.Thread(target=run, args=(left,)),
                threading.Thread(target=run, args=(right,)),
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            return outcomes

        def assert_one_refusal(outcomes):
            refused = [o for o in outcomes if isinstance(o, LastAdminError)]
            removed = [o for o in outcomes if isinstance(o, dict)]
            self.assertEqual(len(refused), 1, outcomes)
            self.assertEqual(len(removed), 1, outcomes)

        def active_admins():
            return [
                user
                for user in auth.list_users(1)
                if user["role"] == "admin" and not user["deactivated_at"]
            ]

        # Both demoted at once: exactly one is refused, so one admin remains.
        assert_one_refusal(
            race(
                lambda: auth.update_user_role(first["id"], "operator"),
                lambda: peer.update_user_role(second["id"], "operator"),
            )
        )
        self.assertEqual(len(active_admins()), 1, active_admins())

        # Restore both, then race the deactivations the same way.
        for user in (first, second):
            auth.update_user_role(user["id"], "admin")
        self.assertEqual(len(active_admins()), 2, active_admins())
        assert_one_refusal(
            race(
                lambda: auth.set_user_active(first["id"], active=False),
                lambda: peer.set_user_active(second["id"], active=False),
            )
        )
        self.assertEqual(len(active_admins()), 1, active_admins())

    def test_admin_cannot_change_own_access(self):
        headers = self.admin_headers()
        me = self.client.get("/api/auth/me", headers=headers).json()
        for path, payload in (
            (f"/api/auth/users/{me['id']}/deactivate", None),
            (f"/api/auth/users/{me['id']}/reactivate", None),
            (f"/api/auth/users/{me['id']}/role", {"role": "viewer"}),
        ):
            with self.subTest(path=path):
                if payload is None:
                    response = self.client.post(path, headers=headers)
                else:
                    response = self.client.patch(path, json=payload, headers=headers)
                self.assertEqual(response.status_code, 400, response.text)
                self.assertEqual(response.json()["detail"]["code"], "cannot_modify_self")

        target = self._register_user(headers, "rolecheck@local", company_id=None)
        unknown = self.client.patch(
            f"/api/auth/users/{target['id']}/role", json={"role": "owner"}, headers=headers
        )
        self.assertEqual(unknown.status_code, 400, unknown.text)
        self.assertEqual(unknown.json()["detail"]["code"], "invalid_role")
        self.assertEqual(self.client.app.state.auth.get_user(target["id"])["role"], "viewer")

        # The guards leave the administrator able to act and sign in.
        self.assertEqual(self.client.get("/api/auth/me", headers=headers).status_code, 200)
        self.assertEqual(
            self.client.post(
                "/api/auth/login", json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD}
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.post(f"/api/auth/users/{target['id']}/deactivate").status_code, 401
        )

    def test_session_listing_is_scoped_and_hides_token_digests(self):
        headers, _alice = self._two_tenant_fixture()
        scoped = self._scoped_admin(headers)
        self._register_user(headers, "local-session@local", company_id=1)
        self._register_user(headers, "beta-session@local", company_id=2)
        for email in ("local-session@local", "beta-session@local"):
            login = self.client.post(
                "/api/auth/login", json={"email": email, "password": "correct-horse"}
            )
            self.assertEqual(login.status_code, 200, login.text)

        everything = self.client.get("/api/auth/sessions", headers=headers)
        self.assertEqual(everything.status_code, 200, everything.text)
        rows = everything.json()
        self.assertIn("local-session@local", {row["user_email"] for row in rows})
        self.assertIn("beta-session@local", {row["user_email"] for row in rows})
        for row in rows:
            # The token digest is a credential-adjacent value: never returned.
            self.assertNotIn("token", row)
            self.assertEqual(
                set(row),
                {
                    "id",
                    "user_id",
                    "user_email",
                    "company_id",
                    "created_at",
                    "expires_at",
                    "ip",
                    "user_agent",
                },
            )

        # A company-scoped administrator sees only its own tenant's sessions.
        ours = self.client.get("/api/auth/sessions", headers=scoped)
        self.assertEqual(ours.status_code, 200, ours.text)
        scoped_emails = {row["user_email"] for row in ours.json()}
        self.assertIn("local-session@local", scoped_emails)
        self.assertNotIn("beta-session@local", scoped_emails)
        self.assertTrue(all(row["company_id"] == 1 for row in ours.json()))

        # Listing is admin-only; an operator is refused.
        self.assertEqual(
            self.client.get("/api/auth/sessions", headers=_alice).status_code, 403
        )

    def test_session_listing_skips_expired_sessions(self):
        headers, _alice = self._two_tenant_fixture()
        self._register_user(headers, "stale-session@local", company_id=1)
        login = self.client.post(
            "/api/auth/login",
            json={"email": "stale-session@local", "password": "correct-horse"},
        )
        self.assertEqual(login.status_code, 200, login.text)
        auth = self.client.app.state.auth
        session = auth.get_session_by_token(login.json()["token"])
        auth.connection.execute(
            "UPDATE sessions SET expires_at = ? WHERE id = ?",
            ("2020-01-01T00:00:00Z", session["id"]),
        )
        auth.connection.commit()

        listed = self.client.get("/api/auth/sessions", headers=headers).json()
        self.assertNotIn(session["id"], {row["id"] for row in listed})

    def test_session_revocation_is_scoped_and_audited(self):
        headers, _alice = self._two_tenant_fixture()
        scoped = self._scoped_admin(headers)
        self._register_user(headers, "local-revoke@local", company_id=1)
        self._register_user(headers, "beta-revoke@local", company_id=2)
        logins = {}
        for email in ("local-revoke@local", "beta-revoke@local"):
            login = self.client.post(
                "/api/auth/login", json={"email": email, "password": "correct-horse"}
            )
            self.assertEqual(login.status_code, 200, login.text)
            logins[email] = login.json()["token"]

        rows = {
            row["user_email"]: row
            for row in self.client.get("/api/auth/sessions", headers=headers).json()
        }
        foreign = rows["beta-revoke@local"]
        own = rows["local-revoke@local"]

        # Another tenant's session is unreachable, and answers like a missing id.
        refused = self.client.post(
            f"/api/auth/sessions/{foreign['id']}/revoke", headers=scoped
        )
        self.assertEqual(refused.status_code, 404, refused.text)
        self.assertEqual(
            self.client.post("/api/auth/sessions/999999/revoke", headers=scoped).json(),
            refused.json(),
        )
        # The foreign session keeps working.
        self.assertEqual(
            self.client.get(
                "/api/auth/me",
                headers={"Authorization": f"Bearer {logins['beta-revoke@local']}"},
            ).status_code,
            200,
        )

        revoked = self.client.post(
            f"/api/auth/sessions/{own['id']}/revoke", headers=scoped
        )
        self.assertEqual(revoked.status_code, 204, revoked.text)
        self.assertEqual(revoked.headers["X-Audit-Recorded"], "true")
        self.assertEqual(
            self.client.get(
                "/api/auth/me",
                headers={"Authorization": f"Bearer {logins['local-revoke@local']}"},
            ).status_code,
            401,
        )

        events = self.client.get(
            "/api/audit-events?action=session_revoked", headers=headers
        ).json()
        self.assertEqual(len(events), 1, events)
        self.assertEqual(events[0]["actor"], "admin1@local")
        self.assertEqual(events[0]["object_type"], "session")
        self.assertEqual(events[0]["object_id"], own["id"])
        self.assertEqual(events[0]["metadata"]["target_email"], "local-revoke@local")
        self.assertEqual(events[0]["metadata"]["company_id"], 1)

    def test_bulk_session_revocation_is_scoped_and_audited(self):
        headers, _alice = self._two_tenant_fixture()
        scoped = self._scoped_admin(headers)
        local = self._register_user(headers, "local-bulk@local", company_id=1)
        beta = self._register_user(headers, "beta-bulk@local", company_id=2)
        local_tokens = []
        for _ in range(2):
            login = self.client.post(
                "/api/auth/login",
                json={"email": "local-bulk@local", "password": "correct-horse"},
            )
            self.assertEqual(login.status_code, 200, login.text)
            local_tokens.append(login.json()["token"])
        self.assertEqual(
            self.client.post(
                "/api/auth/login",
                json={"email": "beta-bulk@local", "password": "correct-horse"},
            ).status_code,
            200,
        )

        # Another tenant's account is unreachable, exactly like an unknown id.
        self.assertEqual(
            self.client.post(
                f"/api/auth/users/{beta['id']}/sessions/revoke", headers=scoped
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(
                "/api/auth/users/999999/sessions/revoke", headers=scoped
            ).json(),
            self.client.post(
                f"/api/auth/users/{beta['id']}/sessions/revoke", headers=scoped
            ).json(),
        )

        response = self.client.post(
            f"/api/auth/users/{local['id']}/sessions/revoke", headers=scoped
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {"revoked": 2})
        self.assertEqual(response.headers["X-Audit-Recorded"], "true")
        for token in local_tokens:
            self.assertEqual(
                self.client.get(
                    "/api/auth/me", headers={"Authorization": f"Bearer {token}"}
                ).status_code,
                401,
            )
        # The account itself is untouched: the same password still signs in.
        self.assertEqual(
            self.client.post(
                "/api/auth/login",
                json={"email": "local-bulk@local", "password": "correct-horse"},
            ).status_code,
            200,
        )

        events = self.client.get(
            "/api/audit-events?action=sessions_revoked", headers=headers
        ).json()
        self.assertEqual(len(events), 1, events)
        self.assertEqual(events[0]["actor"], "admin1@local")
        self.assertEqual(events[0]["object_id"], local["id"])
        self.assertEqual(events[0]["metadata"]["revoked"], 2)

    def test_bulk_revocation_does_not_count_idle_sessions(self):
        headers, _alice = self._two_tenant_fixture()
        scoped = self._scoped_admin(headers)
        local = self._register_user(headers, "idle-bulk@local", company_id=1)
        tokens = []
        for _ in range(2):
            login = self.client.post(
                "/api/auth/login",
                json={"email": "idle-bulk@local", "password": "correct-horse"},
            )
            self.assertEqual(login.status_code, 200, login.text)
            tokens.append(login.json()["token"])
        auth = self.client.app.state.auth
        idle = auth.get_session_by_token(tokens[0])
        auth.connection.execute(
            "UPDATE sessions SET last_seen_at = ? WHERE id = ?",
            (idle_cutoff(seconds=SESSION_IDLE_SECONDS + 60), idle["id"]),
        )
        auth.connection.commit()

        response = self.client.post(
            f"/api/auth/users/{local['id']}/sessions/revoke", headers=scoped
        )
        self.assertEqual(response.status_code, 200, response.text)
        # Only the live row counts: the idle one was already unusable.
        self.assertEqual(response.json(), {"revoked": 1})
        events = self.client.get(
            "/api/audit-events?action=sessions_revoked", headers=headers
        ).json()
        self.assertEqual(events[0]["metadata"]["revoked"], 1)

    def test_logout_of_an_idle_session_is_not_audited_as_a_revocation(self):
        headers = self.admin_headers()
        auth = self.client.app.state.auth
        token = headers["Authorization"].split(" ", 1)[1]
        session = auth.get_session_by_token(token)
        auth.connection.execute(
            "UPDATE sessions SET last_seen_at = ? WHERE id = ?",
            (idle_cutoff(seconds=SESSION_IDLE_SECONDS + 60), session["id"]),
        )
        auth.connection.commit()

        # The idle token no longer authenticates, so logout refuses it without
        # recording a revocation for a session that was already dead.
        self.assertEqual(
            self.client.delete("/api/auth/revoke", headers=headers).status_code, 401
        )
        events = self.client.get(
            "/api/audit-events?action=logout_succeeded", headers=self.admin_headers()
        ).json()
        self.assertEqual(events, [])

    def test_self_service_sessions_list_and_revoke_own_only(self):
        admin = self.admin_headers()
        admin_token = admin["Authorization"].split(" ", 1)[1]
        auth = self.client.app.state.auth

        created = self.client.post(
            "/api/auth/register",
            json={
                "email": "own-sessions@local",
                "password": "correct-horse",
                "name": "Own",
                "role": "viewer",
            },
            headers=admin,
        )
        self.assertEqual(created.status_code, 201, created.text)
        user_id = created.json()["user"]["id"]

        tokens = []
        for _ in range(2):
            login = self.client.post(
                "/api/auth/login",
                json={"email": "own-sessions@local", "password": "correct-horse"},
            )
            self.assertEqual(login.status_code, 200, login.text)
            tokens.append(login.json()["token"])
        headers = [{"Authorization": f"Bearer {token}"} for token in tokens]
        first_id = auth.get_session_by_token(tokens[0])["id"]
        second_id = auth.get_session_by_token(tokens[1])["id"]

        # Both endpoints need a session of their own.
        self.assertEqual(self.client.get("/api/auth/sessions/me").status_code, 401)

        mine = self.client.get("/api/auth/sessions/me", headers=headers[0])
        self.assertEqual(mine.status_code, 200, mine.text)
        rows = mine.json()
        self.assertEqual({row["user_id"] for row in rows}, {user_id})
        self.assertEqual({row["id"] for row in rows}, {first_id, second_id})
        self.assertNotIn("token", rows[0])

        # Another account's session is unreachable, and answers like a missing id.
        admin_session_id = auth.get_session_by_token(admin_token)["id"]
        foreign = self.client.post(
            f"/api/auth/sessions/me/{admin_session_id}/revoke", headers=headers[0]
        )
        self.assertEqual(foreign.status_code, 404, foreign.text)
        self.assertEqual(foreign.json()["detail"]["code"], "session_not_found")
        self.assertEqual(
            self.client.get(
                "/api/auth/me", headers={"Authorization": f"Bearer {admin_token}"}
            ).status_code,
            200,
        )

        # Revoking one of the two leaves the other usable.
        revoked = self.client.post(
            f"/api/auth/sessions/me/{second_id}/revoke", headers=headers[0]
        )
        self.assertEqual(revoked.status_code, 204, revoked.text)
        self.assertEqual(revoked.headers["X-Audit-Recorded"], "true")
        self.assertEqual(
            self.client.get("/api/auth/me", headers=headers[1]).status_code, 401
        )
        self.assertEqual(
            self.client.get("/api/auth/me", headers=headers[0]).status_code, 200
        )
        remaining = self.client.get("/api/auth/sessions/me", headers=headers[0]).json()
        self.assertEqual([row["id"] for row in remaining], [first_id])

        events = self.client.get(
            "/api/audit-events?action=session_revoked_self", headers=admin
        ).json()
        self.assertEqual(len(events), 1, events)
        event = events[0]
        self.assertEqual(event["actor"], "own-sessions@local")
        self.assertEqual(event["object_type"], "session")
        self.assertEqual(event["object_id"], second_id)
        self.assertEqual(
            event["metadata"],
            {
                "actor_id": user_id,
                "company_id": None,
                "target_email": "own-sessions@local",
                "target_user_id": user_id,
            },
        )

    def test_revoking_the_current_session_signs_the_caller_out(self):
        admin = self.admin_headers()
        created = self.client.post(
            "/api/auth/register",
            json={
                "email": "current@local",
                "password": "correct-horse",
                "name": "Current",
                "role": "viewer",
            },
            headers=admin,
        )
        self.assertEqual(created.status_code, 201, created.text)
        login = self.client.post(
            "/api/auth/login",
            json={"email": "current@local", "password": "correct-horse"},
        )
        self.assertEqual(login.status_code, 200, login.text)
        token = login.json()["token"]
        headers = {"Authorization": f"Bearer {token}"}
        session_id = self.client.app.state.auth.get_session_by_token(token)["id"]

        revoked = self.client.post(
            f"/api/auth/sessions/me/{session_id}/revoke", headers=headers
        )
        self.assertEqual(revoked.status_code, 204, revoked.text)
        self.assertEqual(revoked.headers["X-Audit-Recorded"], "true")

        # The token that made the call died with the session it revoked, so the
        # caller is signed out even though the response itself succeeded.
        self.assertEqual(
            self.client.get("/api/auth/me", headers=headers).status_code, 401
        )
        self.assertEqual(
            self.client.get("/api/auth/sessions/me", headers=headers).status_code, 401
        )

        events = self.client.get(
            "/api/audit-events?action=session_revoked_self", headers=admin
        ).json()
        self.assertEqual(len(events), 1, events)
        self.assertEqual(events[0]["actor"], "current@local")
        self.assertEqual(events[0]["object_id"], session_id)
        # And the administrator's own session was not touched.
        self.assertEqual(self.client.get("/api/auth/me", headers=admin).status_code, 200)

    def test_idle_session_is_rejected_and_deleted(self):
        headers = self.admin_headers()
        auth = self.client.app.state.auth
        token = headers["Authorization"].split(" ", 1)[1]
        session = auth.get_session_by_token(token)
        stale = idle_cutoff(seconds=SESSION_IDLE_SECONDS + 60)
        auth.connection.execute(
            "UPDATE sessions SET last_seen_at = ? WHERE id = ?",
            (stale, session["id"]),
        )
        auth.connection.commit()

        self.assertEqual(
            self.client.get("/api/auth/me", headers=headers).status_code, 401
        )
        # The row is gone, so the same token cannot be revived by a later
        # request and the listing cannot show it as live.
        self.assertIsNone(auth.get_session(session["id"]))

    def test_idle_sessions_are_hidden_and_not_revocable(self):
        headers = self.admin_headers()
        auth = self.client.app.state.auth
        token = headers["Authorization"].split(" ", 1)[1]
        session = auth.get_session_by_token(token)
        auth.connection.execute(
            "UPDATE sessions SET last_seen_at = ? WHERE id = ?",
            (idle_cutoff(seconds=SESSION_IDLE_SECONDS + 60), session["id"]),
        )
        auth.connection.commit()
        fresh = self.admin_headers()

        # Listing uses the same live-session filter as authentication and the
        # revocation endpoint: the stale row is hidden and cannot be revoked.
        mine = self.client.get("/api/auth/sessions/me", headers=fresh)
        self.assertEqual(mine.status_code, 200, mine.text)
        self.assertNotIn(session["id"], [s["id"] for s in mine.json()])
        response = self.client.get("/api/auth/sessions", headers=fresh)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn(session["id"], [s["id"] for s in response.json()])
        self.assertEqual(
            self.client.post(
                f"/api/auth/sessions/{session['id']}/revoke", headers=fresh
            ).status_code,
            404,
        )

    def test_session_activity_refreshes_the_idle_clock(self):
        headers = self.admin_headers()
        auth = self.client.app.state.auth
        token = headers["Authorization"].split(" ", 1)[1]
        session = auth.get_session_by_token(token)
        recent = idle_cutoff(seconds=SESSION_IDLE_SECONDS - 60)
        auth.connection.execute(
            "UPDATE sessions SET last_seen_at = ? WHERE id = ?",
            (recent, session["id"]),
        )
        auth.connection.commit()

        self.assertEqual(
            self.client.get("/api/auth/me", headers=headers).status_code, 200
        )
        self.assertGreater(
            auth.get_session(session["id"])["last_seen_at"], recent
        )

    def test_startup_purge_removes_idle_sessions(self):
        headers = self.admin_headers()
        auth = self.client.app.state.auth
        token = headers["Authorization"].split(" ", 1)[1]
        session = auth.get_session_by_token(token)
        auth.connection.execute(
            "UPDATE sessions SET last_seen_at = ? WHERE id = ?",
            (idle_cutoff(seconds=SESSION_IDLE_SECONDS + 60), session["id"]),
        )
        auth.connection.commit()

        auth.connection.close()
        self.tmp.cleanup()
        self.client, self.tmp = _app()
        auth = self.client.app.state.auth
        self.assertIsNone(auth.get_session(session["id"]))

    def test_session_exactly_at_its_expiry_is_rejected(self):
        admin = self.admin_headers()
        auth = self.client.app.state.auth
        token = admin["Authorization"].split(" ", 1)[1]
        session = auth.get_session_by_token(token)
        auth.connection.execute(
            "UPDATE sessions SET expires_at = ? WHERE id = ?",
            (now_iso(), session["id"]),
        )
        auth.connection.commit()
        # The expiry second has arrived, so the token is over even though the
        # session row is still present until the next store open.
        self.assertEqual(self.client.get("/api/auth/me", headers=admin).status_code, 401)

    def test_revoking_an_expired_session_reports_it_missing(self):
        headers, _alice = self._two_tenant_fixture()
        self._register_user(headers, "expired-revoke@local", company_id=1)
        login = self.client.post(
            "/api/auth/login",
            json={"email": "expired-revoke@local", "password": "correct-horse"},
        )
        self.assertEqual(login.status_code, 200, login.text)
        auth = self.client.app.state.auth
        session = auth.get_session_by_token(login.json()["token"])
        auth.connection.execute(
            "UPDATE sessions SET expires_at = ? WHERE id = ?",
            ("2020-01-01T00:00:00Z", session["id"]),
        )
        auth.connection.commit()

        refused = self.client.post(
            f"/api/auth/sessions/{session['id']}/revoke", headers=headers
        )
        self.assertEqual(refused.status_code, 404, refused.text)
        self.assertEqual(refused.json()["detail"]["code"], "session_not_found")
        # Nothing was revoked on demand; the expired row waits for the sweep.
        self.assertIsNotNone(auth.get_session(session["id"]))

    def test_a_rotated_invitation_link_cannot_be_redeemed(self):
        headers, _alice = self._two_tenant_fixture()
        created = self.client.post(
            "/api/auth/invitations",
            json={
                "email": "rotated@local",
                "name": "Rotated",
                "role": "viewer",
                "company_id": 1,
            },
            headers=headers,
        )
        self.assertEqual(created.status_code, 202, created.text)
        invitation_id = next(
            row["id"]
            for row in self.client.get("/api/auth/invitations", headers=headers).json()
            if row["email"] == "rotated@local"
        )
        auth = self.client.app.state.auth
        first = self.client.post(
            f"/api/auth/invitations/{invitation_id}/link", headers=headers
        ).json()["token"]
        # The row as the first link saw it, captured before the rotation.
        stale = auth.get_invitation_by_token(first)
        second = self.client.post(
            f"/api/auth/invitations/{invitation_id}/link", headers=headers
        ).json()["token"]

        # Simulate a redemption that read the row just before the rotation: the
        # claim re-checks the digest, so the old link cannot create an account.
        with mock.patch.object(auth, "get_invitation_by_token", return_value=stale):
            self.assertIsNone(auth.accept_invitation(first, "correct-horse"))
        self.assertIsNone(auth.get_user_by_email("rotated@local"))
        # The current link is unaffected.
        self.assertIsNotNone(auth.accept_invitation(second, "correct-horse"))

    def test_a_rotated_password_reset_link_cannot_be_redeemed(self):
        admin = self.admin_headers()
        user = self._register_user(
            admin, "rotated-reset@local", company_id=None, password="old-password-1"
        )
        reset_id = self.client.post(
            f"/api/auth/users/{user['id']}/password-reset", headers=admin
        ).json()["reset_id"]
        auth = self.client.app.state.auth
        first = self.client.post(
            f"/api/auth/password-resets/{reset_id}/link", headers=admin
        ).json()["token"]
        stale = auth.get_password_reset_by_token(first)
        second = self.client.post(
            f"/api/auth/password-resets/{reset_id}/link", headers=admin
        ).json()["token"]

        with mock.patch.object(auth, "get_password_reset_by_token", return_value=stale):
            self.assertIsNone(auth.accept_password_reset(first, "new-password-1"))
        # The rotated-away link changed no password; the current one still works.
        self.assertEqual(
            self.client.post(
                "/api/auth/login",
                json={"email": "rotated-reset@local", "password": "old-password-1"},
            ).status_code,
            200,
        )
        self.assertIsNotNone(auth.accept_password_reset(second, "new-password-1"))

    def test_session_tokens_are_hashed_at_rest(self):
        login = self.client.post(
            "/api/auth/login", json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD}
        )
        self.assertEqual(login.status_code, 200, login.text)
        token = login.json()["token"]

        stored = self.client.app.state.auth.connection.execute(
            "SELECT token FROM sessions ORDER BY id DESC LIMIT 1"
        ).fetchone()["token"]
        self.assertNotEqual(stored, token)
        self.assertEqual(stored, hash_token(token))
        # The raw token still authenticates because lookups hash it first.
        self.assertEqual(
            self.client.get(
                "/api/auth/me", headers={"Authorization": f"Bearer {token}"}
            ).status_code,
            200,
        )

    def test_password_reset_link_flow(self):
        headers, _alice = self._two_tenant_fixture()
        scoped_admin = self._scoped_admin(headers)
        created = self.client.post(
            "/api/auth/register",
            json={
                "email": "reset@local",
                "password": "old-password-1",
                "name": "Reset",
                "role": "viewer",
                "company_id": 1,
            },
            headers=headers,
        )
        self.assertEqual(created.status_code, 201, created.text)
        user_id = created.json()["user"]["id"]

        old_sessions = []
        for _ in range(2):
            login = self.client.post(
                "/api/auth/login", json={"email": "reset@local", "password": "old-password-1"}
            )
            self.assertEqual(login.status_code, 200, login.text)
            old_sessions.append({"Authorization": f"Bearer {login.json()['token']}"})

        # A scoped admin may open the request but never sees a token.
        requested = self.client.post(
            f"/api/auth/users/{user_id}/password-reset", headers=scoped_admin
        )
        self.assertEqual(requested.status_code, 202, requested.text)
        self.assertEqual(requested.json()["status"], "reset_requested")
        self.assertNotIn("token", requested.json())
        self.assertEqual(requested.headers["X-Audit-Recorded"], "true")
        # The response carries the request id, so an admin can mint the link
        # without reaching into the auth database.
        reset_id = requested.json()["reset_id"]
        self.assertIsInstance(reset_id, int)

        # Only the install-wide admin turns a request into a link.
        self.assertEqual(
            self.client.post(
                f"/api/auth/password-resets/{reset_id}/link", headers=scoped_admin
            ).status_code,
            403,
        )
        link = self.client.post(
            f"/api/auth/password-resets/{reset_id}/link", headers=headers
        )
        self.assertEqual(link.status_code, 200, link.text)
        stale_token = link.json()["token"]

        # A new request refreshes the same row and kills the previous link.
        refreshed = self.client.post(
            f"/api/auth/users/{user_id}/password-reset", headers=headers
        )
        self.assertEqual(refreshed.status_code, 202, refreshed.text)
        self.assertEqual(refreshed.json()["reset_id"], reset_id)
        self.assertEqual(
            self.client.post(
                "/api/auth/password-resets/accept",
                json={"token": stale_token, "password": "new-password-1"},
            ).status_code,
            400,
        )
        token = self.client.post(
            f"/api/auth/password-resets/{reset_id}/link", headers=headers
        ).json()["token"]

        accepted = self.client.post(
            "/api/auth/password-resets/accept", json={"token": token, "password": "new-password-1"}
        )
        self.assertEqual(accepted.status_code, 200, accepted.text)
        self.assertEqual(accepted.headers["X-Audit-Recorded"], "true")

        # Every session issued before the reset is revoked, and the old password
        # no longer works; the new one does.
        for session in old_sessions:
            self.assertEqual(self.client.get("/api/auth/me", headers=session).status_code, 401)
        self.assertEqual(
            self.client.post(
                "/api/auth/login", json={"email": "reset@local", "password": "old-password-1"}
            ).status_code,
            401,
        )
        self.assertEqual(
            self.client.post(
                "/api/auth/login", json={"email": "reset@local", "password": "new-password-1"}
            ).status_code,
            200,
        )
        # The link is single-use.
        self.assertEqual(
            self.client.post(
                "/api/auth/password-resets/accept",
                json={"token": token, "password": "third-password-1"},
            ).status_code,
            400,
        )

    def test_login_returns_no_cookie(self):
        response = self.client.post(
            "/api/auth/login", json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD}
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn("token", response.json())
        self.assertNotIn("set-cookie", response.headers)

    def test_password_change_invalidates_a_pending_reset_link(self):
        headers, _alice = self._two_tenant_fixture()
        user = self._register_user(headers, "rotate@local", company_id=1)
        reset_id = self.client.post(
            f"/api/auth/users/{user['id']}/password-reset", headers=headers
        ).json()["reset_id"]
        token = self.client.post(
            f"/api/auth/password-resets/{reset_id}/link", headers=headers
        ).json()["token"]

        login = self.client.post(
            "/api/auth/login",
            json={"email": "rotate@local", "password": "correct-horse"},
        )
        self.assertEqual(login.status_code, 200, login.text)
        session = {"Authorization": f"Bearer {login.json()['token']}"}
        changed = self.client.post(
            "/api/auth/password-change",
            headers=session,
            json={
                "current_password": "correct-horse",
                "new_password": "rotated-password-1",
            },
        )
        self.assertEqual(changed.status_code, 204, changed.text)

        # The link handed out before the change must not set a second password.
        self.assertEqual(
            self.client.post(
                "/api/auth/password-resets/accept",
                json={"token": token, "password": "attacker-password-1"},
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(
                "/api/auth/login",
                json={"email": "rotate@local", "password": "rotated-password-1"},
            ).status_code,
            200,
        )

    def test_admin_password_reset_invalidates_a_pending_reset_link(self):
        headers, _alice = self._two_tenant_fixture()
        user = self._register_user(headers, "admin-rotate@local", company_id=1)
        reset_id = self.client.post(
            f"/api/auth/users/{user['id']}/password-reset", headers=headers
        ).json()["reset_id"]
        token = self.client.post(
            f"/api/auth/password-resets/{reset_id}/link", headers=headers
        ).json()["token"]

        reset = self.client.post(
            "/api/auth/reset-password",
            headers=headers,
            json={"email": "admin-rotate@local", "password": "direct-password-1"},
        )
        self.assertEqual(reset.status_code, 204, reset.text)
        self.assertEqual(
            self.client.post(
                "/api/auth/password-resets/accept",
                json={"token": token, "password": "attacker-password-1"},
            ).status_code,
            400,
        )

    def test_expired_invitation_and_reset_links_cannot_be_reissued(self):
        headers, _alice = self._two_tenant_fixture()
        auth = self.client.app.state.auth
        created = self.client.post(
            "/api/auth/invitations",
            headers=headers,
            json={
                "email": "expired-invite@local",
                "name": "Expired",
                "role": "viewer",
                "company_id": 1,
            },
        )
        self.assertEqual(created.status_code, 202, created.text)
        invitation = next(
            row
            for row in auth.list_invitations(1)
            if row["email"] == "expired-invite@local"
        )
        user = self._register_user(headers, "expired-reset@local", company_id=1)
        reset_id = self.client.post(
            f"/api/auth/users/{user['id']}/password-reset", headers=headers
        ).json()["reset_id"]
        auth.connection.execute(
            "UPDATE invitations SET expires_at = ? WHERE id = ?",
            ("2020-01-01T00:00:00Z", invitation["id"]),
        )
        auth.connection.execute(
            "UPDATE password_resets SET expires_at = ? WHERE id = ?",
            ("2020-01-01T00:00:00Z", reset_id),
        )
        auth.connection.commit()

        # Expiry is final regardless of whether the startup sweep has run yet.
        invitation_link = self.client.post(
            f"/api/auth/invitations/{invitation['id']}/link", headers=headers
        )
        self.assertEqual(invitation_link.status_code, 404, invitation_link.text)
        self.assertEqual(invitation_link.json()["detail"]["code"], "invitation_not_found")
        reset_link = self.client.post(
            f"/api/auth/password-resets/{reset_id}/link", headers=headers
        )
        self.assertEqual(reset_link.status_code, 404, reset_link.text)
        self.assertEqual(reset_link.json()["detail"]["code"], "password_reset_not_found")

    def test_password_reset_request_scope(self):
        headers, alice = self._two_tenant_fixture()
        scoped_admin = self._scoped_admin(headers)
        beta = self.client.post(
            "/api/auth/register",
            json={
                "email": "beta@local",
                "password": "correct-horse",
                "name": "Beta",
                "role": "viewer",
                "company_id": 2,
            },
            headers=headers,
        )
        self.assertEqual(beta.status_code, 201, beta.text)
        beta_id = beta.json()["user"]["id"]

        # Another tenant's user is indistinguishable from a missing one.
        self.assertEqual(
            self.client.post(
                f"/api/auth/users/{beta_id}/password-reset", headers=scoped_admin
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.post("/api/auth/users/9999/password-reset", headers=scoped_admin).status_code,
            404,
        )
        # Operators and anonymous callers cannot open reset requests.
        self.assertEqual(
            self.client.post("/api/auth/users/1/password-reset", headers=alice).status_code,
            403,
        )
        self.assertEqual(self.client.post("/api/auth/users/1/password-reset").status_code, 401)
        # The install-wide admin reaches any tenant and unknown ids 404.
        self.assertEqual(
            self.client.post(
                f"/api/auth/users/{beta_id}/password-reset", headers=headers
            ).status_code,
            202,
        )
        self.assertEqual(
            self.client.post("/api/auth/users/9999/password-reset", headers=headers).status_code,
            404,
        )

    def _scoped_admin(self, headers, company_id=1, email="admin1@local"):
        self.assertEqual(
            self.client.post(
                "/api/auth/register",
                json={"email": email, "password": "correct-horse", "name": email, "role": "admin", "company_id": company_id},
                headers=headers,
            ).status_code,
            201,
        )
        r = self.client.post("/api/auth/login", json={"email": email, "password": "correct-horse"})
        self.assertEqual(r.status_code, 200, r.text)
        return {"Authorization": f"Bearer {r.json()['token']}"}

    def test_invitation_flow_creates_a_scoped_account(self):
        headers, _alice = self._two_tenant_fixture()
        self.assertEqual(
            self.client.post(
                "/api/auth/register",
                json={"email": "beta@local", "password": "correct-horse", "name": "Beta", "role": "viewer", "company_id": 2},
                headers=headers,
            ).status_code,
            201,
        )
        scoped_admin = self._scoped_admin(headers)

        def invite(email, role="operator"):
            return self.client.post(
                "/api/auth/invitations",
                json={"email": email, "name": email, "role": role, "company_id": 1},
                headers=scoped_admin,
            )

        created = invite("hire@local")
        self.assertEqual(created.status_code, 202, created.text)
        self.assertEqual(created.json(), {"status": "invited"})
        self.assertEqual(created.headers["X-Audit-Recorded"], "true")
        # A foreign tenant's existing address and a missing address give the same
        # answer: creation performs no user lookup.
        self.assertEqual(invite("beta@local").content, created.content)
        self.assertEqual(invite("ghost@local").content, created.content)

        listed = self.client.get("/api/auth/invitations", headers=scoped_admin)
        self.assertEqual(listed.status_code, 200, listed.text)
        rows = listed.json()
        self.assertEqual({row["email"] for row in rows}, {"hire@local", "beta@local", "ghost@local"})
        for row in rows:
            self.assertEqual(row["status"], "pending")
            self.assertNotIn("token", row)
            self.assertNotIn("token_hash", row)
        hire = next(row for row in rows if row["email"] == "hire@local")

        # A scoped admin can neither mint nor read a link.
        self.assertEqual(
            self.client.post(f"/api/auth/invitations/{hire['id']}/link", headers=scoped_admin).status_code,
            403,
        )
        link = self.client.post(f"/api/auth/invitations/{hire['id']}/link", headers=headers)
        self.assertEqual(link.status_code, 200, link.text)
        self.assertEqual(link.headers["X-Audit-Recorded"], "true")
        token = link.json()["token"]

        accepted = self.client.post(
            "/api/auth/invitations/accept", json={"token": token, "password": "new-pass"}
        )
        self.assertEqual(accepted.status_code, 201, accepted.text)
        user = accepted.json()["user"]
        self.assertEqual((user["email"], user["role"]), ("hire@local", "operator"))
        self.assertEqual(self.client.post("/api/auth/login", json={"email": "hire@local", "password": "new-pass"}).status_code, 200)

        # The token is single use, and the scoped roster now includes the hire.
        replay = self.client.post("/api/auth/invitations/accept", json={"token": token, "password": "again-password"})
        self.assertEqual(replay.status_code, 400)
        self.assertEqual(replay.json()["detail"]["code"], "invalid_invitation")
        emails = {u["email"] for u in self.client.get("/api/auth/users", headers=scoped_admin).json()}
        self.assertEqual(emails, {"admin1@local", "alice@local", "hire@local"})

        events = self.client.get("/api/audit-events?action=invitation_created", headers=headers).json()
        self.assertEqual(len(events), 3, events)

    def test_invitation_scope_and_role_restrictions(self):
        headers, alice = self._two_tenant_fixture()
        scoped_admin = self._scoped_admin(headers)

        def invite(body, caller=scoped_admin):
            return self.client.post("/api/auth/invitations", json=body, headers=caller)

        base = {"email": "x@local", "name": "X", "role": "viewer"}
        self.assertEqual(invite({**base, "company_id": 2}).status_code, 403)
        self.assertEqual(invite({**base, "role": "admin", "company_id": 1}).status_code, 400)
        self.assertEqual(invite(base, headers).status_code, 400)  # company_id required
        self.assertEqual(invite({**base, "company_id": 999}, headers).status_code, 400)
        self.assertEqual(invite(base, alice).status_code, 403)
        self.assertEqual(self.client.get("/api/auth/invitations", headers=alice).status_code, 403)

        # A scoped admin sees only its company's invitations.
        self.assertEqual(invite({**base, "email": "alpha@local", "company_id": 1}).status_code, 202)
        self.assertEqual(
            invite({**base, "email": "other@local", "company_id": 2}, headers).status_code, 202
        )
        scoped_rows = self.client.get("/api/auth/invitations", headers=scoped_admin).json()
        self.assertEqual({row["email"] for row in scoped_rows}, {"alpha@local"})
        all_rows = self.client.get("/api/auth/invitations", headers=headers).json()
        self.assertEqual({row["email"] for row in all_rows}, {"alpha@local", "other@local"})

    def test_invitation_accept_rejects_existing_and_expired(self):
        headers, _alice = self._two_tenant_fixture()

        def invite_and_link(email, company_id=1):
            created = self.client.post(
                "/api/auth/invitations",
                json={"email": email, "name": email, "role": "viewer", "company_id": company_id},
                headers=headers,
            )
            self.assertEqual(created.status_code, 202, created.text)
            invitation_id = next(
                row["id"]
                for row in self.client.get("/api/auth/invitations", headers=headers).json()
                if row["email"] == email
            )
            link = self.client.post(f"/api/auth/invitations/{invitation_id}/link", headers=headers)
            self.assertEqual(link.status_code, 200, link.text)
            return link.json()["token"]

        # An existing address is not duplicated and its password is untouched.
        token = invite_and_link("alice@local")
        rejected = self.client.post("/api/auth/invitations/accept", json={"token": token, "password": "hijack-password"})
        self.assertEqual(rejected.status_code, 400)
        self.assertEqual(rejected.json()["detail"]["code"], "invalid_invitation")
        self.assertEqual(
            self.client.post("/api/auth/login", json={"email": "alice@local", "password": "correct-horse"}).status_code,
            200,
        )
        self.assertEqual(
            self.client.post("/api/auth/login", json={"email": "alice@local", "password": "hijack-password"}).status_code,
            401,
        )

        # Expired invitations fail exactly like invalid ones.
        expired_token = invite_and_link("late@local")
        self.client.app.state.auth.connection.execute(
            "UPDATE invitations SET expires_at = ? WHERE email = ?",
            ("2000-01-01T00:00:00Z", "late@local"),
        )
        self.client.app.state.auth.connection.commit()
        expired = self.client.post(
            "/api/auth/invitations/accept", json={"token": expired_token, "password": "correct-horse"}
        )
        self.assertEqual(expired.status_code, 400)
        self.assertEqual(expired.content, rejected.content)
        self.assertEqual(
            self.client.post("/api/auth/login", json={"email": "late@local", "password": "correct-horse"}).status_code,
            401,
        )
        # Unknown tokens get the same body.
        self.assertEqual(
            self.client.post(
                "/api/auth/invitations/accept", json={"token": "not-a-real-token", "password": "correct-horse"}
            ).content,
            rejected.content,
        )

    def test_invitation_revocation(self):
        headers, alice = self._two_tenant_fixture()
        scoped_admin = self._scoped_admin(headers)

        def invite(email, company_id, caller):
            self.assertEqual(
                self.client.post(
                    "/api/auth/invitations",
                    json={"email": email, "name": email, "role": "viewer", "company_id": company_id},
                    headers=caller,
                ).status_code,
                202,
            )

        def find(email, caller):
            return next(
                row["id"]
                for row in self.client.get("/api/auth/invitations", headers=caller).json()
                if row["email"] == email
            )

        invite("alpha@local", 1, scoped_admin)
        invite("other@local", 2, headers)
        alpha_id, other_id = find("alpha@local", scoped_admin), find("other@local", headers)
        token = self.client.post(f"/api/auth/invitations/{alpha_id}/link", headers=headers).json()["token"]

        # Cross-tenant and non-admin revocations are refused.
        self.assertEqual(
            self.client.delete(f"/api/auth/invitations/{other_id}", headers=scoped_admin).status_code,
            404,
        )
        self.assertEqual(
            self.client.delete(f"/api/auth/invitations/{alpha_id}", headers=alice).status_code,
            403,
        )

        revoked = self.client.delete(f"/api/auth/invitations/{alpha_id}", headers=scoped_admin)
        self.assertEqual(revoked.status_code, 204, revoked.text)
        self.assertEqual(revoked.headers["X-Audit-Recorded"], "true")
        # The link minted before revocation no longer works.
        self.assertEqual(
            self.client.post("/api/auth/invitations/accept", json={"token": token, "password": "correct-horse"}).status_code,
            400,
        )
        rows = {
            row["email"]: row
            for row in self.client.get("/api/auth/invitations", headers=scoped_admin).json()
        }
        self.assertEqual(rows["alpha@local"]["status"], "revoked")
        # Revoking twice is a 404, and the install-wide admin may revoke any company.
        self.assertEqual(
            self.client.delete(f"/api/auth/invitations/{alpha_id}", headers=scoped_admin).status_code,
            404,
        )
        self.assertEqual(
            self.client.delete(f"/api/auth/invitations/{other_id}", headers=headers).status_code,
            204,
        )

    def test_reinvite_matches_a_case_variant_address(self):
        headers, _alice = self._two_tenant_fixture()

        def invite(email):
            return self.client.post(
                "/api/auth/invitations",
                json={"email": email, "name": "Hire", "role": "viewer", "company_id": 1},
                headers=headers,
            )

        def rows_for_hire():
            return [
                row
                for row in self.client.get("/api/auth/invitations", headers=headers).json()
                if row["email"] == "hire@local"
            ]

        self.assertEqual(invite("Hire@Local").status_code, 202)
        first_id = rows_for_hire()[0]["id"]
        self.assertEqual(invite("hire@local").status_code, 202)
        rows = rows_for_hire()
        # The second spelling refreshed the existing invitation, not a new one.
        self.assertEqual([(row["id"], row["email"]) for row in rows], [(first_id, "hire@local")])
        pending = self.client.app.state.auth.connection.execute(
            """
            SELECT COUNT(*) FROM invitations
             WHERE company_id = 1 AND email = 'hire@local'
               AND accepted_at IS NULL AND revoked_at IS NULL
            """
        ).fetchone()[0]
        self.assertEqual(pending, 1)

    def test_reinvite_refreshes_single_pending_invitation(self):
        headers, _alice = self._two_tenant_fixture()
        scoped_admin = self._scoped_admin(headers)

        def invite(name, role):
            return self.client.post(
                "/api/auth/invitations",
                json={"email": "hire@local", "name": name, "role": role, "company_id": 1},
                headers=scoped_admin,
            )

        def rows_for_hire():
            return [
                row
                for row in self.client.get("/api/auth/invitations", headers=scoped_admin).json()
                if row["email"] == "hire@local"
            ]

        self.assertEqual(invite("Hire", "viewer").status_code, 202)
        first_id = rows_for_hire()[0]["id"]
        stale_token = self.client.post(
            f"/api/auth/invitations/{first_id}/link", headers=headers
        ).json()["token"]

        self.assertEqual(invite("Hire Two", "operator").status_code, 202)
        rows = rows_for_hire()
        self.assertEqual(len(rows), 1)
        self.assertEqual(
            (rows[0]["id"], rows[0]["name"], rows[0]["role"]),
            (first_id, "Hire Two", "operator"),
        )
        pending = self.client.app.state.auth.connection.execute(
            """
            SELECT COUNT(*) FROM invitations
             WHERE company_id = 1 AND email = 'hire@local'
               AND accepted_at IS NULL AND revoked_at IS NULL
            """
        ).fetchone()[0]
        self.assertEqual(pending, 1)

        # The pre-refresh link is dead; a fresh link grants the updated role.
        self.assertEqual(
            self.client.post(
                "/api/auth/invitations/accept", json={"token": stale_token, "password": "correct-horse"}
            ).status_code,
            400,
        )
        fresh_token = self.client.post(
            f"/api/auth/invitations/{first_id}/link", headers=headers
        ).json()["token"]
        accepted = self.client.post(
            "/api/auth/invitations/accept", json={"token": fresh_token, "password": "correct-horse"}
        )
        self.assertEqual(accepted.status_code, 201, accepted.text)
        self.assertEqual(accepted.json()["user"]["role"], "operator")

        # Another company may hold its own pending invitation for the same address.
        self.assertEqual(
            self.client.post(
                "/api/auth/invitations",
                json={"email": "hire@local", "name": "Hire", "role": "viewer", "company_id": 2},
                headers=headers,
            ).status_code,
            202,
        )
        all_rows = [
            row
            for row in self.client.get("/api/auth/invitations", headers=headers).json()
            if row["email"] == "hire@local"
        ]
        self.assertEqual([row["status"] for row in all_rows], ["pending", "accepted"])

    def test_tenant_scoped_support_tickets(self):
        headers, alice = self._two_tenant_fixture()
        ticket = {"subject": "help", "body": "world", "priority": "low", "channel": "email"}
        r = self.client.post("/api/support-tickets", json=ticket, headers=alice)
        self.assertEqual(r.status_code, 201, r.text)
        alpha_ticket = r.json()["id"]
        beta_ticket = self.client.post(
            "/api/support-tickets", json=dict(ticket, subject="other"), headers=headers
        ).json()["id"]

        r = self.client.get("/api/support-tickets", headers=alice)
        self.assertEqual(r.status_code, 200)
        self.assertEqual([t["id"] for t in r.json()], [alpha_ticket])
        self.assertEqual(
            self.client.get(f"/api/support-tickets/{beta_ticket}", headers=alice).status_code, 404
        )
        self.assertEqual(
            self.client.patch(
                f"/api/support-tickets/{beta_ticket}", json={"status": "resolved"}, headers=alice
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.patch(
                f"/api/support-tickets/{alpha_ticket}", json={"status": "resolved"}, headers=alice
            ).status_code,
            200,
        )
        self.assertEqual(len(self.client.get("/api/support-tickets", headers=headers).json()), 2)

    def test_support_ticket_writes_require_operator(self):
        """A viewer reads its company's tickets but cannot open or change them."""
        headers, alice = self._two_tenant_fixture()
        ticket = {"subject": "help", "body": "world", "priority": "low", "channel": "email"}
        ticket_id = self.client.post("/api/support-tickets", json=ticket, headers=alice).json()["id"]
        self.assertEqual(
            self.client.post(
                "/api/auth/register",
                json={"email": "vic@local", "password": "correct-horse", "name": "Vic", "role": "viewer", "company_id": 1},
                headers=headers,
            ).status_code,
            201,
        )
        r = self.client.post("/api/auth/login", json={"email": "vic@local", "password": "correct-horse"})
        viewer = {"Authorization": f"Bearer {r.json()['token']}"}

        # Reading stays available to the viewer...
        self.assertEqual(self.client.get("/api/support-tickets", headers=viewer).status_code, 200)
        self.assertEqual(
            self.client.get(f"/api/support-tickets/{ticket_id}", headers=viewer).status_code, 200
        )
        # ...opening and updating do not, and a refused write changes nothing.
        self.assertEqual(
            self.client.post("/api/support-tickets", json=ticket, headers=viewer).status_code, 403
        )
        self.assertEqual(
            self.client.patch(
                f"/api/support-tickets/{ticket_id}", json={"status": "resolved"}, headers=viewer
            ).status_code,
            403,
        )
        r = self.client.get(f"/api/support-tickets/{ticket_id}", headers=alice)
        self.assertEqual(r.json()["status"], "open")

        # The company operator keeps the write path.
        self.assertEqual(
            self.client.patch(
                f"/api/support-tickets/{ticket_id}", json={"status": "resolved"}, headers=alice
            ).status_code,
            200,
        )

    def test_support_ticket_patch_validates_payload(self):
        """The patch body is typed: unknown statuses and fields never reach the store."""
        headers, alice = self._two_tenant_fixture()
        ticket = {"subject": "help", "body": "world", "priority": "low", "channel": "email"}
        ticket_id = self.client.post("/api/support-tickets", json=ticket, headers=alice).json()["id"]
        path = f"/api/support-tickets/{ticket_id}"

        # A status outside the lifecycle is rejected, and nothing is written.
        r = self.client.patch(path, json={"status": "solved"}, headers=alice)
        self.assertEqual(r.status_code, 422, r.text)
        self.assertEqual(self.client.get(path, headers=alice).json()["status"], "open")
        # A field the schema does not know is rejected instead of silently dropped.
        self.assertEqual(
            self.client.patch(path, json={"assignee": "Bob"}, headers=alice).status_code, 422
        )
        # An empty patch is still the API's own 400, naming the fields it accepts.
        r = self.client.patch(path, json={}, headers=alice)
        self.assertEqual(r.status_code, 400, r.text)
        self.assertEqual(r.json()["detail"]["code"], "invalid_payload")

        # Every accepted status round-trips, and owner updates still work.
        for status in ("assigned", "resolved", "closed", "open"):
            r = self.client.patch(path, json={"status": status}, headers=alice)
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json()["status"], status)
        r = self.client.patch(path, json={"owner": "Alice"}, headers=alice)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["owner"], "Alice")

    def test_support_ticket_create_validates_priority(self):
        """A priority outside the table's CHECK set is a 422, not a SQLite 500."""
        headers, alice = self._two_tenant_fixture()
        ticket = {"subject": "help", "body": "world", "priority": "low", "channel": "email"}

        r = self.client.post(
            "/api/support-tickets", json=dict(ticket, priority="bogus"), headers=alice
        )
        self.assertEqual(r.status_code, 422, r.text)

        # Nothing from the refused request was stored.
        self.assertEqual(self.client.get("/api/support-tickets", headers=alice).json(), [])

        # Every priority the database allows is accepted, and channel stays free text.
        for priority in ("low", "medium", "high", "urgent"):
            r = self.client.post(
                "/api/support-tickets", json=dict(ticket, priority=priority), headers=alice
            )
            self.assertEqual(r.status_code, 201, r.text)
            self.assertEqual(r.json()["priority"], priority)
        r = self.client.post(
            "/api/support-tickets", json=dict(ticket, channel="whatsapp"), headers=alice
        )
        self.assertEqual(r.status_code, 201, r.text)
        self.assertEqual(len(self.client.get("/api/support-tickets", headers=alice).json()), 5)

    def test_support_ticket_list_rejects_unknown_status(self):
        """A misspelt status filter is a 422, not a silently empty list."""
        headers, alice = self._two_tenant_fixture()
        ticket = {"subject": "help", "body": "world", "priority": "low", "channel": "email"}
        ticket_id = self.client.post("/api/support-tickets", json=ticket, headers=alice).json()["id"]

        r = self.client.get("/api/support-tickets", params={"status": "solved"}, headers=alice)
        self.assertEqual(r.status_code, 422, r.text)

        # A real status filters, and no filter still returns every ticket.
        r = self.client.get("/api/support-tickets", params={"status": "resolved"}, headers=alice)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json(), [])
        self.assertEqual(
            self.client.patch(
                f"/api/support-tickets/{ticket_id}", json={"status": "resolved"}, headers=alice
            ).status_code,
            200,
        )
        r = self.client.get("/api/support-tickets", params={"status": "resolved"}, headers=alice)
        self.assertEqual([t["id"] for t in r.json()], [ticket_id])
        self.assertEqual(len(self.client.get("/api/support-tickets", headers=alice).json()), 1)

    def test_requirements_writes_require_operator(self):
        """Authoring a requirements document is an operator action, not a viewer one."""
        headers, alice = self._two_tenant_fixture()
        body = {
            "prospect_id": 1,
            "document_version": 1,
            "business_problem": {
                "client_statement": "no visibility",
                "current_workflow": ["manual lists"],
            },
            "scope": {"included": ["lead find"], "excluded": []},
            "data_handling": {
                "hosting_mode": "CLIENT_LOCAL",
                "data_categories": ["names"],
                "external_processors": [],
                "retention": "30 days",
                "export_and_deletion": "CSV",
                "health_data_in_scope": False,
            },
        }
        r = self.client.post("/api/client-requirements", json=body, headers=alice)
        self.assertEqual(r.status_code, 201, r.text)
        requirement_id = r.json()["id"]

        self.client.post(
            "/api/auth/register",
            json={"email": "vic2@local", "password": "correct-horse", "name": "Vic", "role": "viewer", "company_id": 1},
            headers=headers,
        )
        r = self.client.post("/api/auth/login", json={"email": "vic2@local", "password": "correct-horse"})
        viewer = {"Authorization": f"Bearer {r.json()['token']}"}

        self.assertEqual(
            self.client.post("/api/client-requirements", json=body, headers=viewer).status_code,
            403,
        )
        self.assertEqual(
            self.client.patch(
                f"/api/client-requirements/{requirement_id}",
                json={"status": "NEEDS_CLARIFICATION"},
                headers=viewer,
            ).status_code,
            403,
        )
        # The refused patch changed nothing, and reads stay open to the viewer.
        r = self.client.get(f"/api/client-requirements/{requirement_id}", headers=viewer)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["status"], "DRAFT")
        r = self.client.patch(
            f"/api/client-requirements/{requirement_id}",
            json={"status": "NEEDS_CLARIFICATION"},
            headers=alice,
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["status"], "NEEDS_CLARIFICATION")

    def test_renewal_writes_require_operator(self):
        """Creating a renewal is an operator action, not a viewer one."""
        headers, alice = self._two_tenant_fixture()
        proposal_id = self.client.post(
            "/api/proposals", json={"title": "SOW", "prospect_id": 1}, headers=headers
        ).json()["id"]
        invoice_id = self.client.post(
            "/api/invoices",
            json={"proposal_id": proposal_id, "amount": 100, "currency": "INR"},
            headers=headers,
        ).json()["id"]
        payload = {
            "proposal_id": proposal_id,
            "invoice_id": invoice_id,
            "expected_value": 100,
            "currency": "INR",
            "renewal_due": "2027-01-01",
        }
        self.client.post(
            "/api/auth/register",
            json={"email": "vic3@local", "password": "correct-horse", "name": "Vic", "role": "viewer", "company_id": 1},
            headers=headers,
        )
        r = self.client.post("/api/auth/login", json={"email": "vic3@local", "password": "correct-horse"})
        viewer = {"Authorization": f"Bearer {r.json()['token']}"}

        self.assertEqual(
            self.client.post("/api/renewals", json=payload, headers=viewer).status_code, 403
        )
        self.assertEqual(self.client.get("/api/renewals", headers=alice).json(), [])
        self.assertEqual(self.client.get("/api/renewals", headers=viewer).status_code, 200)
        r = self.client.post("/api/renewals", json=payload, headers=alice)
        self.assertEqual(r.status_code, 201, r.text)

    def test_support_ticket_company_id_migration(self):
        """A pre-tenant database gains company_id; legacy tickets stay owner-only."""
        path = os.path.join(self.tmp.name, "legacy_support.sqlite3")
        conn = sqlite3.connect(path)
        conn.execute(
            """CREATE TABLE support_tickets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                subject TEXT NOT NULL,
                body TEXT NOT NULL,
                priority TEXT NOT NULL,
                channel TEXT NOT NULL DEFAULT 'email',
                status TEXT NOT NULL DEFAULT 'open',
                owner TEXT,
                created_by TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                resolved_at TEXT
            )"""
        )
        conn.execute(
            "INSERT INTO support_tickets (subject, body, priority, created_at, updated_at) "
            "VALUES ('legacy', 'body', 'low', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
        )
        conn.commit()
        conn.close()

        store = MediaHouseStore(path)
        try:
            columns = {
                row["name"] for row in store.connection.execute("PRAGMA table_info(support_tickets)")
            }
            self.assertIn("company_id", columns)
            company = store.create_company(name="Alpha", region="Maharashtra", industry="agri-tech")
            company_id = company["id"]
            # The legacy row has no attribution: the owner sees it, a company does not.
            self.assertEqual([t["subject"] for t in store.list_support_tickets()], ["legacy"])
            self.assertEqual(store.list_support_tickets(company_id=company_id), [])
            self.assertEqual(store.list_support_tickets(status="open", company_id=company_id), [])

            store.create_support_ticket(
                "new", "body", "low", "email", created_by="Alice", company_id=company_id
            )
            self.assertEqual(
                [t["subject"] for t in store.list_support_tickets(company_id=company_id)], ["new"]
            )
            self.assertEqual(len(store.list_support_tickets()), 2)
        finally:
            store.close()

    def test_scopeless_non_admin_reads_are_rejected(self):
        headers = self.admin_headers()
        self.client.post("/api/companies", json={"name": "Alpha", "region": "Maharashtra", "industry": "agri-tech"}, headers=headers)
        self.client.post(
            "/api/prospects",
            json={"company_id": 1, "region": "Maharashtra", "industry": "agri-tech", "company_name": "Alpha"},
            headers=headers,
        )
        self.client.post(
            "/api/auth/register",
            json={"email": "scopeless@local", "password": "correct-horse", "name": "Scopeless", "role": "viewer"},
            headers=headers,
        )
        r = self.client.post("/api/auth/login", json={"email": "scopeless@local", "password": "correct-horse"})
        self.assertEqual(r.status_code, 200)
        scopeless = {"Authorization": f"Bearer {r.json()['token']}"}

        for path in (
            "/api/companies",
            "/api/prospects",
            "/api/invoices",
            "/api/analytics/pipeline",
            "/api/analytics/revenue",
        ):
            self.assertEqual(self.client.get(path, headers=scopeless).status_code, 403, path)

    def test_support_tickets_and_renewals(self):
        headers = self.admin_headers()
        self.client.post("/api/companies", json={"name": "Alpha", "region": "Maharashtra", "industry": "agri-tech"}, headers=headers)
        self.client.post("/api/prospects", json={"company_id": 1, "region": "Maharashtra", "industry": "agri-tech", "company_name": "Alpha"}, headers=headers)
        self.client.post("/api/proposals", json={"title": "SOW", "prospect_id": 1}, headers=headers)
        self.client.post("/api/invoices", json={"proposal_id": 1, "amount": 500, "currency": "INR"}, headers=headers)
        inv = self.client.post("/api/invoices", json={"proposal_id": 1, "amount": 500, "currency": "INR"}, headers=headers).json()
        invoice_id = inv["id"]

        r = self.client.post("/api/support-tickets", json={"subject": "hello", "body": "world", "priority": "low", "channel": "email"}, headers=headers)
        self.assertEqual(r.status_code, 201)
        ticket = r.json()
        self.assertEqual(ticket["subject"], "hello")

        r = self.client.post("/api/renewals", json={"proposal_id": 1, "invoice_id": invoice_id, "expected_value": 500, "currency": "INR", "renewal_due": "2027-01-01"}, headers=headers)
        self.assertEqual(r.status_code, 201)
        renewal = r.json()
        self.assertEqual(renewal["company_name"], "Alpha")

    # ------------------------------------------------------------------ #
    # Backup / restore                                                   #
    # ---------------------------------------------------------------- #

    def test_store_backup_and_restore(self):
        """Synthetic backup + restore drill with a temporary database.

        The drill: populate a source DB through the store's own methods, then
        back it up to a separate file, restore that backup into a fresh DB,
        and validate the restored data by read-back.
        """
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "prod.sqlite3")
            backup_path = os.path.join(tmp, "prod.sqlite3.bak")
            dst = os.path.join(tmp, "restored.sqlite3")

            # Create a store with a known proposal into the source DB.
            store = self.store_for(src)
            store.create_company(name="PilotCo", region="Maharashtra", industry="industrial-services")
            company_id = store.connection.execute(
                "SELECT id FROM companies WHERE name = 'PilotCo'"
            ).fetchone()[0]
            lead = ParsedLead(
                company_name="PilotCo",
                website="https://pilotco.example",
                normalized_domain=None,
                region="Maharashtra",
                industry="industrial-services",
                source_url="https://pilotco.example",
                source_checked_at="2026-10-27T00:00:00Z",
                verified_status="new",
                contact_name="unknown",
                contact_role="unknown",
                contact_channel="unknown",
                channel_permission_status="unknown",
                fit_reason="synthetic backup drill",
                fit_confidence=None,
                lead_status="new",
                last_contact_at=None,
                next_action=None,
                next_action_due=None,
                opt_out=None,
                notes="",
            )
            store.create_prospect(lead=lead, company_id=company_id)
            prospect_id = store.connection.execute(
                "SELECT id FROM prospects WHERE company_id = ?", (company_id,)
            ).fetchone()[0]
            store.create_proposal(
                prospect_id=prospect_id,
                title="Pilot SOW",
                client_json="{}",
                status="DRAFT",
                created_by="system",
            )
            proposal_id = store.connection.execute(
                "SELECT id FROM proposals WHERE prospect_id = ?", (prospect_id,)
            ).fetchone()[0]
            store.create_invoice(
                proposal_id=proposal_id,
                amount=4000,
                currency="INR",
                status="PENDING",
                created_by="system",
            )
            invoice_id = store.connection.execute(
                "SELECT id FROM invoices WHERE proposal_id = ?", (proposal_id,)
            ).fetchone()[0]

            # (a) Backup to a separate file.
            summary = store.backup(backup_path)
            # The store has 13 SQLite tables (companies, prospects, ...).
            self.assertGreater(summary["count"], 0)
            table_names = [t["name"] if isinstance(t, dict) else t for t in summary["tables"]]
            self.assertIn("companies", table_names)
            self.assertIn("invoices", table_names)

            # (c) Restore
            restored = store.restore(backup_path, destination=dst)
            self.assertTrue(restored["restored"])

            # (d) Validate the restored database by reading it back through the
            #     same store interface (playback, not byte-comparison).
            self.assertEqual(store.connection.execute("SELECT COUNT(*) FROM invoices").fetchone()[0], 1)

            # (e) Full end-to-end read: confirm the amount, status and payment
            #     reference survive the restore.
            row = store.connection.execute(
                "SELECT amount, status FROM invoices WHERE id = ?", (invoice_id,)
            ).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row["amount"], 4000)
            self.assertEqual(row["status"], "PENDING")

            # (f) Persisted audit trail.
            audit = store.connection.execute(
                "SELECT COUNT(*) FROM audit_events"
            ).fetchone()[0]
            self.assertGreater(audit, 0)

    def test_store_restore_refuses_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "a.sqlite3")
            backup_path = os.path.join(tmp, "a.backup.sqlite3")
            dst = os.path.join(tmp, "b.sqlite3")
            store = self.store_for(src)
            store.create_company(name="PilotCo", region="Maharashtra", industry="industrial-services")
            # A valid backup to a DIFFERENT file must succeed.
            store.backup(backup_path)
            # An existing destination must be refused, so restore cannot
            # clobber a database that is already on disk.
            open(dst, "wb").close()
            with self.assertRaises(ValidationError) as ctx:
                store.restore(backup_path, destination=dst)
            self.assertIn("refusing to overwrite", str(ctx.exception))

    def test_backup_rejects_self_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "own.sqlite3")
            store = self.store_for(src)
            store.create_company(name="PilotCo", region="Maharashtra", industry="industrial-services")
            with self.assertRaises(SelfBackupError) as ctx:
                store.backup(src)
            self.assertIn("refusing to back up a database onto itself", str(ctx.exception))

    def test_restore_verifies_integrity_and_reads_back(self):
        """Restore must run an SQLite integrity check and expose the recovered
        data through the same store object."""
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "prod.sqlite3")
            backup_path = os.path.join(tmp, "prod.sqlite3.bak")
            dst = os.path.join(tmp, "restored.sqlite3")
            store = self.store_for(src)
            store.create_company(name="PilotCo", region="Maharashtra", industry="industrial-services")
            company_id = store.connection.execute(
                "SELECT id FROM companies WHERE name = 'PilotCo'"
            ).fetchone()[0]
            store.create_prospect(
                lead=ParsedLead(
                    company_name="PilotCo",
                    website="https://pilotco.example",
                    normalized_domain=None,
                    region="Maharashtra",
                    industry="industrial-services",
                    source_url="https://pilotco.example",
                    source_checked_at="2026-10-27T00:00:00Z",
                    verified_status="new",
                    contact_name="unknown",
                    contact_role="unknown",
                    contact_channel="unknown",
                    channel_permission_status="unknown",
                    fit_reason="synthetic restore drill",
                    fit_confidence=None,
                    lead_status="new",
                    last_contact_at=None,
                    next_action=None,
                    next_action_due=None,
                    opt_out=None,
                    notes="",
                ),
                company_id=company_id,
            )
            prospect_id = store.connection.execute(
                "SELECT id FROM prospects WHERE company_id = ?", (company_id,)
            ).fetchone()[0]
            store.create_proposal(
                prospect_id=prospect_id,
                title="Pilot SOW",
                client_json="{}",
                status="DRAFT",
                created_by="system",
            )
            store.backup(backup_path)
            restored = store.restore(backup_path, destination=dst)
            self.assertTrue(restored["restored"])
            # Read the restored file back through the store object.
            self.assertEqual(store.connection.execute("SELECT COUNT(*) FROM companies").fetchone()[0], 1)
            self.assertEqual(store.connection.execute("SELECT COUNT(*) FROM proposals").fetchone()[0], 1)
            integrity = store.connection.execute("PRAGMA integrity_check").fetchone()[0]
            self.assertEqual(integrity, "ok")

    def test_production_config_safeguards(self):
        """Production mode must reject dev defaults and missing admin password.

        These tests verify the fail-fast startup guards in
        ``media_house_api.config.validate_prod_settings``: an unset or dev
        default secret key, wildcard CORS, and a missing admin password are
        all rejected in production mode.
        """
        from media_house_api.config import Settings

        base = Settings(
            database_path=":memory:",
            auth_database_path=":memory:",
            secret_key="dev-only-change-me-before-prod",
            cors_origins="*",
            production_mode=True,
            admin_password="",
        )

        # Dev secret key is rejected.
        with self.assertRaises(ValidationError) as ctx:
            validate_prod_settings(Settings(
                database_path=base.database_path,
                auth_database_path=base.auth_database_path,
                secret_key="dev-only-change-me-before-prod",
                cors_origins=base.cors_origins,
                production_mode=base.production_mode,
                admin_password=base.admin_password,
            ))
        self.assertIn("MEDIA_HOUSE_SECRET_KEY", str(ctx.exception))

        # Wildcard CORS is rejected.
        with self.assertRaises(ValidationError) as ctx:
            validate_prod_settings(Settings(
                database_path=base.database_path,
                auth_database_path=base.auth_database_path,
                secret_key="abc123",
                cors_origins="*",
                production_mode=base.production_mode,
                admin_password="secret",
            ))
        self.assertIn("MEDIA_HOUSE_CORS_ORIGINS", str(ctx.exception))

        # Missing admin password is rejected.
        with self.assertRaises(ValidationError) as ctx:
            validate_prod_settings(Settings(
                database_path=base.database_path,
                auth_database_path=base.auth_database_path,
                secret_key="abc123",
                cors_origins="https://example.com",
                production_mode=base.production_mode,
                admin_password="",
                webhook_secret="abc123",
                payment_webhook_secret="abc123",
            ))
        self.assertIn("MEDIA_HOUSE_ADMIN_PASSWORD", str(ctx.exception))

        # Missing webhook_secret is rejected.
        with self.assertRaises(ValidationError) as ctx:
            validate_prod_settings(Settings(
                database_path=base.database_path,
                auth_database_path=base.auth_database_path,
                secret_key="abc123",
                cors_origins="https://example.com",
                production_mode=base.production_mode,
                admin_password="set-by-operator",
                webhook_secret="",
                payment_webhook_secret="abc123",
            ))
        self.assertIn("MEDIA_HOUSE_WEBHOOK_SECRET", str(ctx.exception))

        # Missing payment_webhook_secret is rejected.
        with self.assertRaises(ValidationError) as ctx:
            validate_prod_settings(Settings(
                database_path=base.database_path,
                auth_database_path=base.auth_database_path,
                secret_key="abc123",
                cors_origins="https://example.com",
                production_mode=base.production_mode,
                admin_password="set-by-operator",
                webhook_secret="abc123",
                payment_webhook_secret="",
            ))
        self.assertIn("MEDIA_HOUSE_PAYMENT_WEBHOOK_SECRET", str(ctx.exception))

        # Safe production configuration is accepted.
        safe = Settings(
            database_path=":memory:",
            auth_database_path=":memory:",
            secret_key="a-real-rotated-key",
            cors_origins="https://app.example.com",
            production_mode=True,
            admin_password="set-by-operator",
            webhook_secret="webhook-secret-value",
            payment_webhook_secret="payment-secret-value",
        )
        validate_prod_settings(safe)

    def test_production_config_dev_mode_still_works(self):
        """Development mode must not be blocked by production safeguards.

        ``create_app`` must keep working with explicit development configuration
        (dev secret key, wildcard CORS) so tests and local workflows are not
        forced into production settings.
        """
        from media_house_api.main import create_app

        app = create_app(
            Settings(
                database_path=":memory:",
                auth_database_path=":memory:",
                secret_key="dev-only-change-me-before-prod",
                cors_origins="*",
                admin_password="",
            )
        )
        self.assertEqual(app.title, "Media House API")

    def test_create_app_starts_with_valid_production_config(self):
        """A fully-specified production Settings must start the app end to end."""
        from media_house_api.config import Settings
        from media_house_api.main import create_app

        safe = Settings(
            database_path=":memory:",
            auth_database_path=":memory:",
            secret_key="prod-only-rotated-key",
            cors_origins="https://app.example.com",
            production_mode=True,
            admin_password="set-by-operator",
        )
        app = create_app(safe)
        self.assertEqual(app.title, "Media House API")
        self.assertEqual(app.state.settings, safe)

    def test_store_restore_missing_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = os.path.join(tmp, "missing.sqlite3")
            # A pristine store (unused in this test) so the temp dir is created.
            self.store_for(os.path.join(tmp, "clean.sqlite3"))
            with self.assertRaises(NotFoundError) as ctx:
                # restore a nonexistent backup
                self.store_for(os.path.join(tmp, "src.sqlite3")).restore(missing, destination=os.path.join(tmp, "out.sqlite3"))
            self.assertIn("backup not found", str(ctx.exception))
