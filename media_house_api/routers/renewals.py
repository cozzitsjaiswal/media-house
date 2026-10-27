"""Renewals."""

from __future__ import annotations

from fastapi import APIRouter, Depends

from media_house.store import MediaHouseStore

from ..config import Settings
from ..deps import get_current_user, get_store, viewer_or_above
from ..exceptions import not_found
from ..models.schemas import RenewalCreate, RenewalOut

router = APIRouter()


@router.get("/renewals", response_model=list[RenewalOut])
def list_renewals(
    proposal_id: int | None = None,
    _: dict = Depends(viewer_or_above()),
    store: MediaHouseStore = Depends(get_store),
) -> list[dict]:
    return store.list_renewals(proposal_id=proposal_id)


@router.get("/renewals/{renewal_id}", response_model=RenewalOut)
def get_renewal(
    renewal_id: int,
    _: dict = Depends(viewer_or_above()),
    store: MediaHouseStore = Depends(get_store),
) -> dict:
    return store.get_renewal(renewal_id)


@router.post("/renewals", status_code=201)
def create_renewal(
    payload: RenewalCreate,
    current: dict = Depends(get_current_user),
    store: MediaHouseStore = Depends(get_store),
) -> dict:
    renewal = store.create_renewal(
        proposal_id=payload.proposal_id,
        invoice_id=payload.invoice_id,
        expected_value=payload.expected_value,
        currency=payload.currency,
        renewal_due=payload.renewal_due,
        support_scope=payload.support_scope,
        created_by=current["name"],
    )
    return store.get_renewal(renewal["id"])
