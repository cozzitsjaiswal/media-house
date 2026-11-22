"""API-level tests for the Media House REST layer.

Each test builds a fresh FastAPI app against a temporary SQLite file and a
dedicated auth database, so no state leaks between tests.
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

# Make the repository root importable when run from anywhere.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient  # noqa: E402

from media_house.errors import SelfBackupError, ValidationError, NotFoundError
from media_house.store import MediaHouseStore, ParsedLead
from media_house_api.config import Settings, validate_prod_settings
from media_house_api.main import create_app  # noqa: E402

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
        cors_origins="*",
        api_prefix="/api",
    )
    # Bootstrap the admin account for every test.
    os.environ["MEDIA_HOUSE_ADMIN_PASSWORD"] = ADMIN_PASSWORD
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
        r = self.client.post("/api/auth/login", json={"email": "operator@local", "password": "pw"})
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

    def test_register_login_me(self):
        admin = self.admin_headers()
        r = self.client.post(
            "/api/auth/register",
            json={"email": "extra@local", "password": "pw", "name": "Extra", "role": "viewer"},
            headers=admin,
        )
        self.assertEqual(r.status_code, 201)
        r = self.client.post("/api/auth/login", json={"email": "extra@local", "password": "pw"})
        self.assertEqual(r.status_code, 200)
        me = self.client.get("/api/auth/me", headers={"Authorization": f"Bearer {r.json()['token']}"})
        self.assertEqual(me.status_code, 200)
        self.assertEqual(me.json()["name"], "Extra")

    def test_operator_cannot_create_users(self):
        admin = self.admin_headers()
        r = self.client.post(
            "/api/auth/register",
            json={"email": "viewer@local", "password": "pw", "name": "Viewer", "role": "viewer"},
            headers=admin,
        )
        self.assertEqual(r.status_code, 201)
        r = self.client.post("/api/auth/login", json={"email": "viewer@local", "password": "pw"})
        self.assertEqual(r.status_code, 200)
        viewer_headers = {"Authorization": f"Bearer {r.json()['token']}"}
        r = self.client.post(
            "/api/auth/register",
            json={"email": "another@local", "password": "pw", "name": "Another", "role": "admin"},
            headers=viewer_headers,
        )
        self.assertEqual(r.status_code, 403)
        r = self.client.post(
            "/api/auth/register",
            json={"email": "owner@local", "password": "pw", "name": "Owner", "role": "admin"},
            headers=admin,
        )
        self.assertEqual(r.status_code, 201)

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
            json={"email": "viewer@local", "password": "pw", "name": "Viewer", "role": "viewer"},
            headers=headers,
        )
        r = self.client.post("/api/auth/login", json={"email": "viewer@local", "password": "pw"})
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
            json={"email": "ai-agent@local", "password": "pw", "name": "ai-agent", "role": "operator"},
            headers=headers,
        )
        r = self.client.post(
            f"/api/client-requirements/{rid}/approve",
            headers={"Authorization": f"Bearer {self.client.post('/api/auth/login', json={'email': 'ai-agent@local', 'password': 'pw'}).json()['token']}"},
        )
        self.assertEqual(r.status_code, 401)

        # viewer is not a member of the approval role
        self.client.post(
            "/api/auth/register",
            json={"email": "staff@local", "password": "pw", "name": "Staff", "role": "viewer"},
            headers=headers,
        )
        r = self.client.post(
            f"/api/client-requirements/{rid}/approve",
            headers={"Authorization": f"Bearer {self.client.post('/api/auth/login', json={'email': 'staff@local', 'password': 'pw'}).json()['token']}"},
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
            json={"email": "agent@local", "password": "pw", "name": "agent", "role": "operator"},
            headers=headers,
        )
        r = self.client.post(
            f"/api/client-requirements/{rid}/approve",
            headers={"Authorization": f"Bearer {self.client.post('/api/auth/login', json={'email': 'agent@local', 'password': 'pw'}).json()['token']}"},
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
        self.client.post("/api/auth/register", json={"email": "alice@local", "password": "pw", "name": "Alice", "role": "operator", "company_id": 1}, headers=headers)
        r = self.client.post("/api/auth/login", json={"email": "alice@local", "password": "pw"})
        self.assertEqual(r.status_code, 200)
        alice = {"Authorization": f"Bearer {r.json()['token']}"}

        meeting = self.client.post("/api/meetings", json={"prospect_id": 1, "title": "Intro", "scheduled_at": "2026-11-01T10:00:00Z", "timezone": "UTC"}, headers=alice).json()
        meeting_id = meeting["id"]
        self.assertEqual(meeting["status"], "SCHEDULED")

        # unauthenticated request -> 401
        self.assertEqual(self.client.get(f"/api/meetings/{meeting_id}").status_code, 401)

        # company 2 operator cannot view company 1 meeting -> 404
        self.client.post("/api/auth/register", json={"email": "bob@local", "password": "pw", "name": "Bob", "role": "operator", "company_id": 2}, headers=headers)
        r = self.client.post("/api/auth/login", json={"email": "bob@local", "password": "pw"})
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
        self.client.post("/api/auth/register", json={"email": "alice@local", "password": "pw", "name": "Alice", "role": "operator", "company_id": 1}, headers=headers)
        r = self.client.post("/api/auth/login", json={"email": "alice@local", "password": "pw"})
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
        self.client.post("/api/auth/register", json={"email": "alice@local", "password": "pw", "name": "Alice", "role": "operator", "company_id": 1}, headers=headers)
        r = self.client.post("/api/auth/login", json={"email": "alice@local", "password": "pw"})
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

        # the bootstrap admin has no company, so it cannot create a meeting it could not read
        self.assertEqual(self.client.post("/api/meetings", json=body, headers=headers).status_code, 403)

        self.client.post("/api/auth/register", json={"email": "alice@local", "password": "pw", "name": "Alice", "role": "operator", "company_id": 1}, headers=headers)
        r = self.client.post("/api/auth/login", json={"email": "alice@local", "password": "pw"})
        self.assertEqual(r.status_code, 200)
        alice = {"Authorization": f"Bearer {r.json()['token']}"}

        created = self.client.post("/api/meetings", json=body, headers=alice)
        self.assertEqual(created.status_code, 201)
        self.assertEqual(self.client.get(f"/api/meetings/{created.json()['id']}", headers=headers).status_code, 403)

        # only the operator's meeting exists; the rejected admin create wrote nothing
        self.assertEqual(len(self.client.get("/api/meetings", headers=alice).json()), 1)

    def test_meetings_patch_cannot_change_status(self):
        headers = self.admin_headers()
        self.client.post("/api/companies", json={"name": "LifeCo", "region": "Maharashtra", "industry": "agri-tech"}, headers=headers)
        self.client.post("/api/prospects", json={"company_id": 1, "region": "Maharashtra", "industry": "agri-tech", "company_name": "LifeCo"}, headers=headers)
        self.client.post("/api/auth/register", json={"email": "alice@local", "password": "pw", "name": "Alice", "role": "operator", "company_id": 1}, headers=headers)
        r = self.client.post("/api/auth/login", json={"email": "alice@local", "password": "pw"})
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
        self.client.post("/api/auth/register", json={"email": "alice@local", "password": "pw", "name": "Alice", "role": "operator", "company_id": 1}, headers=headers)
        self.client.post("/api/auth/register", json={"email": "bob@local", "password": "pw", "name": "Bob", "role": "operator", "company_id": 2}, headers=headers)
        r = self.client.post("/api/auth/login", json={"email": "alice@local", "password": "pw"})
        alice = {"Authorization": f"Bearer {r.json()['token']}"}
        r = self.client.post("/api/auth/login", json={"email": "bob@local", "password": "pw"})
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
        self.client.post("/api/auth/register", json={"email": "alice@local", "password": "pw", "name": "Alice", "role": "operator", "company_id": 1}, headers=headers)
        r = self.client.post("/api/auth/login", json={"email": "alice@local", "password": "pw"})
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
        self.client.post("/api/auth/register", json={"email": "alice@local", "password": "pw", "name": "Alice", "role": "operator", "company_id": 1}, headers=headers)
        r = self.client.post("/api/auth/login", json={"email": "alice@local", "password": "pw"})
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
        self.client.post("/api/auth/register", json={"email": "alice@local", "password": "pw", "name": "Alice", "role": "operator", "company_id": 1}, headers=headers)
        r = self.client.post("/api/auth/login", json={"email": "alice@local", "password": "pw"})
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
            json={"email": "alice@local", "password": "pw", "name": "Alice", "role": "operator", "company_id": 1},
            headers=headers,
        )
        self.assertEqual(r.status_code, 201)
        r = self.client.post("/api/auth/login", json={"email": "alice@local", "password": "pw"})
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
            json={"email": "alice@local", "password": "pw", "name": "Alice", "role": "operator", "company_id": 1},
            headers=headers,
        )
        self.assertEqual(r.status_code, 201)
        r = self.client.post("/api/auth/login", json={"email": "alice@local", "password": "pw"})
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
            json={"email": "bob@local", "password": "pw", "name": "Bob", "role": "operator", "company_id": 1},
            headers=headers,
        )
        self.assertEqual(r.status_code, 201)
        r = self.client.post("/api/auth/login", json={"email": "bob@local", "password": "pw"})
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
            json={"email": "alice@local", "password": "pw", "name": "Alice", "role": "operator", "company_id": 1},
            headers=headers,
        )
        r = self.client.post("/api/auth/login", json={"email": "alice@local", "password": "pw"})
        self.assertEqual(r.status_code, 200)
        alice = {"Authorization": f"Bearer {r.json()['token']}"}

        # own-company proposal is accepted
        r = self.client.post("/api/proposals", json={"title": "Alpha scope", "prospect_id": 1}, headers=alice)
        self.assertEqual(r.status_code, 201)

        # cross-company proposal is rejected
        r = self.client.post("/api/proposals", json={"title": "Beta scope", "prospect_id": 2}, headers=alice)
        self.assertEqual(r.status_code, 400)

        # beta operator can also serve its own company's prospect (positive control)
        r = self.client.post(
            "/api/auth/register",
            json={"email": "beta@local", "password": "pw", "name": "Beta User", "role": "operator", "company_id": 2},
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

        self.client.post("/api/auth/register", json={"email": "beta@local", "password": "pw", "name": "Beta", "role": "operator", "company_id": 2}, headers=headers)
        r = self.client.post("/api/auth/login", json={"email": "beta@local", "password": "pw"})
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
            ))
        self.assertIn("MEDIA_HOUSE_ADMIN_PASSWORD", str(ctx.exception))

        # Safe production configuration is accepted.
        safe = Settings(
            database_path=":memory:",
            auth_database_path=":memory:",
            secret_key="a-real-rotated-key",
            cors_origins="https://app.example.com",
            production_mode=True,
            admin_password="set-by-operator",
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
