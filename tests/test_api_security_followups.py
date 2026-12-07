"""Focused tests for the auth hardening follow-ups."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent))

from media_house_api.security import idle_cutoff  # noqa: E402

from test_api import ADMIN_EMAIL, ADMIN_PASSWORD, _app  # noqa: E402


class AuthHardeningTest(unittest.TestCase):
    def setUp(self):
        self.client, self.tmp = _app()
        self.addCleanup(self.tmp.cleanup)

    def admin_headers(self):
        response = self.client.post(
            "/api/auth/login",
            json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD},
        )
        self.assertEqual(response.status_code, 200, response.text)
        return {"Authorization": f"Bearer {response.json()['token']}"}

    def register(self, headers, email, company_id=None):
        response = self.client.post(
            "/api/auth/register",
            json={
                "email": email,
                "password": "correct-horse",
                "name": email,
                "role": "viewer",
                "company_id": company_id,
            },
            headers=headers,
        )
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()["user"]

    def test_repeated_reads_do_not_rewrite_last_seen_at(self):
        headers = self.admin_headers()
        auth = self.client.app.state.auth
        token = headers["Authorization"].split(" ", 1)[1]
        session = auth.get_session_by_token(token)
        # Recent enough to be live, but older than the 60s touch window.
        recent = idle_cutoff(seconds=90)
        auth.connection.execute(
            "UPDATE sessions SET last_seen_at = ? WHERE id = ?",
            (recent, session["id"]),
        )
        auth.connection.commit()
        self.assertEqual(self.client.get("/api/auth/me", headers=headers).status_code, 200)
        seen = auth.get_session(session["id"])["last_seen_at"]
        self.assertGreater(seen, recent)
        for _ in range(3):
            self.assertEqual(self.client.get("/api/auth/me", headers=headers).status_code, 200)
        self.assertEqual(auth.get_session(session["id"])["last_seen_at"], seen)

    def test_reactivation_rolls_back_when_the_auth_audit_write_fails(self):
        headers = self.admin_headers()
        user = self.register(headers, "reactivate-audit@local")
        self.assertEqual(
            self.client.post(
                f"/api/auth/users/{user['id']}/deactivate", headers=headers
            ).status_code,
            200,
        )
        auth = self.client.app.state.auth
        auth.connection.execute("DROP TABLE auth_audit")
        auth.connection.commit()
        client = TestClient(self.client.app, raise_server_exceptions=False)
        response = client.post(
            f"/api/auth/users/{user['id']}/reactivate", headers=headers
        )
        self.assertEqual(response.status_code, 500, response.text)
        self.assertIsNotNone(auth.get_user(user["id"])["deactivated_at"])

    def test_unlock_rolls_back_when_the_audit_write_fails(self):
        headers = self.admin_headers()
        user = self.register(headers, "unlock-audit@local")
        throttle = self.client.app.state.login_email_throttle
        for source in ("198.51.100.1", "198.51.100.2"):
            for _ in range(2):
                throttle.record_failure("unlock-audit@local", source=source)
        throttle._connection.execute("DROP TABLE throttle_audit")
        throttle._connection.commit()
        client = TestClient(self.client.app, raise_server_exceptions=False)
        response = client.post(
            f"/api/auth/users/{user['id']}/unlock-login", headers=headers
        )
        self.assertEqual(response.status_code, 500, response.text)
        # The counters survived the failed audit write: the account is still locked.
        self.assertEqual(
            self.client.post(
                "/api/auth/login",
                json={"email": "unlock-audit@local", "password": "bad"},
            ).status_code,
            429,
        )

    def test_unlock_writes_a_fail_closed_throttle_audit_row(self):
        headers = self.admin_headers()
        user = self.register(headers, "unlock-ledger@local")
        throttle = self.client.app.state.login_email_throttle
        throttle.record_failure("unlock-ledger@local", source="198.51.100.1")
        response = self.client.post(
            f"/api/auth/users/{user['id']}/unlock-login", headers=headers
        )
        self.assertEqual(response.status_code, 200, response.text)
        rows = throttle._connection.execute(
            "SELECT actor, action, object_id, metadata FROM throttle_audit"
        ).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["actor"], ADMIN_EMAIL)
        self.assertEqual(rows[0]["action"], "login_lockout_cleared")
        self.assertEqual(rows[0]["object_id"], user["id"])

    def test_acceptance_tokens_are_not_accepted_in_the_url_path(self):
        headers = self.admin_headers()
        self.assertEqual(
            self.client.post(
                "/api/companies",
                headers=headers,
                json={"name": "Alpha", "region": "MH", "industry": "agri-tech"},
            ).status_code,
            201,
        )
        created = self.client.post(
            "/api/auth/invitations",
            headers=headers,
            json={
                "email": "path-token@local",
                "name": "Path Token",
                "role": "viewer",
                "company_id": 1,
            },
        )
        self.assertEqual(created.status_code, 202, created.text)
        invitation_id = next(
            row["id"]
            for row in self.client.get("/api/auth/invitations", headers=headers).json()
            if row["email"] == "path-token@local"
        )
        token = self.client.post(
            f"/api/auth/invitations/{invitation_id}/link", headers=headers
        ).json()["token"]
        self.assertEqual(
            self.client.post(
                f"/api/auth/invitations/{token}/accept",
                json={"password": "correct-horse"},
            ).status_code,
            404,
        )
        accepted = self.client.post(
            "/api/auth/invitations/accept",
            json={"token": token, "password": "correct-horse"},
        )
        self.assertEqual(accepted.status_code, 201, accepted.text)

    def test_auth_responses_are_never_cacheable(self):
        login = self.client.post(
            "/api/auth/login",
            json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD},
        )
        self.assertEqual(login.headers["Cache-Control"], "no-store")
        self.assertEqual(login.headers["Pragma"], "no-cache")
        headers = {"Authorization": f"Bearer {login.json()['token']}"}
        for response in (
            self.client.get("/api/auth/me", headers=headers),
            self.client.get("/api/auth/users", headers=headers),
        ):
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.assertEqual(response.headers["Pragma"], "no-cache")
        # Outside the API prefix no-store is not forced (static/root paths).
        self.assertNotIn("Cache-Control", self.client.get("/").headers)


if __name__ == "__main__":
    unittest.main()
