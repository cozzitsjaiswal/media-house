"""Renewals."""

from __future__ import annotations

from fastapi import APIRouter, Depends

from media_house.errors import NotFoundError
from media_house.store import MediaHouseStore

from ..config import Settings
from ..deps import company_scope, get_store, operator_only, scoped_get_or_404, viewer_or_above
from ..exceptions import not_found
from ..models.schemas import RenewalCreate, RenewalOut

router = APIRouter()


def _renewal_or_404(renewal_id: int, current: dict, store: MediaHouseStore) -> dict:
    """Return the renewal only when the caller's company owns it (404 otherwise)."""
    return scoped_get_or_404(store.get_renewal, renewal_id, current, code="renewal_not_found", message="renewal not found")


@router.get("/renewals", response_model=list[RenewalOut])
def list_renewals(
    proposal_id: int | None = None,
    current: dict = Depends(viewer_or_above()),
    store: MediaHouseStore = Depends(get_store),
) -> list[dict]:
    return store.list_renewals(proposal_id=proposal_id, company_id=company_scope(current))


@router.get("/renewals/{renewal_id}", response_model=RenewalOut)
def get_renewal(
    renewal_id: int,
    current: dict = Depends(viewer_or_above()),
    store: MediaHouseStore = Depends(get_store),
) -> dict:
    return _renewal_or_404(renewal_id, current, store)


@router.post("/renewals", status_code=201)
def create_renewal(
    payload: RenewalCreate,
    current: dict = Depends(operator_only()),
    store: MediaHouseStore = Depends(get_store),
) -> dict:
    try:
        return store.create_renewal(
            proposal_id=payload.proposal_id,
            invoice_id=payload.invoice_id,
            expected_value=payload.expected_value,
            currency=payload.currency,
            renewal_due=payload.renewal_due,
            support_scope=payload.support_scope,
            created_by=current["name"],
            company_id=company_scope(current),
        )
    except NotFoundError:
        raise not_found("renewal_not_found", "proposal or invoice not found") from None
