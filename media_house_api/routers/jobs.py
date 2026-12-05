"""Tenant-scoped administration of the durable job queue."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query

from ..deps import company_scope, get_jobs, operator_only
from ..exceptions import bad_request, not_found
from ..jobs import JOB_TYPES, JobStore
from ..pagination import paginate, page_params

router = APIRouter()


def _job_or_404(
    store: JobStore, job_id: int, scope: int | None, *, code: str = "job_not_found"
) -> dict[str, Any]:
    job = store.get_job(job_id, company_id=scope)
    if job is None:
        # A foreign id and an unknown id produce the same error envelope.
        raise not_found(code, "job not found")
    return job


@router.post("/jobs", status_code=201)
def create_job(
    payload: dict[str, Any],
    current: dict = Depends(operator_only()),
    jobs: JobStore = Depends(get_jobs),
) -> dict[str, Any]:
    job_type = payload.get("job_type")
    if job_type not in JOB_TYPES:
        raise bad_request("invalid_job_type", f"job_type must be one of {', '.join(JOB_TYPES)}")
    if not isinstance(payload.get("payload", {}), dict):
        raise bad_request("invalid_payload", "payload must be an object")
    max_attempts = payload.get("max_attempts", 3)
    if not isinstance(max_attempts, int) or isinstance(max_attempts, bool) or max_attempts < 1:
        raise bad_request("invalid_max_attempts", "max_attempts must be a positive integer")
    key = payload.get("idempotency_key")
    if key is not None and (not isinstance(key, str) or not key.strip()):
        raise bad_request("invalid_idempotency_key", "idempotency_key must be a nonempty string")
    run_after = payload.get("run_after")
    if run_after is not None and not isinstance(run_after, str):
        raise bad_request("invalid_run_after", "run_after must be an ISO-8601 UTC string")
    return jobs.create_job(
        company_id=company_scope(current),
        job_type=job_type,
        payload=payload.get("payload", {}),
        idempotency_key=key,
        max_attempts=max_attempts,
        run_after=run_after,
    )


@router.get("/jobs")
def list_jobs(
    current: dict = Depends(operator_only()),
    jobs: JobStore = Depends(get_jobs),
    page=Depends(page_params),
    status: str | None = Query(default=None),
) -> dict[str, Any]:
    rows = jobs.list_jobs(
        company_id=company_scope(current), status=status, after=page.after, limit=page.limit + 1
    )
    return paginate(rows, limit=page.limit)


@router.get("/jobs/{job_id}")
def get_job(
    job_id: int,
    current: dict = Depends(operator_only()),
    jobs: JobStore = Depends(get_jobs),
) -> dict[str, Any]:
    return _job_or_404(jobs, job_id, company_scope(current))


@router.post("/jobs/{job_id}/retry")
def retry_job(
    job_id: int,
    current: dict = Depends(operator_only()),
    jobs: JobStore = Depends(get_jobs),
) -> dict[str, Any]:
    scope = company_scope(current)
    _job_or_404(jobs, job_id, scope)
    updated = jobs.retry(job_id, company_id=scope)
    if updated is None:
        raise bad_request("job_not_retryable", "only failed or dead-lettered jobs can be retried")
    return updated


@router.post("/jobs/{job_id}/cancel")
def cancel_job(
    job_id: int,
    current: dict = Depends(operator_only()),
    jobs: JobStore = Depends(get_jobs),
) -> dict[str, Any]:
    scope = company_scope(current)
    _job_or_404(jobs, job_id, scope)
    updated = jobs.cancel(job_id, company_id=scope)
    if updated is None:
        raise bad_request("job_not_cancellable", "queued, failed or dead-lettered jobs can be cancelled")
    return updated
