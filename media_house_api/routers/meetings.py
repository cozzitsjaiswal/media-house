"""Customer meeting record endpoints.

Minimal meeting-record feature consistent with the current architecture:
tenant-scoped meetings with a small status lifecycle (SCHEDULED -> COMPLETED,
CANCELLED, NO_SHOW). No calendar, email, or messaging calls.
"""

from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends

from media_house.errors import NotFoundError
from media_house.store import MediaHouseStore

from ..deps import get_store, operator_only, viewer_or_above
from ..exceptions import bad_request, forbidden, not_found

router = APIRouter()

_UPDATABLE_FIELDS = frozenset({"title", "scheduled_at", "timezone", "agenda", "notes"})

# Meeting timezones are validated against the IANA database. Fail at import
# when the host has none, rather than falling back to the machine's local zone.
try:
    ZoneInfo("UTC")
except ZoneInfoNotFoundError as exc:  # pragma: no cover - host dependent
    raise RuntimeError(
        "Media House requires IANA timezone data (system tzdata, or the 'tzdata' package)"
    ) from exc


def _parse_iso_datetime(value: str) -> str:
    """Validate an ISO-8601 datetime and return it normalized to UTC ``...Z``.

    The input must carry a ``Z``/offset; a naive value is rejected rather than
    silently interpreted in the host's timezone.
    """
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (TypeError, ValueError) as exc:
        raise bad_request("invalid_value", f"scheduled_at must be a valid ISO-8601 datetime: {value!r}") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise bad_request(
            "invalid_value",
            "scheduled_at must include a UTC offset or 'Z'; naive datetimes are not accepted",
            errors=["naive_datetime"],
        )
    return parsed.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@router.post("/meetings", status_code=201)
def create_meeting(
    payload: dict,
    current: dict = Depends(operator_only()),
    store: MediaHouseStore = Depends(get_store),
) -> dict:
    company_id = current.get("company_id")
    if company_id is None:
        raise forbidden("cross_tenant_scope", "creating a meeting requires a company scope")
    fields = _validated_create(payload)
    _prospect_or_404(fields["prospect_id"], store, company_id)
    created_by = current.get("name") or current.get("email") or "unknown"
    return store.create_meeting(
        company_id=company_id,
        **fields,
        created_by=created_by,
    )


@router.get("/meetings")
def list_meetings(
    prospect_id: int | None = None,
    current: dict = Depends(viewer_or_above()),
    store: MediaHouseStore = Depends(get_store),
) -> list[dict]:
    company_id = current.get("company_id")
    if company_id is None:
        raise forbidden("cross_tenant_scope", "meetings require a company scope")
    if prospect_id is not None:
        _prospect_or_404(prospect_id, store, company_id)
    return store.list_meetings(company_id=company_id, prospect_id=prospect_id)


@router.get("/meetings/{meeting_id}")
def get_meeting(
    meeting_id: int,
    current: dict = Depends(viewer_or_above()),
    store: MediaHouseStore = Depends(get_store),
) -> dict:
    return _meeting_for_company(meeting_id, current, store)


@router.patch("/meetings/{meeting_id}")
def update_meeting(
    meeting_id: int,
    payload: dict,
    current: dict = Depends(operator_only()),
    store: MediaHouseStore = Depends(get_store),
) -> dict:
    _meeting_for_company(meeting_id, current, store)
    changes = _validated_changes(payload)
    updated_by = current.get("name") or current.get("email") or "unknown"
    return store.update_meeting(meeting_id, **changes, created_by=updated_by)


@router.post("/meetings/{meeting_id}/cancel")
def cancel_meeting(
    meeting_id: int,
    current: dict = Depends(operator_only()),
    store: MediaHouseStore = Depends(get_store),
) -> dict:
    _meeting_for_company(meeting_id, current, store)
    return store.cancel_meeting(meeting_id, company_id=current.get("company_id"))


@router.post("/meetings/{meeting_id}/complete")
def complete_meeting(
    meeting_id: int,
    current: dict = Depends(operator_only()),
    store: MediaHouseStore = Depends(get_store),
) -> dict:
    _meeting_for_company(meeting_id, current, store)
    return store.complete_meeting(meeting_id, company_id=current.get("company_id"))


@router.post("/meetings/{meeting_id}/no-show")
def no_show_meeting(
    meeting_id: int,
    current: dict = Depends(operator_only()),
    store: MediaHouseStore = Depends(get_store),
) -> dict:
    _meeting_for_company(meeting_id, current, store)
    return store.no_show_meeting(meeting_id, company_id=current.get("company_id"))


def _meeting_for_company(meeting_id: int, current: dict, store: MediaHouseStore) -> dict:
    """Return the meeting only when the caller's company owns it.

    Ownership is the meeting's own ``company_id``, which survives deletion of
    the prospect. Rows with no attributable company (legacy data) are never
    guessed into a tenant and stay invisible.
    """
    company_id = current.get("company_id")
    if company_id is None:
        raise forbidden("cross_tenant_scope", "meeting access requires a company scope")
    try:
        meeting = store.get_meeting(meeting_id)
    except NotFoundError:
        raise not_found("meeting_not_found", "meeting not found") from None
    if meeting.get("company_id") is None or meeting["company_id"] != company_id:
        raise not_found("meeting_not_found", "meeting not found")
    return meeting


def _prospect_or_404(prospect_id: int | None, store: MediaHouseStore, company_id: int | None = None) -> dict:
    """Return the prospect; 404 when it is missing or owned by another company."""
    try:
        prospect = store.get_prospect(prospect_id)
    except NotFoundError:
        raise not_found("meeting_not_found", "prospect not found") from None
    if company_id is not None and prospect.get("company_id") != company_id:
        raise not_found("meeting_not_found", "prospect not found")
    return prospect


def _clean_title(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise bad_request("invalid_value", "title must be a non-empty string", errors=["invalid_title"])
    return value.strip()


def _clean_scheduled_at(value: object) -> str:
    if not isinstance(value, str):
        raise bad_request("invalid_value", "scheduled_at must be an ISO-8601 datetime string", errors=["invalid_scheduled_at"])
    return _parse_iso_datetime(value)


def _clean_timezone(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise bad_request("invalid_value", "timezone must be a non-empty IANA timezone name", errors=["invalid_timezone"])
    name = value.strip()
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise bad_request(
            "invalid_value",
            f"timezone must be an IANA timezone name such as 'Asia/Kolkata', got {name!r}",
            errors=["invalid_timezone"],
        ) from exc
    return name


def _clean_text(field_name: str, value: object) -> str:
    if not isinstance(value, str):
        raise bad_request("invalid_value", f"{field_name} must be a string", errors=[f"invalid_{field_name}"])
    return value


def _validated_create(payload: dict) -> dict:
    """Validate a create body, returning normalized field values.

    Missing or wrongly typed input is a 400 here, before the store is touched,
    instead of surfacing as a 500 from SQLite.
    """
    prospect_id = payload.get("prospect_id")
    if isinstance(prospect_id, bool) or not isinstance(prospect_id, int) or prospect_id <= 0:
        raise bad_request("invalid_value", "prospect_id must be a positive integer", errors=["invalid_prospect_id"])
    if "scheduled_at" not in payload:
        raise bad_request("missing_field", "scheduled_at is required", errors=["missing_field"])
    return {
        "prospect_id": prospect_id,
        "title": _clean_title(payload.get("title")),
        "scheduled_at": _clean_scheduled_at(payload["scheduled_at"]),
        "timezone": _clean_timezone(payload.get("timezone", "UTC")),
        "agenda": _clean_text("agenda", payload.get("agenda") or ""),
        "notes": _clean_text("notes", payload.get("notes") or ""),
    }


def _validated_changes(payload: dict) -> dict:
    """Validate a PATCH body before any write happens.

    Status is deliberately not patchable: lifecycle moves go through
    ``/cancel``, ``/complete`` and ``/no-show`` so their rules cannot be
    bypassed. Unknown or non-updatable fields, blank titles, malformed
    datetimes and bad timezones are 400s before any write.
    """
    if not payload:
        raise bad_request("invalid_value", "provide at least one of title, scheduled_at, timezone, agenda, notes")
    if "status" in payload:
        raise bad_request(
            "invalid_value",
            "status cannot be changed with PATCH; use /cancel, /complete or /no-show",
            errors=["status_not_patchable"],
        )
    unknown = sorted(set(payload) - _UPDATABLE_FIELDS)
    if unknown:
        raise bad_request("invalid_value", f"fields not updatable: {', '.join(unknown)}", errors=["unsupported_field"])

    changes: dict = {}
    if "title" in payload:
        changes["title"] = _clean_title(payload["title"])
    if "scheduled_at" in payload:
        changes["scheduled_at"] = _clean_scheduled_at(payload["scheduled_at"])
    if "timezone" in payload:
        changes["timezone"] = _clean_timezone(payload["timezone"])
    for field_name in ("agenda", "notes"):
        if field_name in payload:
            changes[field_name] = _clean_text(field_name, payload[field_name])
    return changes
