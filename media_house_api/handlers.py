"""Real Phase 2 job handlers built on the existing media_house modules."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from media_house.discovery import BoundingBox, CategoryFilter, DiscoveryConfig
from media_house.discovery.config import DEFAULT_ENDPOINT
from media_house.discovery.integration import import_discovery
from media_house.discovery.overpass import DiscoveryResult, discover, load_result
from media_house.errors import NotFoundError, ValidationError
from media_house.normalization import canonical_text, normalize_token
from media_house.store import MediaHouseStore
from media_house.timeutil import parse_utc_timestamp, utc_now

from .adapters.outreach import (
    AdapterError,
    DeliveryRequest,
    OutreachAdapter,
    build_adapter,
)
from .db import AuthStore
from .throttle import LoginThrottle

# Discovery is operator-authorized because each job may make one Overpass POST.
# The queued job is that explicit authorization; no second approval token exists.
DISCOVERER = "autonomous-discovery-job"


def discover_leads(
    payload: dict[str, Any],
    *,
    store: MediaHouseStore,
    discoverer: Callable[..., DiscoveryResult] = discover,
) -> dict[str, Any]:
    """Run bounded OSM discovery, then normalize/score/dedupe/upsert prospects.

    ``result_file`` uses the existing discovery JSON adapter, so file-backed
    jobs are offline. Without it, exactly one network POST is permitted by the
    queued operator's authorization. All import logic remains in
    ``import_discovery`` / ``MediaHouseStore.import_csv``.
    """
    if isinstance(payload.get("result_file"), str):
        result = load_result(Path(payload["result_file"]))
    else:
        config = DiscoveryConfig(
            bbox=BoundingBox.parse(payload["bbox"]),
            geography=payload["geography"],
            filters=tuple(CategoryFilter.parse(item) for item in payload["filters"]),
            max_results=int(payload.get("max_results", 25)),
            endpoint=payload.get("endpoint", DEFAULT_ENDPOINT),
            timeout=int(payload.get("timeout", 25)),
            cache_dir=Path(payload.get("cache_dir", ".media_house/discovery-cache")),
            cache_ttl=int(payload.get("cache_ttl", 86400)),
        )
        result = discoverer(config, confirm_network=True)
    summary = import_discovery(result, store.database, confirm_import=True, researcher=DISCOVERER)
    counts = summary["counts"]
    return {
        "result": result.as_dict(),
        "send_performed": False,
        "geography": result.plan.config.geography,
        "discovered": counts["discovered"],
        "new_leads": counts["new_leads"],
        "duplicate_records": counts["duplicate_records"],
        "store_import": summary["store_import"],
    }


def prepare_outreach_drafts(
    payload: dict[str, Any],
    *,
    store: MediaHouseStore,
    company_id: int | None,
) -> dict[str, Any]:
    """Draft outreach for eligible scored prospects, never sending or approving."""
    limit = int(payload.get("limit", 25))
    if limit < 1:
        raise ValidationError("limit must be positive")
    existing = {draft["prospect_id"] for draft in store.list_drafts(company_id=company_id)}
    created: list[int] = []
    skipped: list[dict[str, Any]] = []
    for prospect in store.list_prospects(company_id=company_id):
        if len(created) >= limit:
            break
        if prospect["id"] in existing or normalize_token(prospect["verified_status"]) != "verified":
            continue
        permission = normalize_token(prospect["channel_permission_status"])
        if (
            prospect["opt_out"]
            or permission not in {"granted", "not_required_confirmed"}
            or normalize_token(prospect["contact_channel"]) in {"unknown", ""}
        ):
            skipped.append({"prospect_id": prospect["id"], "reason": "permission_unknown_or_denied"})
            continue
        if int(prospect["fit_score"]) > 0:
            channel = normalize_token(prospect["contact_channel"]) or "unknown"
            subject = f"Introduction to Media House for {prospect['company_name']}"
            content = (
                f"Hello {prospect['contact_name']},\n\n"
                f"Draft prepared from public source research about {prospect['company_name']} "
                f"in {prospect['region']}. Customer need is unconfirmed. A human must review "
                f"and approve this draft before any send.\n\nRegards,\nMedia House"
            )
            try:
                draft = store.create_outreach_draft(
                    prospect["id"],
                    channel=channel,
                    content=content,
                    subject=subject,
                    created_by=DISCOVERER,
                    company_id=company_id,
                )
            except (NotFoundError, ValidationError) as exc:
                skipped.append({"prospect_id": prospect["id"], "reason": str(exc)})
            else:
                created.append(draft["id"])
        else:
            skipped.append({"prospect_id": prospect["id"], "reason": "unscored"})
    return {
        "drafts_created": len(created),
        "draft_ids": created,
        "skipped": skipped,
        "send_performed": False,
        "approval_required": True,
    }


class OutreachBlocked(Exception):
    """Raised internally when the pre-send safety re-check fails."""


def send_approved_outreach(
    payload: dict[str, Any],
    *,
    store: MediaHouseStore,
    company_id: int | None,
    adapter_factory: Callable[..., OutreachAdapter] = build_adapter,
    settings: Any = None,
) -> dict[str, Any]:
    """Deliver one approved draft through the configured adapter.

    The draft's approval is re-verified immediately before sending, together
    with permission, opt-out state and a usable destination. Any failed check
    records a ``blocked`` delivery and sends nothing. A draft that already has
    a queued/sent/dry-run delivery is never sent twice.
    """
    draft_id = int(payload["draft_id"])
    draft = store.get_draft(draft_id, company_id=company_id)
    if draft["approved_at"] is None:
        raise ValidationError(f"outreach draft {draft_id} is not approved")
    channel = normalize_token(draft["channel"]) or "unknown"

    delivery, created = store.open_delivery(
        draft_id=draft_id,
        company_id=draft.get("prospect_company_id") or company_id,
        prospect_id=draft["prospect_id"],
        channel=channel,
        provider="pending",
    )
    if not created:
        return {
            "draft_id": draft_id,
            "delivery_id": delivery["id"],
            "status": delivery["status"],
            "send_performed": False,
            "already_handled": True,
        }

    def block(reason: str) -> dict[str, Any]:
        store.update_delivery(delivery["id"], status="blocked", error=reason)
        return {
            "draft_id": draft_id,
            "delivery_id": delivery["id"],
            "status": "blocked",
            "reason": reason,
            "send_performed": False,
        }

    destination = _destination_for(draft, channel)
    if destination is None:
        return block(f"no valid {channel} destination recorded")

    problems = store._approval_problems(
        {
            "opt_out": 1 if draft["opt_out"] else (0 if draft["opt_out"] is False else None),
            "channel_permission_status": draft["channel_permission_status"],
            "contact_channel": draft["contact_channel"],
            "channel": draft["channel"],
            "lead_status": draft["lead_status"],
        }
    )
    if problems:
        return block("; ".join(problems))

    mode = getattr(settings, "outreach_mode", "dry_run")
    try:
        adapter = adapter_factory(
            mode=mode,
            channel=channel,
            smtp_host=getattr(settings, "smtp_host", ""),
            smtp_port=getattr(settings, "smtp_port", 587),
            smtp_username=getattr(settings, "smtp_username", ""),
            smtp_password=getattr(settings, "smtp_password", ""),
            smtp_from=getattr(settings, "smtp_from", ""),
            smtp_use_tls=getattr(settings, "smtp_use_tls", True),
            webhook_url=getattr(settings, "outreach_webhook_url", ""),
            webhook_secret=getattr(settings, "outreach_webhook_secret", ""),
        )
    except AdapterError as exc:
        store.update_delivery(delivery["id"], status="blocked", error=str(exc)[:500])
        return {
            "draft_id": draft_id,
            "delivery_id": delivery["id"],
            "status": "blocked",
            "reason": f"outreach adapter is not configured: {exc}",
            "send_performed": False,
        }

    store.update_delivery(delivery["id"], provider=adapter.name)

    request = DeliveryRequest(
        draft_id=draft_id,
        prospect_id=draft["prospect_id"],
        channel=channel,
        destination=destination,
        subject=draft["subject"],
        body=draft["content"],
        company_name=draft.get("company_name", ""),
    )
    try:
        result = adapter.send(request)
    except AdapterError as exc:
        store.update_delivery(delivery["id"], status="blocked", error=str(exc)[:500])
        return {
            "draft_id": draft_id,
            "delivery_id": delivery["id"],
            "status": "blocked",
            "reason": f"outreach adapter is not configured: {exc}",
            "send_performed": False,
        }

    if result.status == "failed":
        store.update_delivery(
            delivery["id"], status="failed", error=result.error or "delivery failed"
        )
        raise ValidationError(f"outreach delivery failed: {result.error or 'unknown error'}")

    store.update_delivery(
        delivery["id"],
        status=result.status,
        provider_message_id=result.provider_message_id,
        sent_at=utc_now() if result.status == "sent" else None,
    )
    return {
        "draft_id": draft_id,
        "delivery_id": delivery["id"],
        "status": result.status,
        "provider": result.provider,
        "provider_message_id": result.provider_message_id,
        "send_performed": result.status == "sent",
    }


def _destination_for(draft: dict[str, Any], channel: str) -> str | None:
    """Return a usable address for the channel, or None when there is none."""
    if channel == "email":
        address = canonical_text(draft.get("contact_email") or "")
        if address and "@" in address and " " not in address:
            return address
        return None
    phone = canonical_text(draft.get("contact_phone") or "")
    digits = "".join(character for character in phone if character.isdigit() or character == "+")
    if len(digits) >= 8:
        return digits
    return None


def prune_audit_logs(
    payload: dict[str, Any],
    *,
    auth: AuthStore,
    login_email_throttle: LoginThrottle,
    login_ip_throttle: LoginThrottle,
) -> dict[str, Any]:
    """Call the existing audit retention helpers with a validated cutoff."""
    before = parse_utc_timestamp(payload["before"], field_name="before")
    return {
        "before": before,
        "auth_rows_deleted": auth.prune_audit(before=before),
        "email_throttle_rows_deleted": login_email_throttle.prune_audit(before=before),
        "ip_throttle_rows_deleted": login_ip_throttle.prune_audit(before=before),
    }
