"""Support tickets."""

from __future__ import annotations

from fastapi import APIRouter, Depends

from media_house.store import MediaHouseStore

from ..config import Settings
from ..deps import get_auth, get_current_user, get_store, viewer_or_above
from ..exceptions import bad_request, not_found
from ..models.schemas import SupportTicketCreate, SupportTicketOut

router = APIRouter()


@router.post("/support-tickets", status_code=201)
def create_support_ticket(
    payload: SupportTicketCreate,
    current: dict = Depends(get_current_user),
    store: MediaHouseStore = Depends(get_store),
) -> dict:
    ticket = store.create_support_ticket(
        subject=payload.subject,
        body=payload.body,
        priority=payload.priority,
        channel=payload.channel,
        created_by=current["name"],
    )
    return store.get_support_ticket(ticket["id"])


@router.get("/support-tickets", response_model=list[SupportTicketOut])
def list_support_tickets(
    status: str | None = None,
    _: dict = Depends(viewer_or_above()),
    store: MediaHouseStore = Depends(get_store),
) -> list[dict]:
    return store.list_support_tickets(status=status)


@router.get("/support-tickets/{ticket_id}", response_model=SupportTicketOut)
def get_support_ticket(
    ticket_id: int,
    _: dict = Depends(viewer_or_above()),
    store: MediaHouseStore = Depends(get_store),
) -> dict:
    return store.get_support_ticket(ticket_id)


@router.patch("/support-tickets/{ticket_id}", status_code=200)
def update_support_ticket(
    ticket_id: int,
    payload: dict,
    current: dict = Depends(get_current_user),
    store: MediaHouseStore = Depends(get_store),
) -> dict:
    allowed = {"status", "owner", "resolved_at"}
    update = {k: v for k, v in payload.items() if k in allowed}
    if not update:
        raise bad_request("invalid_payload", "expect at least one of status, owner, resolved_at")
    return store.update_support_ticket(ticket_id, **update)
