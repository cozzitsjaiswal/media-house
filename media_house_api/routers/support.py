"""Support tickets."""

from __future__ import annotations

from fastapi import APIRouter, Depends

from media_house.store import MediaHouseStore

from ..config import Settings
from ..deps import (
    company_scope,
    get_auth,
    get_store,
    operator_only,
    scoped_get_or_404,
    viewer_or_above,
)
from ..exceptions import bad_request
from ..models.schemas import (
    SupportTicketCreate,
    SupportTicketOut,
    SupportTicketStatus,
    SupportTicketUpdate,
)

router = APIRouter()


def _ticket_or_404(ticket_id: int, current: dict, store: MediaHouseStore) -> dict:
    """Return the ticket only when the caller's company owns it (404 otherwise)."""
    return scoped_get_or_404(store.get_support_ticket, ticket_id, current, code="ticket_not_found", message="support ticket not found")


@router.post("/support-tickets", status_code=201)
def create_support_ticket(
    payload: SupportTicketCreate,
    current: dict = Depends(operator_only()),
    store: MediaHouseStore = Depends(get_store),
) -> dict:
    return store.create_support_ticket(
        subject=payload.subject,
        body=payload.body,
        priority=payload.priority,
        channel=payload.channel,
        created_by=current["name"],
        company_id=company_scope(current),
    )


@router.get("/support-tickets", response_model=list[SupportTicketOut])
def list_support_tickets(
    status: SupportTicketStatus | None = None,
    current: dict = Depends(viewer_or_above()),
    store: MediaHouseStore = Depends(get_store),
) -> list[dict]:
    return store.list_support_tickets(status=status, company_id=company_scope(current))


@router.get("/support-tickets/{ticket_id}", response_model=SupportTicketOut)
def get_support_ticket(
    ticket_id: int,
    current: dict = Depends(viewer_or_above()),
    store: MediaHouseStore = Depends(get_store),
) -> dict:
    return _ticket_or_404(ticket_id, current, store)


@router.patch("/support-tickets/{ticket_id}", status_code=200)
def update_support_ticket(
    ticket_id: int,
    payload: SupportTicketUpdate,
    current: dict = Depends(operator_only()),
    store: MediaHouseStore = Depends(get_store),
) -> dict:
    _ticket_or_404(ticket_id, current, store)
    update = payload.model_dump(exclude_none=True)
    if not update:
        raise bad_request("invalid_payload", "expect at least one of status, owner, resolved_at")
    return store.update_support_ticket(ticket_id, **update)
