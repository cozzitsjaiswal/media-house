"""Tests for Phase 3 delivery adapters, dispatch jobs and signed webhooks."""

from __future__ import annotations

import hashlib
import hmac
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_api import ADMIN_EMAIL, ADMIN_PASSWORD  # noqa: E402

from media_house.errors import ValidationError  # noqa: E402
from media_house.store import MediaHouseStore  # noqa: E402
from media_house.timeutil import utc_now  # noqa: E402
from media_house_api.adapters.outreach import (  # noqa: E402
    AdapterError,
    DeliveryRequest,
    DryRunOutreachAdapter,
    SmtpEmailAdapter,
    WebhookChannelAdapter,
    build_adapter,
)
from media_house_api.config import Settings  # noqa: E402
from media_house_api.handlers import send_approved_outreach  # noqa: E402
from media_house_api.jobs import JobStore  # noqa: E402
from media_house_api.main import create_app  # noqa: E402
from media_house_api.worker import JobContext, run_once  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

OUTREACH_SECRET = "outreach-test-secret"
PAYMENT_SECRET = "payment-test-secret"


def sign(secret: str, body: bytes) -> str:
    return hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


def build_app(settings: Settings) -> TestClient:
    return TestClient(create_app(settings))


class StoreFixture(unittest.TestCase):
    """A CRM store with one company, prospect, draft and destination."""

    channel = "email"
    permission = "granted"
    opt_out = 0
    destination_email = "owner@example.com"
    destination_phone = "+919812345678"

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.store = MediaHouseStore(self.directory / "crm.sqlite3")
        self.addCleanup(self.store.close)
        self.company = self.store.create_company(
            name="Fixture Co", region="Pune", industry="restaurant"
        )
        self.prospect = self.store.create_prospect(
            lead=self.lead(), company_id=self.company["id"]
        )
        self.draft = self.store.create_outreach_draft(
            self.prospect["id"],
            channel=self.channel,
            content="Hello from Media House.",
            subject="Introduction",
            created_by="operator",
        )
        self.draft = self.store.approve_draft(self.draft["id"], human_actor="operator")

    def lead(self):
        from media_house.store import ParsedLead

        return ParsedLead(
            company_name="Fixture Co",
            website=None,
            normalized_domain=None,
            region="Pune",
            industry="restaurant",
            source_url="https://example.com/source",
            source_checked_at=utc_now(),
            verified_status="verified",
            contact_name="Manager",
            contact_role="owner",
            contact_channel=self.channel,
            channel_permission_status=self.permission,
            fit_reason="known need",
            fit_confidence=0.9,
            lead_status="new",
            last_contact_at=None,
            next_action=None,
            next_action_due=None,
            opt_out=self.opt_out,
            notes="",
            contact_email=self.destination_email,
            contact_phone=self.destination_phone,
        )


class AdapterSelectionTest(unittest.TestCase):
    def test_default_and_explicit_dry_run_never_contact_networks(self):
        adapter = build_adapter(mode="", channel="email")
        self.assertIsInstance(adapter, DryRunOutreachAdapter)
        self.assertIsInstance(build_adapter(mode="dry_run", channel="whatsapp"), DryRunOutreachAdapter)
        result = adapter.send(
            DeliveryRequest(
                draft_id=1,
                prospect_id=1,
                channel="email",
                destination="owner@example.com",
                subject="Hi",
                body="Body",
            )
        )
        self.assertEqual(result.status, "dry_run")
        self.assertFalse(result.error)

    def test_live_mode_requires_configuration(self):
        with self.assertRaises(AdapterError):
            build_adapter(mode="live", channel="email")
        with self.assertRaises(AdapterError):
            build_adapter(mode="live", channel="whatsapp")
        email = build_adapter(
            mode="live",
            channel="email",
            smtp_host="smtp.example.com",
            smtp_from="hi@example.com",
        )
        self.assertIsInstance(email, SmtpEmailAdapter)
        webhook = build_adapter(
            mode="live",
            channel="whatsapp",
            webhook_url="https://provider.example/hook",
            webhook_secret="shared",
        )
        self.assertIsInstance(webhook, WebhookChannelAdapter)

    def test_unknown_mode_is_rejected(self):
        with self.assertRaises(AdapterError):
            build_adapter(mode="sending", channel="email")


class SmtpAdapterTest(unittest.TestCase):
    def test_send_builds_one_message_without_network(self):
        smtp = mock.MagicMock()
        smtp.__enter__.return_value = smtp
        factory = mock.MagicMock(return_value=smtp)
        adapter = SmtpEmailAdapter(
            host="smtp.example.com",
            port=587,
            username="user",
            password="secret",
            from_address="hi@example.com",
            smtp_factory=factory,
        )
        request = DeliveryRequest(
            draft_id=7,
            prospect_id=3,
            channel="email",
            destination="owner@example.com",
            subject="Hello",
            body="Plain body",
        )
        result = adapter.send(request)
        self.assertEqual(result.status, "sent")
        self.assertEqual(result.provider, "smtp")
        factory.assert_called_once_with("smtp.example.com", 587, timeout=15)
        smtp.starttls.assert_called_once()
        smtp.login.assert_called_once_with("user", "secret")
        message = smtp.send_message.call_args.args[0]
        self.assertEqual(message["To"], "owner@example.com")
        self.assertEqual(message["From"], "hi@example.com")
        self.assertEqual(message["Subject"], "Hello")
        self.assertIn("Plain body", message.get_content())

    def test_smtp_failure_is_reported_not_raised(self):
        factory = mock.MagicMock(side_effect=OSError("connection refused"))
        adapter = SmtpEmailAdapter(
            host="smtp.example.com", from_address="hi@example.com", smtp_factory=factory
        )
        result = adapter.send(
            DeliveryRequest(
                draft_id=1,
                prospect_id=1,
                channel="email",
                destination="owner@example.com",
                subject="",
                body="Body",
            )
        )
        self.assertEqual(result.status, "failed")
        self.assertIn("connection refused", result.error)


class WebhookAdapterTest(unittest.TestCase):
    def test_payload_is_signed_with_the_shared_secret(self):
        response = mock.MagicMock()
        response.__enter__.return_value = response
        response.read.return_value = b'{"message_id": "wamid.1"}'
        response.status = 200
        opener = mock.MagicMock(return_value=response)
        adapter = WebhookChannelAdapter(
            url="https://provider.example/hook", secret="shared", opener=opener
        )
        result = adapter.send(
            DeliveryRequest(
                draft_id=2,
                prospect_id=4,
                channel="whatsapp",
                destination="+919812345678",
                subject="",
                body="Hi there",
            )
        )
        self.assertEqual(result.status, "sent")
        self.assertEqual(result.provider_message_id, "wamid.1")
        http_request = opener.call_args.args[0]
        body = http_request.data
        self.assertEqual(
            http_request.get_header("X-media-house-signature"), adapter.sign(body)
        )
        self.assertEqual(json.loads(body)["destination"], "+919812345678")


class DispatchHandlerTest(StoreFixture):
    def settings(self, **overrides):
        base = {
            "database_path": str(self.directory / "crm.sqlite3"),
            "auth_database_path": str(self.directory / "auth.sqlite3"),
            "outreach_mode": "dry_run",
        }
        base.update(overrides)
        return Settings(**base)

    def test_default_dry_run_records_a_dry_run_delivery(self):
        output = send_approved_outreach(
            {"draft_id": self.draft["id"]},
            store=self.store,
            company_id=self.company["id"],
            settings=self.settings(),
        )
        self.assertEqual(output["status"], "dry_run")
        self.assertFalse(output["send_performed"])
        delivery = self.store.list_deliveries(draft_id=self.draft["id"])[-1]
        self.assertEqual(delivery["status"], "dry_run")
        self.assertEqual(delivery["provider"], "dry_run")
        self.assertEqual(delivery["company_id"], self.company["id"])

    def test_live_email_sends_once_and_never_twice(self):
        smtp = mock.MagicMock()
        smtp.__enter__.return_value = smtp
        factory = mock.MagicMock(return_value=smtp)
        request = mock.MagicMock(side_effect=lambda **kwargs: SmtpEmailAdapter(
            host=kwargs["smtp_host"], from_address=kwargs["smtp_from"], smtp_factory=factory
        ))
        settings = self.settings(
            outreach_mode="live", smtp_host="smtp.example.com", smtp_from="hi@example.com"
        )
        first = send_approved_outreach(
            {"draft_id": self.draft["id"]},
            store=self.store,
            company_id=self.company["id"],
            settings=settings,
            adapter_factory=request,
        )
        self.assertEqual(first["status"], "sent")
        self.assertTrue(first["send_performed"])
        self.assertEqual(smtp.send_message.call_count, 1)
        delivery = self.store.list_deliveries(draft_id=self.draft["id"])[-1]
        self.assertEqual(delivery["status"], "sent")
        self.assertIsNotNone(delivery["sent_at"])

        second = send_approved_outreach(
            {"draft_id": self.draft["id"]},
            store=self.store,
            company_id=self.company["id"],
            settings=settings,
            adapter_factory=request,
        )
        self.assertTrue(second["already_handled"])
        self.assertFalse(second["send_performed"])
        self.assertEqual(smtp.send_message.call_count, 1)

    def test_live_mode_without_configuration_fails_without_sending(self):
        with self.assertRaisesRegex(ValidationError, "adapter is not configured"):
            send_approved_outreach(
                {"draft_id": self.draft["id"]},
                store=self.store,
                company_id=self.company["id"],
                settings=self.settings(outreach_mode="live"),
            )
        delivery = self.store.list_deliveries(draft_id=self.draft["id"])[-1]
        self.assertEqual(delivery["status"], "failed")
        self.assertIn("adapter is not configured", delivery["error"])

    def test_adapter_send_error_is_failed_and_retryable(self):
        adapter = mock.MagicMock()
        adapter.name = "broken"
        adapter.send.side_effect = AdapterError("provider unavailable")
        with self.assertRaisesRegex(ValidationError, "outreach delivery failed"):
            send_approved_outreach(
                {"draft_id": self.draft["id"]},
                store=self.store,
                company_id=self.company["id"],
                settings=self.settings(),
                adapter_factory=lambda **kwargs: adapter,
            )
        delivery = self.store.list_deliveries(draft_id=self.draft["id"])[-1]
        self.assertEqual(delivery["status"], "failed")
        self.assertEqual(delivery["provider"], "broken")
        self.assertIn("provider unavailable", delivery["error"])

    def test_presend_recheck_blocks_withdrawn_permission(self):
        self.store.update_prospect(
            self.prospect["id"], {"channel_permission_status": "withdrawn"}
        )
        output = send_approved_outreach(
            {"draft_id": self.draft["id"]},
            store=self.store,
            company_id=self.company["id"],
            settings=self.settings(outreach_mode="live", smtp_host="h", smtp_from="f@e.com"),
        )
        self.assertEqual(output["status"], "blocked")
        self.assertIn("permission", output["reason"])
        self.assertEqual(self.store.list_deliveries(draft_id=self.draft["id"])[-1]["status"], "blocked")

    def test_presend_recheck_blocks_opt_out(self):
        self.store.update_prospect(self.prospect["id"], {"opt_out": 1})
        output = send_approved_outreach(
            {"draft_id": self.draft["id"]},
            store=self.store,
            company_id=self.company["id"],
            settings=self.settings(),
        )
        self.assertEqual(output["status"], "blocked")
        self.assertIn("opted out", output["reason"])

    def test_missing_destination_blocks_delivery(self):
        self.store.update_prospect(self.prospect["id"], {"contact_email": ""})
        output = send_approved_outreach(
            {"draft_id": self.draft["id"]},
            store=self.store,
            company_id=self.company["id"],
            settings=self.settings(),
        )
        self.assertEqual(output["status"], "blocked")
        self.assertIn("destination", output["reason"])

    def test_unapproved_draft_is_refused(self):
        unapproved = self.store.create_outreach_draft(
            self.prospect["id"],
            channel="email",
            content="Second draft",
            created_by="operator",
        )
        with self.assertRaises(ValidationError):
            send_approved_outreach(
                {"draft_id": unapproved["id"]},
                store=self.store,
                company_id=self.company["id"],
                settings=self.settings(),
            )
        self.assertEqual(self.store.list_deliveries(draft_id=unapproved["id"]), [])

    def test_foreign_company_cannot_send_the_draft(self):
        with self.assertRaises(Exception):
            send_approved_outreach(
                {"draft_id": self.draft["id"]},
                store=self.store,
                company_id=self.company["id"] + 100,
                settings=self.settings(),
            )


class WorkerDispatchTest(StoreFixture):
    def test_worker_runs_the_send_job(self):
        jobs = JobStore(self.directory / "jobs.sqlite3")
        self.addCleanup(jobs.close)
        jobs.create_job(
            company_id=self.company["id"],
            job_type="send_approved_outreach",
            payload={"draft_id": self.draft["id"]},
            idempotency_key=f"send:{self.draft['id']}",
        )
        context = JobContext(
            jobs=jobs,
            store=self.store,
            auth=mock.MagicMock(),
            login_email_throttle=mock.MagicMock(),
            login_ip_throttle=mock.MagicMock(),
            settings=Settings(
                database_path=str(self.directory / "crm.sqlite3"),
                auth_database_path=str(self.directory / "auth.sqlite3"),
            ),
        )
        finished = run_once(context, worker_id="test-worker")
        self.assertEqual(finished["status"], "succeeded")
        self.assertEqual(finished["result"]["status"], "dry_run")
        self.assertEqual(self.store.list_deliveries(draft_id=self.draft["id"])[-1]["status"], "dry_run")


class WebhookApiTest(StoreFixture):
    def setUp(self):
        super().setUp()
        self.settings = Settings(
            database_path=str(self.directory / "crm.sqlite3"),
            auth_database_path=str(self.directory / "auth.sqlite3"),
            jobs_database_path=str(self.directory / "jobs.sqlite3"),
            admin_password=ADMIN_PASSWORD,
            webhook_secret=OUTREACH_SECRET,
            payment_webhook_secret=PAYMENT_SECRET,
        )
        self.client = build_app(self.settings)
        self.addCleanup(self.client.close)
        self.jobs = self.client.app.state.jobs
        self.admin = self.client.post(
            "/api/auth/login", json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD}
        ).json()

    def post_outreach(self, payload, *, secret=OUTREACH_SECRET, header="X-Media-House-Signature"):
        body = json.dumps(payload).encode("utf-8")
        headers = {header: sign(secret, body)} if secret is not None else {}
        return self.client.post("/api/webhooks/outreach", content=body, headers=headers)

    def post_payment(self, payload, *, secret=PAYMENT_SECRET):
        body = json.dumps(payload).encode("utf-8")
        headers = {"X-Media-House-Payment-Signature": sign(secret, body)} if secret is not None else {}
        return self.client.post("/api/webhooks/payments", content=body, headers=headers)

    def test_signature_is_required_and_verified(self):
        payload = {
            "event_id": "evt-1",
            "event": "opt_out",
            "prospect_id": self.prospect["id"],
        }
        self.assertEqual(self.post_outreach(payload, secret=None).status_code, 401)
        self.assertEqual(self.post_outreach(payload, secret="wrong").status_code, 401)
        self.assertEqual(self.post_outreach(payload).status_code, 200)

    def test_missing_secret_fails_closed(self):
        unconfigured = Settings(
            database_path=str(self.directory / "crm.sqlite3"),
            auth_database_path=str(self.directory / "auth.sqlite3"),
            jobs_database_path=str(self.directory / "jobs.sqlite3"),
        )
        unconfigured_client = build_app(unconfigured)
        self.addCleanup(unconfigured_client.close)
        body = json.dumps({"event_id": "evt-1", "event": "opt_out"}).encode("utf-8")
        response = unconfigured_client.post(
            "/api/webhooks/outreach",
            content=body,
            headers={"X-Media-House-Signature": sign("anything", body)},
        )
        self.assertEqual(response.status_code, 503)
        response = unconfigured_client.post("/api/webhooks/payments", content=body)
        self.assertEqual(response.status_code, 503)

    def test_opt_out_updates_prospect_cancels_jobs_and_is_idempotent(self):
        headers = {"Authorization": f"Bearer {self.admin['token']}"}
        approved = self.client.get(
            f"/api/outreach-drafts/{self.draft['id']}", headers=headers
        )
        self.assertEqual(approved.status_code, 200)
        dispatch = self.client.post(
            f"/api/outreach-drafts/{self.draft['id']}/dispatch", headers=headers
        )
        self.assertEqual(dispatch.status_code, 202, dispatch.text)
        queued = dispatch.json()["job"]
        self.assertEqual(queued["status"], "queued")

        payload = {
            "event_id": "opt-out-1",
            "event": "opt_out",
            "prospect_id": self.prospect["id"],
        }
        first = self.post_outreach(payload)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(first.json()["cancelled_jobs"], 1)
        self.assertEqual(self.jobs.get_job(queued["id"])["status"], "cancelled")
        prospect = self.store.get_prospect(self.prospect["id"])
        self.assertTrue(prospect["opt_out"])
        self.assertEqual(prospect["channel_permission_status"], "withdrawn")
        self.assertEqual(prospect["lead_status"], "opted_out")
        audit = self.store.list_audit_events(action="outreach_opt_out")
        self.assertEqual(len(audit), 1)

        repeated = self.post_outreach(payload)
        self.assertEqual(repeated.json()["status"], "duplicate")
        self.assertEqual(len(self.store.list_audit_events(action="outreach_opt_out")), 1)

    def test_bounce_and_reply_apply_once(self):
        send_approved_outreach(
            {"draft_id": self.draft["id"]},
            store=self.store,
            company_id=self.company["id"],
        )
        bounce = {
            "event_id": "bounce-1",
            "event": "bounce",
            "draft_id": self.draft["id"],
            "reason": "mailbox does not exist",
        }
        first = self.post_outreach(bounce)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(first.json()["delivery_status"], "bounced")
        self.assertEqual(self.post_outreach(bounce).json()["status"], "duplicate")
        self.assertEqual(self.store.list_deliveries(draft_id=self.draft["id"])[-1]["status"], "bounced")
        self.assertEqual(
            len(self.store.list_audit_events(action="outreach_bounced")), 1
        )

        reply = {"event_id": "reply-1", "event": "reply", "draft_id": self.draft["id"]}
        self.assertEqual(self.post_outreach(reply).json()["status"], "applied")
        self.assertEqual(self.store.list_deliveries(draft_id=self.draft["id"])[-1]["status"], "delivered")
        self.assertEqual(self.store.get_prospect(self.prospect["id"])["lead_status"], "replied")

    def test_payment_webhook_verifies_amount_and_is_idempotent(self):
        proposal = self.store.create_proposal(
            self.prospect["id"], "SOW", "{}", created_by="operator"
        )
        invoice = self.store.create_invoice(proposal["id"], 5000, created_by="operator")
        payload = {
            "event_id": "pay-1",
            "event": "payment_confirmed",
            "invoice_id": invoice["id"],
            "amount": 5000,
            "currency": "INR",
            "utr": "UTR123456",
        }
        self.assertEqual(self.post_payment(payload, secret=None).status_code, 401)
        self.assertEqual(self.post_payment(payload, secret="wrong").status_code, 401)
        first = self.post_payment(payload)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(first.json()["status"], "paid")

        repeated = self.post_payment(payload)
        self.assertEqual(repeated.json()["status"], "duplicate")
        fresh_event_id = dict(payload, event_id="pay-2")
        self.assertEqual(self.post_payment(fresh_event_id).json()["status"], "already_paid")

        paid = self.store.get_invoice(invoice["id"])
        self.assertEqual(paid["status"], "PAID")
        self.assertEqual(paid["payment_reference"], "UTR123456")
        self.assertEqual(len(self.store.list_audit_events(action="payment_confirmed")), 1)

    def test_payment_webhook_rejects_amount_mismatch(self):
        proposal = self.store.create_proposal(
            self.prospect["id"], "SOW", "{}", created_by="operator"
        )
        invoice = self.store.create_invoice(proposal["id"], 5000, created_by="operator")
        response = self.post_payment(
            {
                "event_id": "pay-bad",
                "invoice_id": invoice["id"],
                "amount": 1,
                "utr": "UTR999",
            }
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.store.get_invoice(invoice["id"])["status"], "PENDING")

    def test_dispatch_requires_approval_and_is_tenant_scoped(self):
        unapproved = self.store.create_outreach_draft(
            self.prospect["id"], channel="email", content="Pending", created_by="operator"
        )
        headers = {"Authorization": f"Bearer {self.admin['token']}"}
        response = self.client.post(
            f"/api/outreach-drafts/{unapproved['id']}/dispatch", headers=headers
        )
        self.assertEqual(response.status_code, 400)
        response = self.client.post("/api/outreach-drafts/999999/dispatch", headers=headers)
        self.assertEqual(response.status_code, 404)


if __name__ == "__main__":
    unittest.main()
