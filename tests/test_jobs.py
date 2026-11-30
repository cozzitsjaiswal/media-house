"""Tests for the durable autonomous job engine and lead-to-draft pipeline."""

from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_api import ADMIN_EMAIL, ADMIN_PASSWORD, _app  # noqa: E402
from test_discovery import RETRIEVED_AT, config, fixture  # noqa: E402

from media_house.discovery import build_plan  # noqa: E402
from media_house.discovery.overpass import parse_overpass, save_result  # noqa: E402
from media_house.store import REQUIRED_COLUMNS, MediaHouseStore, _parse_row  # noqa: E402
from media_house.timeutil import utc_now  # noqa: E402
from media_house_api.handlers import discover_leads, prepare_outreach_drafts, prune_audit_logs  # noqa: E402
from media_house_api.jobs import JobStore  # noqa: E402
from media_house_api.worker import JobContext, run, run_once  # noqa: E402


def iso(offset_seconds: int) -> str:
    stamp = datetime.now(timezone.utc) + timedelta(seconds=offset_seconds)
    return stamp.isoformat(timespec="seconds").replace("+00:00", "Z")


class JobStoreTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = JobStore(Path(self.temp.name) / "jobs.sqlite3")
        self.addCleanup(self.store.close)

    def test_claim_success_retry_backoff_and_dead_letter(self):
        created = self.store.create_job(
            company_id=1, job_type="prune_audit_logs", payload={"before": iso(-100)}, max_attempts=2
        )
        claimed = self.store.claim_job(worker_id="worker-a")
        self.assertEqual(claimed["id"], created["id"])
        self.assertEqual(claimed["status"], "running")
        self.assertEqual(claimed["attempts"], 1)
        # A different worker cannot finish or claim the locked job.
        self.assertIsNone(self.store.succeed(created["id"], worker_id="worker-b", result={}))
        self.assertIsNone(self.store.claim_job(worker_id="worker-b"))
        first = self.store.fail(created["id"], worker_id="worker-a", error="network down")
        self.assertEqual(first["status"], "queued")
        self.assertGreater(first["run_after"], utc_now())
        self.assertIsNone(self.store.claim_job(worker_id="worker-b"))
        self.store.connection.execute(
            "UPDATE jobs SET run_after = ? WHERE id = ?", ("2000-01-01T00:00:00Z", created["id"])
        )
        second = self.store.claim_job(worker_id="worker-b")
        self.assertEqual(second["attempts"], 2)
        dead = self.store.fail(created["id"], worker_id="worker-b", error="still down")
        self.assertEqual(dead["status"], "dead_letter")
        self.assertEqual(dead["last_error"], "still down")
        self.assertIsNone(self.store.claim_job(worker_id="worker-c"))

    def test_idempotency_is_scoped_per_company(self):
        first = self.store.create_job(
            company_id=1, job_type="prune_audit_logs", payload={}, idempotency_key="nightly"
        )
        again = self.store.create_job(
            company_id=1, job_type="prune_audit_logs", payload={"other": True}, idempotency_key="nightly"
        )
        other = self.store.create_job(
            company_id=2, job_type="prune_audit_logs", payload={}, idempotency_key="nightly"
        )
        self.assertEqual(first["id"], again["id"])
        self.assertNotEqual(first["id"], other["id"])

    def test_install_wide_idempotency_is_enforced(self):
        first = self.store.create_job(
            company_id=None, job_type="prune_audit_logs", payload={}, idempotency_key="global-nightly"
        )
        duplicate = self.store.create_job(
            company_id=None, job_type="prune_audit_logs", payload={}, idempotency_key="global-nightly"
        )
        other = self.store.create_job(
            company_id=None, job_type="prune_audit_logs", payload={}, idempotency_key="other-nightly"
        )
        self.assertEqual(first["id"], duplicate["id"])
        self.assertNotEqual(first["id"], other["id"])
        self.assertEqual(first["company_id"], None)
        self.assertEqual(len(self.store.list_jobs(company_id=None, limit=10)), 2)

    def test_stale_running_job_is_recovered_and_retried(self):
        self.store.close()
        self.store = JobStore(Path(self.temp.name) / "jobs.sqlite3", stale_seconds=1)
        job = self.store.create_job(company_id=1, job_type="discover_leads")
        self.store.claim_job(worker_id="crashed")
        self.store.connection.execute(
            "UPDATE jobs SET locked_at = ? WHERE id = ?", ("2000-01-01T00:00:00Z", job["id"])
        )
        self.assertEqual(self.store.recover_stale_locks(), 1)
        recovered = self.store.get_job(job["id"], company_id=1)
        self.assertEqual(recovered["status"], "queued")
        self.assertIsNone(recovered["locked_by"])
        reclaimed = self.store.claim_job(worker_id="new-worker")
        self.assertEqual(reclaimed["id"], job["id"])

    def test_retry_and_cancel_are_tenant_scoped(self):
        job = self.store.create_job(company_id=1, job_type="prune_audit_logs")
        self.store.connection.execute(
            "UPDATE jobs SET status = 'dead_letter' WHERE id = ?", (job["id"],)
        )
        self.assertIsNone(self.store.retry(job["id"], company_id=2))
        retried = self.store.retry(job["id"], company_id=1)
        self.assertEqual(retried["status"], "queued")
        self.assertEqual(retried["attempts"], 0)
        self.assertEqual(self.store.cancel(job["id"], company_id=2), None)
        self.assertEqual(self.store.cancel(job["id"], company_id=1)["status"], "cancelled")


class JobsApiTest(unittest.TestCase):
    def setUp(self):
        self.client, self.tmp = _app()
        self.addCleanup(self.tmp.cleanup)
        response = self.client.post(
            "/api/auth/login", json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD}
        )
        self.headers = {"Authorization": f"Bearer {response.json()['token']}"}
        # Two companies: one belongs to a scoped operator, the other is foreign.
        self.own = self.client.post(
            "/api/companies", headers=self.headers, json={"name": "Own", "region": "Pune", "industry": "service"}
        ).json()["id"]
        self.foreign = self.client.post(
            "/api/companies", headers=self.headers, json={"name": "Foreign", "region": "Pune", "industry": "service"}
        ).json()["id"]
        created = self.client.post(
            "/api/auth/register",
            headers=self.headers,
            json={"email": "operator-jobs@local", "password": "correct-horse", "name": "operator-jobs", "role": "operator", "company_id": self.own},
        )
        self.assertEqual(created.status_code, 201, created.text)
        login = self.client.post(
            "/api/auth/login", json={"email": "operator-jobs@local", "password": "correct-horse"}
        )
        self.scoped = {"Authorization": f"Bearer {login.json()['token']}"}
        self.admin_job = self.client.post(
            "/api/jobs", headers=self.headers, json={"job_type": "prune_audit_logs", "payload": {"before": iso(-10)}}
        ).json()

    def create_scoped(self, **overrides):
        body = {"job_type": "prune_audit_logs", "payload": {"before": iso(-10)}, **overrides}
        response = self.client.post("/api/jobs", headers=self.scoped, json=body)
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()

    def test_create_paginate_get_identical_404s_retry_and_cancel(self):
        first = self.create_scoped(idempotency_key="same")
        duplicate = self.create_scoped(idempotency_key="same", payload={"before": iso(-20)})
        self.assertEqual(first["id"], duplicate["id"])
        for index in range(3):
            self.create_scoped(idempotency_key=f"job-{index}")
        page = self.client.get("/api/jobs?limit=2", headers=self.scoped).json()
        self.assertEqual(len(page["items"]), 2)
        self.assertTrue(page["has_more"])
        second_page = self.client.get(
            f"/api/jobs?limit=2&after={page['next_cursor']}", headers=self.scoped
        ).json()
        self.assertTrue(all(row["company_id"] == self.own for row in page["items"] + second_page["items"]))
        self.assertNotIn(self.admin_job["id"], [row["id"] for row in page["items"] + second_page["items"]])
        missing = self.client.get("/api/jobs/999999", headers=self.scoped)
        foreign_get = self.client.get(f"/api/jobs/{self.admin_job['id']}", headers=self.scoped)
        self.assertEqual(missing.status_code, foreign_get.status_code)
        self.assertEqual(missing.json(), foreign_get.json())
        job = self.create_scoped()
        self.client.app.state.jobs.connection.execute(
            "UPDATE jobs SET status = 'dead_letter' WHERE id = ?", (job["id"],)
        )
        retried = self.client.post(f"/api/jobs/{job['id']}/retry", headers=self.scoped)
        self.assertEqual(retried.status_code, 200, retried.text)
        self.assertEqual(retried.json()["status"], "queued")
        cancelled = self.client.post(f"/api/jobs/{job['id']}/cancel", headers=self.scoped)
        self.assertEqual(cancelled.json()["status"], "cancelled")
        self.assertEqual(self.client.post(f"/api/jobs/{self.admin_job['id']}/cancel", headers=self.scoped).status_code, 404)


class HandlerTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.database = self.directory / "media.sqlite3"
        self.store = MediaHouseStore(self.database)

    def test_discover_leads_imports_and_deduplicates_without_sending(self):
        plan = build_plan(config(self.directory))
        result = parse_overpass(fixture(), plan, retrieved_at=RETRIEVED_AT)
        file_path = self.directory / "result.json"
        save_result(file_path, result)
        payload = {"result_file": str(file_path)}
        first = discover_leads(payload, store=self.store)
        self.assertFalse(first["send_performed"])
        self.assertGreater(first["new_leads"], 0)
        self.assertEqual(len(self.store.list_prospects()), first["new_leads"])
        second = discover_leads(payload, store=self.store)
        self.assertEqual(second["new_leads"], 0)
        self.assertEqual(len(self.store.list_prospects()), first["new_leads"])

    def test_discover_leads_uses_existing_network_adapter_once(self):
        plan = build_plan(config(self.directory))
        result = parse_overpass(fixture(), plan, retrieved_at=RETRIEVED_AT)
        summary = {
            "counts": {"discovered": result.counts["discovered"], "new_leads": 1, "duplicate_records": 0},
            "store_import": {"rows_read": 1},
        }
        payload = {"bbox": "1,2,1.1,2.1", "geography": "Synthetic district", "filters": ["amenity=restaurant", "shop=*"]}
        discoverer = mock.Mock(side_effect=lambda *_args, **_kwargs: result)
        with mock.patch("urllib.request.OpenerDirector.open", side_effect=AssertionError("live network forbidden")):
            with mock.patch("media_house_api.handlers.import_discovery", return_value=summary) as importer:
                output = discover_leads(payload, store=self.store, discoverer=discoverer)
        self.assertFalse(output["send_performed"])
        self.assertEqual(output["geography"], "Synthetic district")
        self.assertEqual(importer.call_args.kwargs["confirm_import"], True)
        self.assertEqual(importer.call_args.args[0].counts, result.counts)
        discoverer.assert_called_once()
        self.assertTrue(discoverer.call_args.kwargs["confirm_network"])

    def test_prepare_outreach_drafts_is_scoped_idempotent_and_stops_at_approval(self):
        self.store.create_company(name="Own", region="Pune", industry="service")
        self.store.import_csv(self.csv_path(), researcher="human")
        company_id = self.store.list_companies()[0]["id"]
        first = prepare_outreach_drafts({}, store=self.store, company_id=company_id)
        self.assertEqual(first["drafts_created"], 1)
        self.assertTrue(first["approval_required"])
        self.assertFalse(first["send_performed"])
        draft = self.store.list_drafts(company_id=company_id)[0]
        self.assertEqual(draft["status"], "PENDING_APPROVAL")
        self.assertFalse(draft["send_performed"])
        self.assertEqual(prepare_outreach_drafts({}, store=self.store, company_id=company_id)["drafts_created"], 0)
        self.assertEqual(prepare_outreach_drafts({}, store=self.store, company_id=company_id + 100)["drafts_created"], 0)

    def test_drafts_require_explicit_permission_and_known_channel(self):
        rows = []
        for index, (permission, channel, opt_out) in enumerate(
            [
                ("blocked", "email", "false"),
                ("withdrawn", "email", "false"),
                ("unknown", "email", "false"),
                ("granted", "unknown", "false"),
                ("granted", "email", "true"),
                ("not_required_confirmed", "whatsapp", "false"),
            ]
        ):
            row = {column: "" for column in REQUIRED_COLUMNS}
            row.update(
                {
                    "company_name": f"Own {index}",
                    "region": "Pune",
                    "industry": "restaurant",
                    "source_url": f"https://example.com/source-{index}",
                    "source_checked_at": utc_now(),
                    "verified_status": "verified",
                    "contact_name": "Manager",
                    "contact_role": "owner",
                    "contact_channel": channel,
                    "channel_permission_status": permission,
                    "fit_reason": "known need",
                    "fit_confidence": "0.8",
                    "lead_status": "new",
                    "next_action": "Human source verification",
                    "opt_out": opt_out,
                }
            )
            rows.append(_parse_row(row, row_number=index + 2))
        for lead in rows:
            with self.store._transaction():
                company_row_id, _ = self.store._upsert_company(lead)
                self.store._upsert_prospect(lead, company_row_id)
        output = prepare_outreach_drafts({}, store=self.store, company_id=None)
        self.assertEqual(output["drafts_created"], 1)
        self.assertEqual(
            output["skipped"],
            [{"prospect_id": index + 1, "reason": "permission_unknown_or_denied"} for index in range(5)],
        )
        self.assertEqual(self.store.list_drafts()[0]["send_performed"], False)

    def csv_path(self) -> Path:
        path = self.directory / "leads.csv"
        path.write_text(
            "company_name,website,region,industry,source_url,source_checked_at,verified_status,"
            "contact_name,contact_role,contact_channel,channel_permission_status,fit_reason,"
            "fit_confidence,lead_status,last_contact_at,next_action,next_action_due,opt_out,notes\n"
            f"Own,,Pune,restaurant,https://example.com/source,{utc_now()},verified,Manager,owner,email,"
            f"granted,known need,0.8,new,,Human source verification,,false,\n",
            encoding="utf-8",
        )
        return path


class WorkerTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.jobs = JobStore(self.directory / "jobs.sqlite3")
        self.addCleanup(self.jobs.close)
        self.context = JobContext(
            jobs=self.jobs,
            store=mock.Mock(),
            auth=mock.Mock(),
            login_email_throttle=mock.Mock(),
            login_ip_throttle=mock.Mock(),
        )

    def test_run_once_succeeds_fails_and_backoffs(self):
        job = self.jobs.create_job(company_id=1, job_type="prune_audit_logs", payload={"before": iso(-10)})
        self.context.execute = mock.Mock(side_effect=[RuntimeError("boom"), {"deleted": 1}])
        failed = run_once(self.context, worker_id="w1")
        self.assertEqual(failed["status"], "queued")
        self.assertEqual(failed["last_error"], "boom")
        self.jobs.connection.execute(
            "UPDATE jobs SET run_after = ? WHERE id = ?", ("2000-01-01T00:00:00Z", job["id"])
        )
        succeeded = run_once(self.context, worker_id="w1")
        self.assertEqual(succeeded["status"], "succeeded")
        self.assertEqual(succeeded["result"], {"deleted": 1})

    def test_run_stops_gracefully_and_preserves_a_claimed_job(self):
        self.jobs.create_job(company_id=1, job_type="prune_audit_logs", payload={"before": iso(-10)})
        self.context.execute = mock.Mock(return_value={"deleted": 0})
        self.assertEqual(run(self.context, poll_seconds=0.01, max_jobs=1), 1)
        rows = self.jobs.list_jobs(company_id=1, limit=10)
        self.assertEqual(rows[0]["status"], "succeeded")
        # A callable stop flag ends the loop without waiting for a job.
        self.assertEqual(run(self.context, poll_seconds=0.01, stop=lambda: True), 0)


class PruneAuditHandlerTest(unittest.TestCase):
    def test_calls_all_retention_helpers_with_validated_cutoff(self):
        auth, email, ip = mock.Mock(), mock.Mock(), mock.Mock()
        auth.prune_audit.return_value = 2
        email.prune_audit.return_value = 3
        ip.prune_audit.return_value = 4
        result = prune_audit_logs(
            {"before": "2026-01-01T00:00:00Z"}, auth=auth, login_email_throttle=email, login_ip_throttle=ip
        )
        self.assertEqual(result["before"], "2026-01-01T00:00:00Z")
        self.assertEqual(result["auth_rows_deleted"], 2)
        self.assertEqual(result["email_throttle_rows_deleted"], 3)
        self.assertEqual(result["ip_throttle_rows_deleted"], 4)
        for dependency in (auth, email, ip):
            dependency.prune_audit.assert_called_once_with(before="2026-01-01T00:00:00Z")


if __name__ == "__main__":
    unittest.main()
