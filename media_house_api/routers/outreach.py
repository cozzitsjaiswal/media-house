"""Outreach drafts and human approval endpoints."""

from __future__ import annotations

from fastapi import APIRouter, Depends

from media_house import errors as crm_errors
from media_house.errors import NotFoundError
from media_house.store import MediaHouseStore

from ..config import Settings
from ..deps import (
    company_scope,
    get_auth,
    get_current_user,
    get_jobs,
    get_store,
    operator_only,
    scoped_get_or_404,
    viewer_or_above,
)
from ..exceptions import bad_request, not_found
from ..jobs import JobStore
from ..models.schemas import DraftOut
from ..pagination import paginate, page_params

router = APIRouter()


def _draft_payload(draft: dict) -> dict:
    return {
        "id": draft["id"],
        "prospect_id": draft["prospect_id"],
        "company_name": draft["company_name"],
        "channel": draft["channel"],
        "subject": draft["subject"],
        "content": draft["content"],
        "status": draft["status"],
        "created_by": draft["created_by"],
        "created_at": draft["created_at"],
        "approved_by": draft["approved_by"],
        "approved_at": draft["approved_at"],
        "send_performed": bool(draft["send_performed"]),
        "contact_email": draft.get("contact_email", ""),
        "contact_phone": draft.get("contact_phone", ""),
        "lead_status": draft["lead_status"],
        "opt_out": None if draft["opt_out"] is None else bool(draft["opt_out"]),
        "channel_permission_status": draft["channel_permission_status"],
        "contact_channel": draft["contact_channel"],
    }


def _draft_or_404(draft_id: int, current: dict, store: MediaHouseStore) -> dict:
    """Return the draft only when the caller's company owns it (404 otherwise)."""
    return scoped_get_or_404(store.get_draft, draft_id, current, code="draft_not_found", message="outreach draft not found")


@router.get("/outreach-drafts", response_model=list[DraftOut])
def list_drafts(
    current: dict = Depends(viewer_or_above()),
    store: MediaHouseStore = Depends(get_store),
) -> list[dict]:
    drafts = store.list_drafts(company_id=company_scope(current))
    return [_draft_payload(d) for d in drafts]


@router.get("/outreach-drafts/{draft_id}", response_model=DraftOut)
def get_draft(
    draft_id: int,
    current: dict = Depends(viewer_or_above()),
    store: MediaHouseStore = Depends(get_store),
) -> dict:
    return _draft_payload(_draft_or_404(draft_id, current, store))


@router.post("/outreach-drafts/{prospect_id}", status_code=201)
def create_draft(
    prospect_id: int,
    payload: dict,  # subject, channel, content
    current: dict = Depends(operator_only()),
    store: MediaHouseStore = Depends(get_store),
) -> dict:
    content = payload.get("content")
    if not content:
        raise bad_request("missing_field", "draft content is required")
    try:
        draft = store.create_outreach_draft(
            prospect_id=prospect_id,
            channel=payload.get("channel"),
            content=content,
            subject=payload.get("subject", ""),
            created_by=current["name"],
            company_id=company_scope(current),
        )
    except NotFoundError:
        raise not_found("prospect_not_found", "prospect not found") from None
    return _draft_payload(draft)


@router.post("/outreach-drafts/{draft_id}/approve", status_code=200)
def approve_draft(
    draft_id: int,
    current: dict = Depends(operator_only()),
    store: MediaHouseStore = Depends(get_store),
) -> dict:
    try:
        approved = store.approve_draft(
            draft_id,
            human_actor="operator",
            company_id=company_scope(current),
        )
    except NotFoundError:
        raise not_found("draft_not_found", "outreach draft not found") from None
    except crm_errors.ApprovalError as exc:
        raise bad_request("approval_blocked", str(exc))
    return _draft_payload(approved)


@router.get("/outreach-deliveries")
def list_deliveries(
    draft_id: int | None = None,
    current: dict = Depends(viewer_or_above()),
    store: MediaHouseStore = Depends(get_store),
    page=Depends(page_params),
) -> dict:
    """List delivery attempts in the caller's company scope."""
    rows = store.list_deliveries(
        draft_id=draft_id,
        company_id=company_scope(current),
        after=page.after,
        limit=page.limit + 1,
    )
    return paginate(rows, limit=page.limit)


@router.post("/outreach-drafts/{draft_id}/dispatch", status_code=202)
def dispatch_draft(
    draft_id: int,
    current: dict = Depends(operator_only()),
    store: MediaHouseStore = Depends(get_store),
    jobs: JobStore = Depends(get_jobs),
) -> dict:
    """Queue an approved draft for delivery and return the job.

    Dispatch never sends inline. The worker re-checks approval, permission,
    opt-out state and the destination immediately before any provider call.
    """
    draft = _draft_or_404(draft_id, current, store)
    if draft["approved_at"] is None:
        raise bad_request("draft_not_approved", "only approved drafts can be dispatched")
    job = jobs.create_job(
        company_id=company_scope(current),
        job_type="send_approved_outreach",
        payload={"draft_id": draft_id},
        idempotency_key=f"send-approved-outreach:{draft_id}",
    )
    return {
        "draft_id": draft_id,
        "job": job,
        "send_performed": False,
        "note": "delivery runs in the job worker and re-checks permission before sending",
    }
