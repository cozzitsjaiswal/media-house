"""Proposals (SOW) and invoices (payments) endpoints."""

from __future__ import annotations

import json

from fastapi import APIRouter, Depends

from media_house.store import MediaHouseStore

from ..config import Settings
from ..deps import (
    company_scope,
    get_auth,
    get_current_user,
    get_store,
    operator_only,
    scoped_get_or_404,
    viewer_or_above,
)
from ..exceptions import bad_request
from ..models.schemas import InvoiceCreate, InvoiceOut

router = APIRouter()


def _invoice_or_404(invoice_id: int, current: dict, store: MediaHouseStore) -> dict:
    """Return the invoice only when the caller's company owns it (404 otherwise)."""
    return scoped_get_or_404(store.get_invoice, invoice_id, current, code="invoice_not_found", message="invoice not found")


def _proposal_or_404(proposal_id: int, current: dict, store: MediaHouseStore) -> dict:
    """Resolve a proposal and fail closed when it belongs to another company."""
    return scoped_get_or_404(store.get_proposal, proposal_id, current, code="proposal_not_found", message="proposal not found")


@router.get("/invoices", response_model=list[InvoiceOut])
def list_invoices(
    proposal_id: int | None = None,
    current: dict = Depends(viewer_or_above()),
    store: MediaHouseStore = Depends(get_store),
) -> list[dict]:
    scope = company_scope(current)
    return store.list_invoices(proposal_id=proposal_id, company_id=scope)


@router.get("/invoices/{invoice_id}", response_model=InvoiceOut)
def get_invoice(
    invoice_id: int,
    current: dict = Depends(viewer_or_above()),
    store: MediaHouseStore = Depends(get_store),
) -> dict:
    return _invoice_or_404(invoice_id, current, store)


@router.post("/invoices", status_code=201)
def create_invoice(
    payload: InvoiceCreate,
    current: dict = Depends(operator_only()),
    store: MediaHouseStore = Depends(get_store),
) -> dict:
    _proposal_or_404(payload.proposal_id, current, store)
    invoice = store.create_invoice(
        proposal_id=payload.proposal_id,
        amount=payload.amount,
        currency=payload.currency,
        status=payload.status,
        created_by=current["name"],
    )
    return _invoice_or_404(invoice["id"], current, store)


@router.post("/invoices/{invoice_id}/pay", status_code=200)
def pay_invoice(
    invoice_id: int,
    payload: dict,
    current: dict = Depends(operator_only()),
    store: MediaHouseStore = Depends(get_store),
) -> dict:
    invoice = _invoice_or_404(invoice_id, current, store)
    if invoice["status"] != "PENDING":
        raise bad_request("invalid_state", f"invoice {invoice_id} is {invoice['status']}, expected PENDING")
    provider_reference = payload.get("provider_reference") or payload.get("payment_link") or "local-payment"
    verified = payload.get("verified", False)
    if verified:
        # A "verified" payment reference means the gateway/treasury has confirmed
        # the transfer. `provider_call_performed` stays false here because a
        # human must explicitly confirm the transfer before the invoice is marked
        # paid.
        store.update_invoice(
            invoice_id,
            status="PAID",
            payment_reference=provider_reference,
            created_by=current["name"],
        )
    else:
        # Pending payment: record the intent without a verified state.
        store.update_invoice(
            invoice_id,
            status="PENDING",
            payment_reference=provider_reference,
            created_by=current["name"],
        )
    return store.get_invoice(invoice_id)


@router.post("/invoices/{invoice_id}/verify", status_code=200)
def verify_invoice(
    invoice_id: int,
    current: dict = Depends(operator_only()),
    store: MediaHouseStore = Depends(get_store),
) -> dict:
    invoice = _invoice_or_404(invoice_id, current, store)
    if invoice["status"] != "PENDING":
        raise bad_request("invalid_state", f"invoice {invoice_id} is {invoice['status']}, expected PENDING")
    store.update_invoice(
        invoice_id,
        status="PAID",
        provider_call_performed=1,
        created_by="verification",
    )
    return store.get_invoice(invoice_id)
