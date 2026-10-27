"""Client portal (read-only views for clients)."""

from __future__ import annotations

from fastapi import APIRouter, Depends

from media_house.store import MediaHouseStore

from ..config import Settings
from ..deps import get_current_user, get_store, viewer_or_above
from ..exceptions import bad_request, not_found
from ..models.schemas import (
    PortalInvoiceOut,
    PortalProposalOut,
    PortalProspectOut,
    PortalRequirementOut,
    PortalOutageOut,
)

router = APIRouter()


def _require_client_scope(current: dict, client_id: int | None) -> None:
    """Portal is read-only; never expose another tenant's records.

    Every principal must be authenticated (viewers and above) and must
    explicitly request a client_id; there is no implicit tenant default.
    Operators are restricted to their own company; administrators are
    required to name the client too (least privilege) rather than list all
    tenants by default.
    """
    if client_id is None:
        raise bad_request("cross_tenant", "client_id is required")
    scope = current.get("company_id")
    if scope is None:
        # Administrator: may view any single named client, but not all by default.
        return
    if scope != client_id:
        raise bad_request("cross_tenant", "Portal access is restricted to your own company")


@router.get("/portal/prospects", response_model=list[PortalProspectOut])
def list_portal_prospects(
    client_id: int | None = None,
    _: dict = Depends(viewer_or_above()),
    store: MediaHouseStore = Depends(get_store),
) -> list[dict]:
    _require_client_scope(_, client_id)
    return store.list_portal_prospects(client_id=client_id)


@router.get("/portal/proposals", response_model=list[PortalProposalOut])
def list_portal_proposals(
    client_id: int | None = None,
    _: dict = Depends(viewer_or_above()),
    store: MediaHouseStore = Depends(get_store),
) -> list[dict]:
    _require_client_scope(_, client_id)
    return store.list_portal_proposals(client_id=client_id)


@router.get("/portal/invoices", response_model=list[PortalInvoiceOut])
def list_portal_invoices(
    client_id: int | None = None,
    _: dict = Depends(viewer_or_above()),
    store: MediaHouseStore = Depends(get_store),
) -> list[dict]:
    _require_client_scope(_, client_id)
    return store.list_portal_invoices(client_id=client_id)


@router.get("/portal/requirements", response_model=list[PortalRequirementOut])
def list_portal_requirements(
    client_id: int | None = None,
    _: dict = Depends(viewer_or_above()),
    store: MediaHouseStore = Depends(get_store),
) -> list[dict]:
    _require_client_scope(_, client_id)
    return store.list_portal_requirements(client_id=client_id)


@router.get("/portal/outages", response_model=list[PortalOutageOut])
def list_portal_outages(
    client_id: int | None = None,
    _: dict = Depends(viewer_or_above()),
    store: MediaHouseStore = Depends(get_store),
) -> list[dict]:
    _require_client_scope(_, client_id)
    return store.list_portal_outages(client_id=client_id)
