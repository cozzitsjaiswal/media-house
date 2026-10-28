"""Proposals (SOW) and invoices (payments) endpoints."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone

from fastapi import APIRouter, Depends

from media_house.store import MediaHouseStore

from ..config import Settings
from ..deps import get_auth, get_current_user, get_store, operator_only, viewer_or_above
from ..exceptions import bad_request, forbidden, not_found
from ..models.schemas import (
    InvoiceCreate,
    InvoiceOut,
    ProposalCreate,
    ProposalOut,
)

router = APIRouter()

_MACHINE_ACTOR_VALUES = {"agent", "auto", "ai", "automation", "system", "robot", "test"}


def _assert_proposal_belongs_to_company(proposal: dict, current: dict, store: MediaHouseStore) -> None:
    """Fail closed unless the proposal belongs to the caller's company.

    Cross-tenant reads / updates / approvals are denied with a plain 404 so a
    client cannot enumerate proposals it is not a member of.
    """
    company_id = current.get("company_id")
    if company_id is None:
        raise forbidden("cross_tenant_scope", "proposal access requires a company scope")
    prospect_id = proposal.get("prospect_id")
    if prospect_id is None:
        raise not_found("proposal_not_found", "proposal not found")
    prospect = store.get_prospect(prospect_id)
    if prospect is None or prospect.get("company_id") != company_id:
        raise not_found("proposal_not_found", "proposal not found")


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _scope_version_hash(body: str) -> str:
    return hashlib.sha256(body.encode("utf-8")).hexdigest()[:16]


def _approval_record(current: dict, body: str) -> dict:
    if not current.get("name") or current["name"].strip().lower() in _MACHINE_ACTOR_VALUES:
        raise bad_request("human_actor_required", "Approvals require a non-machine human actor")
    return {
        "approved_by": current["name"].strip(),
        "approved_at": _now_iso(),
        "scope_version_hash": _scope_version_hash(body),
    }


@router.get("/proposals", response_model=list[ProposalOut])
def list_proposals(
    prospect_id: int | None = None,
    current: dict = Depends(viewer_or_above()),
    store: MediaHouseStore = Depends(get_store),
) -> list[dict]:
    company_id = current.get("company_id")
    if company_id is None:
        raise forbidden("cross_tenant_scope", "proposal list must be scoped to a company")
    return store.list_proposals(prospect_id=prospect_id, company_id=company_id)


@router.get("/proposals/{proposal_id}", response_model=ProposalOut)
def get_proposal(
    proposal_id: int,
    current: dict = Depends(viewer_or_above()),
    store: MediaHouseStore = Depends(get_store),
) -> dict:
    proposal = store.get_proposal(proposal_id)
    if proposal is None:
        raise not_found("proposal_not_found")
    _assert_proposal_belongs_to_company(proposal, current, store)
    return proposal


@router.post("/proposals", status_code=201)
def create_proposal(
    payload: ProposalCreate,
    current: dict = Depends(operator_only()),
    store: MediaHouseStore = Depends(get_store),
) -> dict:
    doc = payload.model_dump()
    if doc.get("client") is not None and isinstance(doc["client"], dict):
        client_json = json.dumps(doc["client"])
    else:
        client_json = json.dumps(doc.get("client") or {})
    proposal = store.create_proposal(
        prospect_id=payload.prospect_id,
        title=payload.title,
        client_json=client_json,
        status=payload.status,
        created_by=current["name"],
        operator_company_id=current.get("company_id"),
    )
    return store.get_proposal(proposal["id"])


@router.patch("/proposals/{proposal_id}", status_code=200)
def update_proposal(
    proposal_id: int,
    payload: ProposalCreate,
    current: dict = Depends(operator_only()),
    store: MediaHouseStore = Depends(get_store),
) -> dict:
    raw = store.get_proposal_raw(proposal_id)
    if raw is None:
        raise not_found("proposal_not_found")
    _assert_proposal_belongs_to_company(raw, current, store)
    current_doc = json.loads(raw["body_json"]) if raw.get("body_json") else {}
    incoming = payload.model_dump()
    current_doc.update(incoming)
    current_doc = {k: v for k, v in current_doc.items() if v is not None}
    update = ProposalCreate(**current_doc)
    approval_json = None
    if update.approval is not None:
        approval_json = json.dumps(update.approval)
    return store.update_proposal(
        proposal_id,
        title=update.title,
        body_json=json.dumps(update.model_dump()),
        status=update.status,
        approval_json=approval_json,
        created_by=current["name"],
    )


@router.post("/proposals/{proposal_id}/approve", status_code=200)
def approve_proposal(
    proposal_id: int,
    current: dict = Depends(operator_only()),
    store: MediaHouseStore = Depends(get_store),
) -> dict:
    raw = store.get_proposal_raw(proposal_id)
    if raw is None:
        raise not_found("proposal_not_found")
    _assert_proposal_belongs_to_company(raw, current, store)
    body_json = raw.get("body_json") or "{}"
    # Approving requires a non-machine human actor and records the approval
    # timestamp/scope hash. send_performed stays 0 until the actor explicitly
    # sends the proposal.
    approval = _approval_record(current, body_json)
    return store.update_proposal(
        proposal_id,
        status="APPROVED",
        approval_json=json.dumps(approval),
        created_by=current["name"],
    )
