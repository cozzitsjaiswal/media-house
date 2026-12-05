"""Signed inbound webhooks for outreach events and payment confirmations.

Both endpoints are unauthenticated but fail closed: they require a valid
HMAC-SHA256 signature over the exact request body and refuse to run when the
matching secret is not configured. Every event is stored by ``event_id`` before
it is applied, so a provider retry is a no-op instead of a duplicate effect.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
from typing import Any

from fastapi import APIRouter, Depends, Request

from media_house.errors import NotFoundError, ValidationError
from media_house.normalization import normalize_token
from media_house.store import MediaHouseStore

from ..config import Settings
from ..deps import get_jobs, get_settings, get_store
from ..exceptions import ApiError, bad_request
from ..jobs import JobStore

logger = logging.getLogger(__name__)

router = APIRouter()

OUTREACH_SIGNATURE_HEADER = "X-Media-House-Signature"
PAYMENT_SIGNATURE_HEADER = "X-Media-House-Payment-Signature"
OUTREACH_EVENTS = ("opt_out", "bounce", "reply")
WEBHOOK_ACTOR = "webhook"


def _service_unavailable(code: str, message: str) -> ApiError:
    return ApiError(code, message, status_code=503)


def _verify_signature(
    body: bytes, provided: str | None, secret: str, *, header: str
) -> None:
    """Raise 503 when unconfigured and 401 when the signature does not match."""
    if not secret:
        raise _service_unavailable(
            "webhook_not_configured",
            f"this webhook is disabled until its secret is configured ({header})",
        )
    if not provided:
        raise ApiError(
            "invalid_signature", "missing webhook signature", status_code=401
        )
    expected = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, provided.strip().lower()):
        raise ApiError("invalid_signature", "webhook signature did not verify", status_code=401)


def _json_body(raw: bytes) -> dict[str, Any]:
    try:
        payload = json.loads(raw.decode("utf-8") or "null")
    except (UnicodeDecodeError, ValueError):
        raise bad_request("invalid_json", "request body must be valid JSON") from None
    if not isinstance(payload, dict):
        raise bad_request("invalid_payload", "request body must be a JSON object")
    return payload


@router.post("/webhooks/outreach")
async def outreach_webhook(
    request: Request,
    store: MediaHouseStore = Depends(get_store),
    jobs: JobStore = Depends(get_jobs),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    body = await request.body()
    _verify_signature(
        body,
        request.headers.get(OUTREACH_SIGNATURE_HEADER),
        settings.webhook_secret,
        header=OUTREACH_SIGNATURE_HEADER,
    )
    payload = _json_body(body)

    event_id = payload.get("event_id")
    if not isinstance(event_id, str) or not event_id.strip():
        raise bad_request("missing_event_id", "event_id is required for idempotency")
    event = normalize_token(payload.get("event") or payload.get("type"))
    if event not in OUTREACH_EVENTS:
        raise bad_request(
            "invalid_event", f"event must be one of {', '.join(OUTREACH_EVENTS)}"
        )

    if not store.record_webhook_event(event_id=event_id, kind=f"outreach:{event}", payload=payload):
        return {"event_id": event_id, "event": event, "status": "duplicate", "applied": False}

    try:
        result = _apply_outreach_event(store, jobs, event, event_id, payload)
    except (NotFoundError, ValidationError) as exc:
        # The event stays recorded so a malformed payload is not retried forever.
        logger.warning("outreach webhook %s rejected: %s", event_id, exc)
        raise bad_request("invalid_payload", str(exc)) from None
    return {"event_id": event_id, "event": event, "status": "applied", "applied": True, **result}


def _apply_outreach_event(
    store: MediaHouseStore,
    jobs: JobStore,
    event: str,
    event_id: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    if event == "opt_out":
        return _apply_opt_out(store, jobs, event_id, payload)
    if event == "bounce":
        return _apply_bounce(store, event_id, payload)
    return _apply_reply(store, event_id, payload)


def _apply_opt_out(
    store: MediaHouseStore, jobs: JobStore, event_id: str, payload: dict[str, Any]
) -> dict[str, Any]:
    prospect_id = _require_int(payload, "prospect_id")
    prospect = store.record_opt_out(
        prospect_id,
        actor=WEBHOOK_ACTOR,
        metadata={"event_id": event_id, "source": "outreach_webhook", "event": "opt_out"},
    )
    drafts = [
        draft["id"]
        for draft in store.list_drafts()
        if draft["prospect_id"] == prospect_id
    ]
    cancelled = jobs.cancel_pending_sends(draft_ids=drafts)
    return {
        "prospect_id": prospect_id,
        "lead_status": prospect["lead_status"],
        "channel_permission_status": prospect["channel_permission_status"],
        "opt_out": prospect["opt_out"],
        "cancelled_jobs": cancelled,
    }


def _apply_bounce(
    store: MediaHouseStore, event_id: str, payload: dict[str, Any]
) -> dict[str, Any]:
    delivery = _delivery_for_payload(store, payload)
    store.update_delivery(
        delivery["id"], status="bounced", error=str(payload.get("reason") or "")[:500]
    )
    store.update_prospect(
        delivery["prospect_id"],
        {
            "lead_status": "blocked",
            "channel_permission_status": "blocked",
            "next_action": "Review bounced address before any further contact",
        },
    )
    store._record_audit(
        actor=WEBHOOK_ACTOR,
        action="outreach_bounced",
        object_type="outreach_delivery",
        object_id=delivery["id"],
        metadata={
            "event_id": event_id,
            "delivery_id": delivery["id"],
            "prospect_id": delivery["prospect_id"],
            "reason": str(payload.get("reason") or ""),
        },
    )
    return {"delivery_id": delivery["id"], "delivery_status": "bounced"}


def _apply_reply(
    store: MediaHouseStore, event_id: str, payload: dict[str, Any]
) -> dict[str, Any]:
    delivery = _delivery_for_payload(store, payload)
    store.update_delivery(delivery["id"], status="delivered")
    store.update_prospect(
        delivery["prospect_id"],
        {
            "lead_status": "replied",
            "last_contact_at": str(payload.get("occurred_at") or "") or None,
            "next_action": "Read the reply and respond as a human",
        },
    )
    store._record_audit(
        actor=WEBHOOK_ACTOR,
        action="outreach_replied",
        object_type="outreach_delivery",
        object_id=delivery["id"],
        metadata={
            "event_id": event_id,
            "delivery_id": delivery["id"],
            "prospect_id": delivery["prospect_id"],
        },
    )
    return {"delivery_id": delivery["id"], "delivery_status": "delivered"}


def _require_int(payload: dict[str, Any], field: str) -> int:
    value = payload.get(field)
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ValidationError(f"{field} is required")
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ValidationError(f"{field} must be an integer") from None


def _delivery_for_payload(store: MediaHouseStore, payload: dict[str, Any]) -> dict[str, Any]:
    if payload.get("delivery_id") is not None:
        return store.get_delivery(_require_int(payload, "delivery_id"))
    if payload.get("draft_id") is not None:
        deliveries = store.list_deliveries(draft_id=_require_int(payload, "draft_id"))
        if not deliveries:
            raise NotFoundError("no delivery recorded for that draft")
        return deliveries[-1]
    raise ValidationError("delivery_id or draft_id is required")


@router.post("/webhooks/payments")
async def payments_webhook(
    request: Request,
    store: MediaHouseStore = Depends(get_store),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    body = await request.body()
    _verify_signature(
        body,
        request.headers.get(PAYMENT_SIGNATURE_HEADER),
        settings.payment_webhook_secret,
        header=PAYMENT_SIGNATURE_HEADER,
    )
    payload = _json_body(body)

    event_id = payload.get("event_id")
    if not isinstance(event_id, str) or not event_id.strip():
        raise bad_request("missing_event_id", "event_id is required for idempotency")
    event = normalize_token(payload.get("event") or payload.get("type") or "payment_confirmed")
    if event not in {"payment_confirmed", "payment_paid", "payment_succeeded"}:
        raise bad_request("invalid_event", "unsupported payment event")

    if not store.record_webhook_event(event_id=event_id, kind="payment", payload=payload):
        return {"event_id": event_id, "status": "duplicate", "applied": False}

    try:
        invoice_id = _require_int(payload, "invoice_id")
        amount = _require_int(payload, "amount")
        reference = str(
            payload.get("utr")
            or payload.get("provider_transaction_id")
            or payload.get("payment_reference")
            or ""
        ).strip()
        if not reference:
            raise ValidationError("a UTR or provider transaction id is required")
        invoice = store.get_invoice(invoice_id)
        if invoice["status"] == "PAID":
            return {
                "event_id": event_id,
                "invoice_id": invoice_id,
                "status": "already_paid",
                "applied": False,
            }
        if invoice["status"] != "PENDING":
            raise ValidationError(f"invoice {invoice_id} is {invoice['status']}, expected PENDING")
        if int(invoice["amount"]) != amount:
            raise ValidationError(
                f"amount {amount} does not match invoice amount {invoice['amount']}"
            )
        currency = normalize_token(payload.get("currency") or invoice["currency"])
        if currency and currency != normalize_token(invoice["currency"]):
            raise ValidationError(
                f"currency {currency} does not match invoice currency {invoice['currency']}"
            )
        store.update_invoice(
            invoice_id,
            status="PAID",
            payment_reference=reference,
            created_by=WEBHOOK_ACTOR,
        )
        store._record_audit(
            actor=WEBHOOK_ACTOR,
            action="payment_confirmed",
            object_type="invoice",
            object_id=invoice_id,
            metadata={
                "event_id": event_id,
                "invoice_id": invoice_id,
                "amount": amount,
                "currency": invoice["currency"],
                "payment_reference": reference,
            },
        )
    except (NotFoundError, ValidationError) as exc:
        logger.warning("payment webhook %s rejected: %s", event_id, exc)
        raise bad_request("invalid_payment", str(exc)) from None

    return {
        "event_id": event_id,
        "invoice_id": invoice_id,
        "status": "paid",
        "applied": True,
    }
