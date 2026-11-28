"""Migration tests for the auth database.

An auth file created before the one-pending-invitation constraint can contain
several pending invitations for the same company and address. Opening such a
file must not fail and must leave exactly one usable invitation.
"""

from __future__ import annotations

import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from media_house_api.db import AuthStore  # noqa: E402
from media_house_api.security import hash_password, hash_token, now_iso  # noqa: E402


class InvitationMigrationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = str(Path(self.tmp.name) / "auth.sqlite3")

    def _insert_pending(self, store, email, token, company_id=1):
        now = now_iso()
        store.connection.execute(
            """
            INSERT INTO invitations
                (token_hash, email, name, role, company_id, created_at, expires_at)
            VALUES (?, ?, 'Legacy', 'viewer', ?, ?, '2999-01-01T00:00:00Z')
            """,
            (hash_token(token), email, company_id, now),
        )
        store.connection.commit()

    def test_duplicate_pending_invitations_are_deduplicated_on_open(self):
        store = AuthStore(self.path)
        # Simulate a pre-constraint file: remove the index and add duplicates.
        store.connection.execute("DROP INDEX idx_invitations_pending")
        store.connection.commit()
        self._insert_pending(store, "dup@local", "oldest-token")
        self._insert_pending(store, "dup@local", "middle-token")
        self._insert_pending(store, "dup@local", "newest-token")
        store.close()

        # Opening migrates instead of failing on the unique index.
        migrated = AuthStore(self.path)
        rows = migrated.connection.execute(
            """
            SELECT id, token_hash, revoked_at FROM invitations
             WHERE company_id = 1 AND email = 'dup@local'
             ORDER BY id
            """
        ).fetchall()
        self.assertEqual(len(rows), 3)
        self.assertEqual([row["revoked_at"] is None for row in rows], [False, False, True])
        self.assertEqual(rows[0]["token_hash"], None)
        self.assertEqual(rows[1]["token_hash"], None)

        # The constraint now holds: another pending row is rejected.
        with self.assertRaises(sqlite3.IntegrityError):
            self._insert_pending(migrated, "dup@local", "another-token")

        # Only the newest link still works; revoked ones cannot create a user.
        self.assertIsNone(migrated.accept_invitation("oldest-token", "pw"))
        self.assertIsNone(migrated.accept_invitation("middle-token", "pw"))
        user = migrated.accept_invitation("newest-token", "pw")
        self.assertEqual(user["email"], "dup@local")
        self.assertEqual(user["company_id"], 1)
        migrated.close()

    def test_case_variant_pending_invitations_are_merged_case_insensitively(self):
        store = AuthStore(self.path)
        # Simulate a pre-constraint file whose index compared case-sensitively.
        store.connection.execute("DROP INDEX idx_invitations_pending")
        self._insert_pending(store, "Case@Local", "oldest-token")
        self._insert_pending(store, "case@local", "middle-token")
        self._insert_pending(store, "CASE@LOCAL", "newest-token")
        store.close()

        migrated = AuthStore(self.path)
        rows = migrated.connection.execute(
            "SELECT id, email, token_hash, revoked_at FROM invitations ORDER BY id"
        ).fetchall()
        # Every stored address is canonical, and only the newest row is pending.
        self.assertEqual([row["email"] for row in rows], ["case@local"] * 3)
        self.assertEqual(
            [row["revoked_at"] is None for row in rows], [False, False, True]
        )
        self.assertIsNone(rows[0]["token_hash"])
        self.assertIsNone(rows[1]["token_hash"])
        self.assertIsNotNone(rows[2]["token_hash"])

        # The case-insensitive constraint rejects another spelling.
        with self.assertRaises(sqlite3.IntegrityError):
            self._insert_pending(migrated, "cAsE@lOcAl", "another-token")

        # Only the newest link still redeems, and it creates the canonical user.
        self.assertIsNone(migrated.accept_invitation("oldest-token", "pw"))
        self.assertIsNone(migrated.accept_invitation("middle-token", "pw"))
        user = migrated.accept_invitation("newest-token", "pw")
        self.assertEqual(user["email"], "case@local")
        migrated.close()

    def test_plaintext_session_tokens_are_hashed_once_on_open(self):
        store = AuthStore(self.path)
        user = store.create_user(email="sess@local", password="pw", name="Sess", role="viewer")
        store.connection.execute(
            """
            INSERT INTO sessions (user_id, token, created_at, expires_at)
            VALUES (?, 'legacy-raw-token', ?, '2999-01-01T00:00:00Z')
            """,
            (user["id"], now_iso()),
        )
        # Simulate a file written before session tokens were stored as digests.
        store.connection.execute("PRAGMA user_version = 0")
        store.connection.commit()
        store.close()

        migrated = AuthStore(self.path)
        row = migrated.connection.execute("SELECT token FROM sessions").fetchone()
        self.assertEqual(row["token"], hash_token("legacy-raw-token"))
        self.assertNotEqual(row["token"], "legacy-raw-token")
        # The client still presents the raw token; lookups hash it.
        self.assertEqual(migrated.get_session_by_token("legacy-raw-token")["user_id"], user["id"])

        # A second open must not hash the digest again.
        migrated.close()
        reopened = AuthStore(self.path)
        self.assertEqual(reopened.get_session_by_token("legacy-raw-token")["user_id"], user["id"])
        reopened.close()

    def test_deactivation_column_is_added_to_an_older_users_table(self):
        now = now_iso()
        connection = sqlite3.connect(self.path)
        connection.execute(
            """
            CREATE TABLE users (
                id INTEGER PRIMARY KEY,
                email TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                name TEXT NOT NULL,
                role TEXT NOT NULL CHECK (role IN ('admin', 'operator', 'viewer')),
                company_id INTEGER,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        connection.execute(
            """
            INSERT INTO users (email, password_hash, name, role, company_id, created_at, updated_at)
            VALUES ('legacy@local', ?, 'Legacy', 'viewer', 1, ?, ?)
            """,
            (hash_password("pw"), now, now),
        )
        connection.commit()
        connection.close()

        store = AuthStore(self.path)
        row = store.connection.execute(
            "SELECT deactivated_at FROM users WHERE email = 'legacy@local'"
        ).fetchone()
        self.assertIsNone(row["deactivated_at"])
        # A migrated account still authenticates exactly as before.
        result = store.authenticate("legacy@local", "pw")
        self.assertIsNotNone(result)
        self.assertIsNone(result["user"]["deactivated_at"])
        store.close()

    def test_reopening_a_migrated_database_is_idempotent(self):
        store = AuthStore(self.path)
        self._insert_pending(store, "solo@local", "only-token")
        store.close()
        for _ in range(2):
            AuthStore(self.path).close()
        reopened = AuthStore(self.path)
        self.assertIsNotNone(reopened.accept_invitation("only-token", "pw"))
        reopened.close()


class EmailIdentityMigrationTest(unittest.TestCase):
    """Opening an older auth file canonicalizes addresses and locks the form in."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = str(Path(self.tmp.name) / "auth.sqlite3")

    def _insert_legacy_user(self, store, email):
        now = now_iso()
        store.connection.execute(
            """
            INSERT INTO users (email, password_hash, name, role, company_id, created_at, updated_at)
            VALUES (?, ?, 'Legacy', 'viewer', 1, ?, ?)
            """,
            (email, hash_password("pw"), now, now),
        )
        store.connection.commit()

    def test_existing_addresses_are_canonicalized_on_open(self):
        store = AuthStore(self.path)
        # Simulate a file from before the nocase index existed.
        store.connection.execute("DROP INDEX idx_users_email_nocase")
        self._insert_legacy_user(store, "Legacy.Mixed@Local")
        store.close()

        migrated = AuthStore(self.path)
        emails = [
            row["email"]
            for row in migrated.connection.execute("SELECT email FROM users ORDER BY id")
        ]
        self.assertEqual(emails, ["legacy.mixed@local"])

        indexes = {
            r["name"]
            for r in migrated.connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
            ).fetchall()
        }
        self.assertIn("idx_users_email_nocase", indexes)

        # Lookups ignore case and whitespace, and a second spelling is refused
        # even when written around the store helper.
        self.assertIsNotNone(migrated.get_user_by_email("  LEGACY.MIXED@LOCAL  "))
        with self.assertRaises(ValueError) as duplicate:
            migrated.create_user(
                email="LEGACY.mixed@local", password="pw", name="Dup"
            )
        self.assertIn("legacy.mixed@local", str(duplicate.exception))
        with self.assertRaises(sqlite3.IntegrityError):
            self._insert_legacy_user(migrated, "LEGACY.MIXED@LOCAL")
        migrated.close()

    def test_conflicting_casings_abort_the_migration_without_changes(self):
        store = AuthStore(self.path)
        store.connection.execute("DROP INDEX idx_users_email_nocase")
        self._insert_legacy_user(store, "Legacy.Mixed@Local")
        self._insert_legacy_user(store, "legacy.mixed@local")
        store.close()

        with self.assertRaises(ValueError) as raised:
            AuthStore(self.path)
        message = str(raised.exception)
        self.assertIn("legacy.mixed@local", message)
        self.assertIn("ids 1 and 2", message)

        # Nothing was rewritten or indexed: the operator resolves the duplicate.
        connection = sqlite3.connect(self.path)
        emails = sorted(row[0] for row in connection.execute("SELECT email FROM users"))
        indexes = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
            )
        }
        connection.close()
        self.assertEqual(emails, ["Legacy.Mixed@Local", "legacy.mixed@local"])
        self.assertNotIn("idx_users_email_nocase", indexes)


class ExpiredRowGarbageCollectionTest(unittest.TestCase):
    """Opening the auth file sweeps expired rows and keeps live ones."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = str(Path(self.tmp.name) / "auth.sqlite3")

    def _expire(self, store, table, row_id):
        store.connection.execute(
            f"UPDATE {table} SET expires_at = ? WHERE id = ?",
            ("2020-01-01T00:00:00Z", row_id),
        )
        store.connection.commit()

    def test_expired_auth_rows_are_purged_and_live_rows_kept(self):
        store = AuthStore(self.path)
        user = store.create_user(
            email="gc@local", password="pw", name="GC", role="viewer"
        )
        live_session = store.create_session(user["id"])
        stale_session = store.create_session(user["id"])
        self._expire(store, "sessions", stale_session["id"])

        live_invite = store.create_invitation(
            email="live@local",
            name="Live",
            role="viewer",
            company_id=1,
            created_by=user["id"],
        )
        stale_invite = store.create_invitation(
            email="stale@local",
            name="Stale",
            role="viewer",
            company_id=1,
            created_by=user["id"],
        )
        self._expire(store, "invitations", stale_invite["id"])

        # Each account has one pending reset, so two accounts give one stale and
        # one live row.
        stale_user = store.create_user(
            email="gc-reset@local", password="pw", name="GCR", role="viewer"
        )
        stale_reset = store.request_password_reset(
            user_id=stale_user["id"], created_by=user["id"]
        )
        self._expire(store, "password_resets", stale_reset["id"])
        live_reset = store.request_password_reset(
            user_id=user["id"], created_by=user["id"]
        )
        store.close()

        reopened = AuthStore(self.path)
        # Live rows survive and stay usable...
        self.assertIsNotNone(reopened.get_session_by_token(live_session["token"]))
        self.assertEqual(
            {row["id"] for row in reopened.connection.execute("SELECT id FROM invitations")},
            {live_invite["id"]},
        )
        self.assertEqual(
            {row["id"] for row in reopened.connection.execute("SELECT id FROM password_resets")},
            {live_reset["id"]},
        )
        # ...and the expired ones are gone.
        self.assertIsNone(reopened.get_session(stale_session["id"]))
        self.assertIsNone(reopened.get_invitation(stale_invite["id"]))
        self.assertIsNone(reopened.get_password_reset(stale_reset["id"]))
        # A second open is idempotent.
        reopened.close()
        AuthStore(self.path).close()


if __name__ == "__main__":
    unittest.main()
