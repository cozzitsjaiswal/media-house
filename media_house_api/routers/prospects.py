"""Prospect, company, and source-evidence endpoints."""

from __future__ import annotations

from fastapi import APIRouter, Depends

from media_house.store import MediaHouseStore, ParsedLead
from media_house.timeutil import parse_utc_timestamp
from media_house_api.security import now_iso

from ..config import Settings
from ..deps import (
    company_scope,
    get_auth,
    get_current_user,
    get_store,
    operator_only,
    prospect_or_404,
    viewer_or_above,
)
from ..exceptions import bad_request, forbidden
from ..models.schemas import LeadStatusFilter, LeadStatusUpdate, ProspectCreate, ProspectOut, ProspectUpdate

router = APIRouter()


def _parse_opt_out(value: str | None) -> int | None:
    if value is None or not value.strip():
        return None
    text = value.strip().casefold()
    if text in {"1", "true", "yes", "y", "opted_out", "opt_out"}:
        return 1
    if text in {"0", "false", "no", "n", "not_opted_out"}:
        return 0
    if text in {"unknown", "not_known", "not_provided", "not_available", "unclear", "na", "n_a"}:
        return None
    raise bad_request("invalid_opt_out", "opt_out must be true, false, or unknown")


def _enrich(prospects: list[dict], store: MediaHouseStore) -> list[dict]:
    result = []
    for prospect in prospects:
        company = store.get_company(prospect["company_id"])
        c = company or {}
        result.append(
            {
                **prospect,
                "company_name": c.get("name") or "",
                "name": c.get("name") or "",
                "website": c.get("website"),
                "region": c.get("region") or "",
                "industry": c.get("industry") or "",
                "normalized_domain": c.get("normalized_domain"),
            }
        )
    return result


@router.get("/prospects", response_model=list[ProspectOut])
def list_prospects(
    status: LeadStatusFilter = None,
    current: dict = Depends(viewer_or_above()),
    store: MediaHouseStore = Depends(get_store),
) -> list[dict]:
    scope = company_scope(current)
    prospects = store.list_prospects(lead_status=status, company_id=scope)
    return _enrich(prospects, store)


@router.get("/prospects/{prospect_id}", response_model=ProspectOut)
def get_prospect(
    prospect_id: int,
    current: dict = Depends(viewer_or_above()),
    store: MediaHouseStore = Depends(get_store),
) -> dict:
    return _enrich([prospect_or_404(prospect_id, current, store)], store)[0]


def _to_parsed_lead(payload: ProspectCreate) -> ParsedLead:
    return ParsedLead(
        company_name=payload.company_name or "unknown",
        website=payload.website,
        normalized_domain=None,
        region=payload.region or "",
        industry=payload.industry or "",
        source_url=payload.source_url or "",
        source_checked_at=payload.source_checked_at or now_iso(),
        verified_status=payload.verified_status,
        contact_name=payload.contact_name or "unknown",
        contact_role=payload.contact_role or "unknown",
        contact_channel=payload.contact_channel or "unknown",
        contact_email=(payload.contact_email or "").strip(),
        contact_phone=(payload.contact_phone or "").strip(),
        channel_permission_status=payload.channel_permission_status,
        fit_reason=payload.fit_reason,
        fit_confidence=payload.fit_confidence,
        lead_status=payload.lead_status,
        last_contact_at=payload.last_contact_at,
        next_action=payload.next_action,
        next_action_due=payload.next_action_due,
        opt_out=_parse_opt_out(payload.opt_out),
        notes=payload.notes,
    )


@router.post("/prospects", status_code=201)
def create_prospect(
    payload: ProspectCreate,
    current: dict = Depends(operator_only()),
    store: MediaHouseStore = Depends(get_store),
) -> dict:
    scope = company_scope(current)
    if scope is not None and payload.company_id != scope:
        raise forbidden("cross_tenant_scope", "a prospect can only be created for your own company")
    lead = _to_parsed_lead(payload)
    prospect = store.create_prospect(
        lead=lead,
        company_id=payload.company_id,
    )
    return _enrich([prospect], store)[0]


@router.put("/prospects/{prospect_id}", status_code=200)
def update_prospect(
    prospect_id: int,
    payload: ProspectUpdate,
    current: dict = Depends(operator_only()),
    store: MediaHouseStore = Depends(get_store),
) -> dict:
    existing = prospect_or_404(prospect_id, current, store)
    updates = {}
    if payload.verified_status is not None:
        updates["verified_status"] = payload.verified_status
    if payload.fit_reason is not None:
        updates["fit_reason"] = payload.fit_reason
    if payload.fit_confidence is not None:
        updates["fit_confidence"] = payload.fit_confidence
    if payload.contact_name is not None:
        updates["contact_name"] = payload.contact_name
    if payload.contact_role is not None:
        updates["contact_role"] = payload.contact_role
    if payload.contact_channel is not None:
        updates["contact_channel"] = payload.contact_channel
    if payload.contact_email is not None:
        updates["contact_email"] = payload.contact_email.strip()
    if payload.contact_phone is not None:
        updates["contact_phone"] = payload.contact_phone.strip()
    if payload.channel_permission_status is not None:
        updates["channel_permission_status"] = payload.channel_permission_status
    if payload.opt_out is not None:
        updates["opt_out"] = 1 if payload.opt_out else 0
    if payload.lead_status is not None:
        updates["lead_status"] = payload.lead_status
    if payload.last_contact_at is not None:
        updates["last_contact_at"] = payload.last_contact_at
    if payload.next_action is not None:
        updates["next_action"] = payload.next_action
    if payload.next_action_due is not None:
        updates["next_action_due"] = payload.next_action_due
    if payload.notes is not None:
        updates["notes"] = payload.notes
    if not updates:
        return _enrich([existing], store)[0]
    prospect = store.update_prospect(prospect_id, updates)
    return _enrich([prospect], store)[0]


@router.post("/prospects/{prospect_id}/status", status_code=200)
def transition_status(
    prospect_id: int,
    payload: LeadStatusUpdate,
    current: dict = Depends(operator_only()),
    store: MediaHouseStore = Depends(get_store),
) -> dict:
    prospect_or_404(prospect_id, current, store)
    return _enrich([store.update_lead_status(prospect_id, payload.lead_status)], store)[0]


@router.post("/prospects/{prospect_id}/evidence", status_code=200, response_model=list[ProspectOut])
def add_evidence(
    prospect_id: int,
    payload: dict,
    current: dict = Depends(operator_only()),
    store: MediaHouseStore = Depends(get_store),
) -> list[dict]:
    prospect_or_404(prospect_id, current, store)
    observed_at = payload.get("observed_at")
    if observed_at is None:
        raise bad_request("missing_field", "observed_at is required")
    try:
        parse_utc_timestamp(observed_at, field_name="observed_at")
    except Exception as exc:  # noqa: E722
        raise bad_request("invalid_timestamp", "observed_at must be an ISO date or datetime") from exc
    evidence = store.add_source_evidence(
        prospect_id=prospect_id,
        source_url=payload.get("source_url") or "",
        observed_at=observed_at,
        researcher=payload.get("researcher") or "operator",
        verified_status=payload.get("verified_status") or "discovered",
        fit_reason=payload.get("fit_reason") or "Source-derived facts; customer need unknown.",
        notes=payload.get("notes") or "",
    )
    return _enrich(evidence, store)
