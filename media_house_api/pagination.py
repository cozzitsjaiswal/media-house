"""Shared cursor pagination for administrative listing endpoints.

Every list is ordered by ``id`` and bounded by ``limit``; the cursor is the
last id the caller received, so a page is stable under inserts and needs no
offset scan. Callers keep control of their SQL filters and payload shaping.
"""

from __future__ import annotations

from dataclasses import dataclass

from fastapi import Query

from .exceptions import bad_request
from .security import DEFAULT_PAGE_SIZE, MAX_PAGE_SIZE


@dataclass(frozen=True)
class PageParams:
    limit: int
    after: int | None


def page_params(
    limit: int = Query(default=DEFAULT_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE),
    after: int | None = Query(default=None, ge=1),
) -> PageParams:
    return PageParams(limit=limit, after=after)


def paginate(rows: list[dict], params: PageParams) -> dict:
    """Shape ``limit + 1`` rows into one page with an opaque id cursor.

    ``rows`` must already be sorted by ``id`` in the desired direction. The
    cursor is the last id on the page, and ``has_more`` tells the caller to
    fetch the next one.
    """
    page = rows[: params.limit]
    has_more = len(rows) > params.limit
    return {
        "items": page,
        "next_cursor": page[-1]["id"] if has_more and page else None,
        "has_more": has_more,
    }


def parse_cursor(value: str | None) -> int | None:
    """Parse a string cursor from an export request, rejecting junk uniformly."""
    if value is None:
        return None
    try:
        parsed = int(value)
    except ValueError:
        raise bad_request("invalid_cursor", "cursor must be an integer id") from None
    if parsed < 1:
        raise bad_request("invalid_cursor", "cursor must be a positive integer id")
    return parsed
