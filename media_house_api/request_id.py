"""Per-request correlation IDs.

The ID lives in a :class:`contextvars.ContextVar` so any log line written while
serving a request can carry it without threading it through every call. The
middleware installs it, and the response echoes it via ``X-Request-ID`` so an
operator can match a user-visible failure to its log lines.

A client-supplied ``X-Request-ID`` is honoured only when it is a plausible ID:
it ends up in log output, so an unbounded or control-character-laden value would
let a caller corrupt or bloat the logs. Anything else is replaced.
"""

from __future__ import annotations

import re
import uuid
from contextvars import ContextVar

HEADER = "X-Request-ID"

_current: ContextVar[str | None] = ContextVar("request_id", default=None)

# Printable, bounded, and safe to concatenate into a log line.
_VALID = re.compile(r"^[A-Za-z0-9._:-]{8,128}$")


def new_id() -> str:
    """Return a fresh correlation ID."""
    return uuid.uuid4().hex


def current_id() -> str | None:
    """Return the ID of the request being served, if any."""
    return _current.get()


def set_id(value: str | None) -> str:
    """Normalise ``value`` and install it as the current request ID."""
    candidate = (value or "").strip()
    request_id = candidate if _VALID.match(candidate) else new_id()
    _current.set(request_id)
    return request_id


def reset() -> None:
    """Clear the current ID so it cannot leak into unrelated work."""
    _current.set(None)
