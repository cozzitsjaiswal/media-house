"""Client requirements document (client_requirements schema.json) endpoints.

Each requirements document is a client scoping handoff: DRAFT -> READY_FOR_REVIEW
-> APPROVED, tracked with an audit `approval` record. Approving requires a
non-machine human actor; the document is never marked sent.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, status

from media_house import errors as crm_errors
from media_house.store import MediaHouseStore

from ..config import Settings
from ..deps import (
    company_scope,
    get_auth,
    get_current_user,
    get_store,
    operator_only,
    prospect_or_404,
    scoped_get_or_404,
    viewer_or_above,
)
from ..exceptions import bad_request, forbidden, unauthorized
from ..models.schemas import ClientRequirementsCreate

router = APIRouter()

_MACHINE_ACTOR_VALUES = {"agent", "auto", "ai", "ai-agent", "automation", "system", "robot", "", "test"}


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _scope_version_hash(body: str) -> str:
    return hashlib.sha256(body.encode("utf-8")).hexdigest()[:16]


def _approval_record(current: dict, body: str) -> dict:
    if not current.get("name") or current["name"].strip().lower() in _MACHINE_ACTOR_VALUES:
        raise unauthorized("human_actor_required", "Approvals require a non-machine human actor")
    # The document may already carry an approval record set during the
    # READY_FOR_REVIEW step. Reuse it so the final approval honours the human
    # who scoped the work instead of silently overwriting with the approver's
    # own name. Falls back to the actor's own name when no scoped record exists.
    try:
        existing = json.loads(body or "{}").get("approval")
    except Exception:
        existing = None
    if isinstance(existing, dict) and existing.get("approved_by"):
        return {
            "approved_by": existing["approved_by"],
            "approved_at": existing.get("approved_at") or _now_iso(),
            "scope_version_hash": _scope_version_hash(body),
        }
    return {
        "approved_by": current["name"].strip(),
        "approved_at": _now_iso(),
        "scope_version_hash": _scope_version_hash(body),
    }


def _response_body(row: dict) -> dict:
    """Unpack a stored requirements row into the full document + metadata."""
    data = json.loads(row.get("body_json") or "{}")
    approval = row.get("approval_json")
    if "approval" not in data and approval:
        data["approval"] = approval
    data["id"] = row["id"]
    data["prospect_id"] = row["prospect_id"]
    data["document_version"] = row["document_version"]
    data["created_by"] = row["created_by"]
    data["created_at"] = row["created_at"]
    data["updated_at"] = row["updated_at"]
    data["send_performed"] = bool(row["send_performed"])
    return data


def _requirement_or_404(client_requirement_id: int, current: dict, store: MediaHouseStore) -> dict:
    """Return the requirements row only when the caller's company owns it."""
    return scoped_get_or_404(
        store.get_client_requirement, client_requirement_id, current,
        code="not_found", message="Client requirements document not found",
    )


router = APIRouter()


@router.post("/client-requirements", status_code=201)
def create_client_requirement(
    payload: dict,
    current: dict = Depends(operator_only()),
    store: MediaHouseStore = Depends(get_store),
) -> dict:
    # FastAPI accepts any JSON body for a raw dict; we validate it here so that a
    # malformed payload yields 400 (not FastAPI's default 422). The validated model
    # is dumped so that every document carries its defaults (e.g. status=DRAFT).
    try:
        doc = ClientRequirementsCreate(**payload).model_dump()
    except Exception as exc:  # noqa: E722
        raise bad_request("invalid_payload", "Request body is not a valid requirements document") from exc
    prospect_id = doc.get("prospect_id")
    if not isinstance(prospect_id, int) or prospect_id <= 0:
        raise bad_request("missing_field", "prospect_id is required")
    prospect_or_404(prospect_id, current, store)
    # The `client` object is the client's stated details (mirrors a company record).
    cr = store.create_client_requirement(
        prospect_id=prospect_id,
        body_json=json.dumps(doc),
        document_version=doc["document_version"],
        status=doc["status"],
        created_by=current["email"],
    )
    return _response_body(cr)


@router.get("/client-requirements")
def list_client_requirements(
    prospect_id: int | None = None,
    current: dict = Depends(viewer_or_above()),
    store: MediaHouseStore = Depends(get_store),
) -> list[dict]:
    return store.list_client_requirements(
        prospect_id=prospect_id, company_id=company_scope(current)
    )


@router.get("/client-requirements/{client_requirement_id}")
def get_client_requirement(
    client_requirement_id: int,
    current: dict = Depends(viewer_or_above()),
    store: MediaHouseStore = Depends(get_store),
) -> dict:
    return _response_body(_requirement_or_404(client_requirement_id, current, store))


@router.patch("/client-requirements/{client_requirement_id}")
def update_client_requirement(
    client_requirement_id: int,
    payload: dict,
    current: dict = Depends(operator_only()),
    store: MediaHouseStore = Depends(get_store),
) -> dict:
    existing = _requirement_or_404(client_requirement_id, current, store)
    current_doc = json.loads(existing["body_json"]) if existing.get("body_json") else {}
    # incoming fields overwrite the existing document
    current_doc.update(payload)
    try:
        update = ClientRequirementsCreate(**current_doc)
    except Exception as exc:  # noqa: E722
        raise bad_request("invalid_payload", "Request body is not a valid requirements document") from exc
    approval_json = None
    if update.approval is not None:
        approval_json = json.dumps(update.approval)
    # A REREADY_FOR_REVIEW/APPROVED target must be accompanied by an approval record
    # authored by a non-machine human actor.
    if update.status in {"READY_FOR_REVIEW", "APPROVED"}:
        approval = update.approval or {}
        if not approval or not isinstance(approval, dict):
            raise bad_request("approval_required", "READY_FOR_REVIEW/APPROVED targets require an approved-by record")
        approved_by = approval.get("approved_by") or ""
        if approved_by.strip().lower() in _MACHINE_ACTOR_VALUES:
            raise bad_request("human_actor_required", "Approvals require a non-machine human actor")
    return store.update_client_requirement(
        client_requirement_id,
        body_json=json.dumps(update.model_dump()),
        document_version=update.document_version,
        status=update.status,
        approval_json=approval_json,
        created_by=current["email"],
    )


@router.post("/client-requirements/{client_requirement_id}/approve", status_code=200)
def approve_client_requirement(
    client_requirement_id: int,
    current: dict = Depends(operator_only()),
    store: MediaHouseStore = Depends(get_store),
) -> dict:
    existing = _requirement_or_404(client_requirement_id, current, store)
    body_json = existing.get("body_json") or "{}"
    approval = _approval_record(current, body_json)
    return store.update_client_requirement(
        client_requirement_id,
        status="APPROVED",
        approval_json=json.dumps(approval),
        created_by=current["email"],
    )
