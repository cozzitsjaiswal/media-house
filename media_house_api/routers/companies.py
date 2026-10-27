"""Company (deduplicated prospect organization) endpoints."""

from __future__ import annotations

from fastapi import APIRouter, Depends

from media_house.store import MediaHouseStore
from media_house.normalization import normalize_domain

from ..config import Settings
from ..deps import get_auth, get_current_user, get_store, operator_only, viewer_or_above
from ..exceptions import bad_request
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


@router.get("/companies", response_model=list[CompanyOut])
def list_companies(
    include_inactive: bool = False,
    _: dict = Depends(viewer_or_above()),
    store: MediaHouseStore = Depends(get_store),
) -> list[dict]:
    companies = store.list_companies(include_inactive=include_inactive)
    return [_company_payload(c) for c in companies]


@router.get("/companies/{company_id}", response_model=CompanyOut)
def get_company(
    company_id: int,
    _: dict = Depends(viewer_or_above()),
    store: MediaHouseStore = Depends(get_store),
) -> dict:
    return _company_payload(store.get_company(company_id))


@router.post("/companies", status_code=201)
def create_company(
    payload: CompanyCreate,
    current: dict = Depends(operator_only()),
    store: MediaHouseStore = Depends(get_store),
) -> dict:
    if payload.normalized_domain is not None:
        try:
            normalize_domain(payload.normalized_domain)
        except Exception as exc:  # noqa: E722 - invalid public input
            raise bad_request("invalid_domain", "normalized_domain must be a valid hostname") from exc
    company = store.create_company(
        name=payload.name,
        region=payload.region,
        industry=payload.industry,
        website=payload.website,
        normalized_domain=payload.normalized_domain,
    )
    return _company_payload(company)


@router.put("/companies/{company_id}", status_code=200)
def update_company(
    company_id: int,
    payload: CompanyUpdate,
    current: dict = Depends(operator_only()),
    store: MediaHouseStore = Depends(get_store),
) -> dict:
    if payload.normalized_domain is not None:
        try:
            normalize_domain(payload.normalized_domain)
        except Exception as exc:  # noqa: E722 - invalid public input
            raise bad_request("invalid_domain", "normalized_domain must be a valid hostname") from exc
    return _company_payload(store.update_company(company_id, **payload.model_dump()))
