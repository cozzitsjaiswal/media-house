"""Company (deduplicated prospect organization) endpoints."""

from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends

from media_house.errors import NotFoundError
from media_house.store import MediaHouseStore
from media_house.normalization import normalize_domain

from ..config import Settings
from ..deps import company_scope, get_auth, get_current_user, get_store, operator_only, viewer_or_above
from ..exceptions import bad_request, conflict, forbidden, not_found
from ..models.schemas import CompanyCreate, CompanyOut, CompanyUpdate

router = APIRouter()


def _company_payload(company: dict) -> dict:
    return {
        "id": company["id"],
        "name": company["name"],
        "normalized_name": company["normalized_name"],
        "website": company["website"],
        "normalized_domain": company["normalized_domain"],
        "region": company["region"],
        "normalized_region": company["normalized_region"],
        "industry": company["industry"],
        "created_at": company["created_at"],
        "updated_at": company["updated_at"],
    }


def _company_for_scope(company_id: int, current: dict, store: MediaHouseStore) -> dict:
    """Return the company only when the caller may see it (404 otherwise)."""
    scope = company_scope(current)
    if scope is not None and company_id != scope:
        raise not_found("company_not_found", "company not found")
    try:
        return store.get_company(company_id)
    except NotFoundError:
        raise not_found("company_not_found", "company not found") from None


@router.get("/companies", response_model=list[CompanyOut])
def list_companies(
    include_inactive: bool = False,
    current: dict = Depends(viewer_or_above()),
    store: MediaHouseStore = Depends(get_store),
) -> list[dict]:
    scope = company_scope(current)
    companies = store.list_companies(include_inactive=include_inactive, company_id=scope)
    return [_company_payload(c) for c in companies]


@router.get("/companies/{company_id}", response_model=CompanyOut)
def get_company(
    company_id: int,
    current: dict = Depends(viewer_or_above()),
    store: MediaHouseStore = Depends(get_store),
) -> dict:
    return _company_payload(_company_for_scope(company_id, current, store))


@router.post("/companies", status_code=201)
def create_company(
    payload: CompanyCreate,
    current: dict = Depends(operator_only()),
    store: MediaHouseStore = Depends(get_store),
) -> dict:
    # Creating a company creates a tenant; a company-scoped operator would mint
    # rows it cannot then see, so only the unscoped owner may do it.
    if company_scope(current) is not None:
        raise forbidden("cross_tenant_scope", "company creation is limited to the unscoped administrator")
    if payload.normalized_domain is not None:
        try:
            normalize_domain(payload.normalized_domain)
        except Exception as exc:  # noqa: E722 - invalid public input
            raise bad_request("invalid_domain", "normalized_domain must be a valid hostname") from exc
    try:
        company = store.create_company(
            name=payload.name,
            region=payload.region,
            industry=payload.industry,
            website=payload.website,
            normalized_domain=payload.normalized_domain,
        )
    except sqlite3.IntegrityError:
        raise conflict("company_exists", "a company with this name already exists in that region") from None
    return _company_payload(company)


@router.put("/companies/{company_id}", status_code=200)
def update_company(
    company_id: int,
    payload: CompanyUpdate,
    current: dict = Depends(operator_only()),
    store: MediaHouseStore = Depends(get_store),
) -> dict:
    _company_for_scope(company_id, current, store)
    if payload.normalized_domain is not None:
        try:
            normalize_domain(payload.normalized_domain)
        except Exception as exc:  # noqa: E722 - invalid public input
            raise bad_request("invalid_domain", "normalized_domain must be a valid hostname") from exc
    try:
        updated = store.update_company(company_id, **payload.model_dump())
    except sqlite3.IntegrityError:
        raise conflict("company_exists", "a company with this name already exists in that region") from None
    return _company_payload(updated)
