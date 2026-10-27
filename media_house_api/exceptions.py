"""API exceptions and a single JSON error envelope.

Every error returns the same shape so clients can branch on a machine-readable
code without parsing prose::

    {"code": "...", "message": "...", "errors": [...]}
"""

from __future__ import annotations

from fastapi import HTTPException, status


class ApiError(HTTPException):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        status_code: int = status.HTTP_400_BAD_REQUEST,
        errors: list[str] | None = None,
    ) -> None:
        super().__init__(
            status_code=status_code,
            detail={"code": code, "message": message, "errors": errors or []},
        )


def bad_request(code: str, message: str, errors: list[str] | None = None) -> ApiError:
    return ApiError(code, message, status_code=status.HTTP_400_BAD_REQUEST, errors=errors)


def unauthorized(code: str, message: str) -> ApiError:
    return ApiError(code, message, status_code=status.HTTP_401_UNAUTHORIZED)


def forbidden(code: str, message: str) -> ApiError:
    return ApiError(code, message, status_code=status.HTTP_403_FORBIDDEN)


def not_found(code: str, message: str) -> ApiError:
    return ApiError(code, message, status_code=status.HTTP_404_NOT_FOUND)


def conflict(code: str, message: str) -> ApiError:
    return ApiError(code, message, status_code=status.HTTP_409_CONFLICT)
