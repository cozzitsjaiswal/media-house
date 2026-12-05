"""Worker runner for the durable job queue.

``run_once()`` claims and executes at most one job, which makes it suitable for
cron and deterministic tests. ``run()`` polls continuously and drains its
current job before honoring a graceful shutdown request.
"""

from __future__ import annotations

import logging
import signal
import threading
import time
import uuid
from collections.abc import Callable
from typing import Any

from media_house.store import MediaHouseStore

from .db import AuthStore
from .handlers import (
    discover_leads,
    prepare_outreach_drafts,
    prune_audit_logs,
    send_approved_outreach,
)
from .jobs import JOB_TYPES, JobStore
from .throttle import LoginThrottle

logger = logging.getLogger(__name__)


class JobContext:
    """Dependencies handed to every handler, constructed explicitly by the runner."""

    def __init__(
        self,
        *,
        jobs: JobStore,
        store: MediaHouseStore,
        auth: AuthStore,
        login_email_throttle: LoginThrottle,
        login_ip_throttle: LoginThrottle,
        settings: Any = None,
    ) -> None:
        self.jobs = jobs
        self.store = store
        self.auth = auth
        self.login_email_throttle = login_email_throttle
        self.login_ip_throttle = login_ip_throttle
        self.settings = settings

    def execute(self, job: dict[str, Any]) -> Any:
        job_type = job["job_type"]
        payload = job["payload"]
        if job_type == "discover_leads":
            return discover_leads(payload, store=self.store)
        if job_type == "prepare_outreach_drafts":
            return prepare_outreach_drafts(
                payload, store=self.store, company_id=job["company_id"]
            )
        if job_type == "send_approved_outreach":
            return send_approved_outreach(
                payload,
                store=self.store,
                company_id=job["company_id"],
                settings=self.settings,
            )
        if job_type == "prune_audit_logs":
            return prune_audit_logs(
                payload,
                auth=self.auth,
                login_email_throttle=self.login_email_throttle,
                login_ip_throttle=self.login_ip_throttle,
            )
        raise ValueError(f"unsupported job_type {job_type!r}")


def run_once(
    context: JobContext,
    *,
    worker_id: str | None = None,
    job_types: tuple[str, ...] = JOB_TYPES,
) -> dict[str, Any] | None:
    """Claim and execute one job; return its final row, or None when idle."""
    worker = worker_id or uuid.uuid4().hex
    job = context.jobs.claim_job(worker_id=worker, job_types=job_types)
    if job is None:
        return None
    try:
        result = context.execute(job)
    except Exception as exc:
        logger.warning("job %s failed: %s", job["id"], exc, exc_info=True)
        return context.jobs.fail(job["id"], worker_id=worker, error=str(exc)[:2000])
    return context.jobs.succeed(job["id"], worker_id=worker, result=result)


def run(
    context: JobContext,
    *,
    poll_seconds: float = 1.0,
    max_jobs: int | None = None,
    stop: Callable[[], bool] | None = None,
    worker_id: str | None = None,
) -> int:
    """Poll until stopped (or ``max_jobs``) and return the number processed."""
    if poll_seconds <= 0:
        raise ValueError("poll_seconds must be positive")
    worker = worker_id or uuid.uuid4().hex
    stopped = threading.Event()

    def request_stop(signum, frame):
        stopped.set()

    previous = {}
    for signum in (signal.SIGINT, signal.SIGTERM):
        try:
            previous[signum] = signal.signal(signum, request_stop)
        except (ValueError, OSError):  # Only the main thread may install handlers.
            pass
    processed = 0
    try:
        while not stopped.is_set() and (stop is None or not stop()):
            if max_jobs is not None and processed >= max_jobs:
                break
            job = run_once(context, worker_id=worker)
            if job is None:
                stopped.wait(poll_seconds)
            else:
                processed += 1
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)
    return processed
