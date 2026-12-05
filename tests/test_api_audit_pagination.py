"""Focused tests for the append-only audit ledgers and unified pagination."""

from __future__ import annotations

import csv
import io
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_api import ADMIN_EMAIL, _app  # noqa: E402


class AuditPaginationTest(unittest.TestCase):
    def setUp(self):
        self.client, self.tmp = _app()
        self.addCleanup(self.tmp.cleanup)
        response = self.client.post(
            "/api/auth/login",
            json={"email": ADMIN_EMAIL, "password": "test-admin-pass"},
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.headers = {"Authorization": f"Bearer {response.json()['token']}"}

    def register(self, email, company_id=None):
        response = self.client.post(
            "/api/auth/register",
            headers=self.headers,
            json={
                "email": email,
                "password": "correct-horse",
                "name": email,
                "role": "viewer",
                "company_id": company_id,
            },
        )
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()["user"]

    def test_audit_rows_are_immutable_but_deletable_for_retention(self):
        self.register("immutable@local")
        auth = self.client.app.state.auth
        row = auth.connection.execute(
            "SELECT id FROM auth_audit WHERE action = 'user_created'"
        ).fetchone()
        self.assertIsNotNone(row)
        with self.assertRaises(Exception):
            auth.connection.execute(
                "UPDATE auth_audit SET action = 'edited' WHERE id = ?", (row["id"],)
            )
        auth.connection.rollback()
        self.assertEqual(auth.prune_audit(before="2999-01-01T00:00:00Z"), 1)
        self.assertIsNone(
            auth.connection.execute("SELECT id FROM auth_audit WHERE id = ?", (row["id"],))
            .fetchone()
        )

    def test_throttle_audit_rows_are_immutable_and_prunable(self):
        user = self.register("throttle-immutable@local")
        throttle = self.client.app.state.login_email_throttle
        response = self.client.post(
            f"/api/auth/users/{user['id']}/unlock-login", headers=self.headers
        )
        self.assertEqual(response.status_code, 200, response.text)
        with self.assertRaises(Exception):
            throttle._connection.execute(
                "UPDATE throttle_audit SET action = 'edited'"
            )
        throttle._connection.rollback()
        self.assertEqual(throttle.prune_audit(before="2999-01-01T00:00:00Z"), 1)

    def test_auth_audit_endpoint_filters_paginates_and_exports(self):
        for index in range(4):
            self.register(f"audit-page-{index}@local")
        first = self.client.get(
            "/api/auth/audit?action=user_created&limit=2", headers=self.headers
        )
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(first.headers["Cache-Control"], "no-store")
        body = first.json()
        self.assertEqual(len(body["items"]), 2)
        self.assertTrue(body["has_more"])
        self.assertIsNotNone(body["next_cursor"])
        second = self.client.get(
            f"/api/auth/audit?action=user_created&limit=2&after={body['next_cursor']}",
            headers=self.headers,
        ).json()
        self.assertEqual(len(second["items"]), 2)
        self.assertFalse(second["has_more"])
        ids = {row["id"] for row in body["items"]} | {row["id"] for row in second["items"]}
        self.assertEqual(len(ids), 4)
        filtered = self.client.get(
            "/api/auth/audit?action=user_deactivated", headers=self.headers
        ).json()
        self.assertEqual(filtered["items"], [])
        time_filtered = self.client.get(
            "/api/auth/audit?occurred_from=2999-01-01T00:00:00Z", headers=self.headers
        ).json()
        self.assertEqual(time_filtered["items"], [])
        exported = self.client.get(
            "/api/auth/audit?format=csv", headers=self.headers
        )
        self.assertEqual(exported.status_code, 200, exported.text)
        self.assertEqual(exported.headers["Cache-Control"], "no-store")
        self.assertTrue(exported.headers["content-type"].startswith("text/csv"))
        rows = list(csv.reader(io.StringIO(exported.text)))
        self.assertEqual(rows[0][0], "id")
        self.assertEqual(len(rows), 5)

    def test_tenant_audit_filter_uses_the_index(self):
        auth = self.client.app.state.auth
        plan = [
            row["detail"]
            for row in auth.connection.execute(
                "EXPLAIN QUERY PLAN SELECT id FROM auth_audit WHERE company_id = 1"
            ).fetchall()
        ]
        self.assertTrue(any("idx_auth_audit_company" in detail for detail in plan), plan)

    def test_legacy_audit_rows_are_backfilled_for_indexed_scoping(self):
        auth = self.client.app.state.auth
        database = auth.database
        with auth._writing(), auth.connection:
            auth.connection.executescript(
                """
                DROP TABLE auth_audit;
                CREATE TABLE auth_audit (
                    id INTEGER PRIMARY KEY,
                    actor TEXT NOT NULL,
                    action TEXT NOT NULL,
                    object_type TEXT NOT NULL,
                    object_id INTEGER,
                    metadata TEXT NOT NULL,
                    occurred_at TEXT NOT NULL
                );
                INSERT INTO auth_audit
                    (actor, action, object_type, object_id, metadata, occurred_at)
                VALUES ('legacy', 'legacy_action', 'user', 999,
                        '{"company_id": 7}', '2020-01-01T00:00:00Z');
                """
            )
        # Reopening runs the migration that backfills the indexed column.
        auth.close()
        from media_house_api.db import AuthStore

        migrated = AuthStore(database)
        self.addCleanup(migrated.close)
        rows = migrated.list_audit(company_id=7, limit=10)
        self.assertEqual([row["action"] for row in rows], ["legacy_action"])
        self.assertEqual(json.loads(rows[0]["metadata"])["company_id"], 7)
        with self.assertRaises(Exception):
            migrated.connection.execute("UPDATE auth_audit SET action = 'edited'")

    def test_scoped_admin_sees_only_its_tenants_audit_rows(self):
        self.client.post(
            "/api/companies",
            headers=self.headers,
            json={"name": "Alpha", "region": "MH", "industry": "agri-tech"},
        )
        self.register("tenant-one@local", company_id=1)
        self.register("install-only@local")
        scoped = self.client.post(
            "/api/auth/register",
            headers=self.headers,
            json={
                "email": "tenant-admin@local",
                "password": "correct-horse",
                "name": "Tenant Admin",
                "role": "admin",
                "company_id": 1,
            },
        )
        self.assertEqual(scoped.status_code, 201, scoped.text)
        login = self.client.post(
            "/api/auth/login",
            json={"email": "tenant-admin@local", "password": "correct-horse"},
        ).json()
        headers = {"Authorization": f"Bearer {login['token']}"}
        body = self.client.get("/api/auth/audit", headers=headers).json()
        actors = {row["metadata"].get("target_email") for row in body["items"]}
        self.assertIn("tenant-one@local", actors)
        self.assertNotIn("install-only@local", actors)
        self.assertTrue(all(row["metadata"].get("company_id") == 1 for row in body["items"]))
        exported = self.client.get("/api/auth/audit?format=csv", headers=headers)
        self.assertEqual(exported.status_code, 200, exported.text)
        self.assertNotIn("install-only@local", exported.text)

    def test_listings_are_bounded_and_paginate(self):
        for index in range(3):
            self.register(f"listed-{index}@local")
        users = self.client.get(
            "/api/auth/users?limit=2&paginated=true", headers=self.headers
        ).json()
        self.assertEqual(len(users["items"]), 2)
        self.assertTrue(users["has_more"])
        next_page = self.client.get(
            f"/api/auth/users?limit=2&paginated=true&after={users['next_cursor']}",
            headers=self.headers,
        ).json()
        self.assertFalse(next_page["has_more"])
        self.assertGreater(
            next_page["items"][0]["id"], users["items"][-1]["id"]
        )
        invitations = self.client.get(
            "/api/auth/invitations?limit=1&paginated=true", headers=self.headers
        ).json()
        self.assertLessEqual(len(invitations["items"]), 1)
        sessions = self.client.get(
            "/api/auth/sessions?limit=1&paginated=true", headers=self.headers
        ).json()
        self.assertEqual(len(sessions["items"]), 1)
        mine = self.client.get(
            "/api/auth/sessions/me?limit=1&paginated=true", headers=self.headers
        ).json()
        self.assertEqual(len(mine["items"]), 1)
        events = self.client.get(
            "/api/audit-events?limit=2&paginated=true", headers=self.headers
        ).json()
        self.assertEqual(len(events["items"]), 2)
        self.assertTrue(events["has_more"])
        too_large = self.client.get(
            "/api/auth/users?limit=5000", headers=self.headers
        )
        self.assertEqual(too_large.status_code, 422)


if __name__ == "__main__":
    unittest.main()
