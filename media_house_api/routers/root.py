"""Root / API-info endpoint."""

from __future__ import annotations

from fastapi import APIRouter

router = APIRouter()


@router.get("/", status_code=200)
def root() -> dict:
    return {
        "service": "Media House API",
        "version": "0.1.0",
        "docs": "/docs",
        "openapi": "/openapi.json",
        "endpoints": {
            "auth": ["/auth/register", "/auth/login", "/auth/me", "/auth/revoke", "/auth/reset-password"],
            "crm": ["/companies", "/prospects", "/outreach-drafts", "/service-packages", "/audit-events"],
            "actions": [
                "/prospects/{id}/status",
                "/prospects/{id}/evidence",
                "/leads/import",
            ],
        },
    }
