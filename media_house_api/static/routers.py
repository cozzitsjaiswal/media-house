"""Static Web UI routes.

The UI is served directly by FastAPI from local files. It uses only standard
browser APIs, so there is no Node/npm build step and no runtime dependency
beyond the API itself. API routes and the existing JSON root endpoint are not
modified here.
"""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse

STATIC_DIR = Path(__file__).resolve().parent

router = APIRouter()

_CONTENT_TYPES = {
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
    ".json": "application/json",
    ".map": "application/json",
    ".png": "image/png",
    ".woff2": "font/woff2",
}

_SATELLITE_HEADERS = {
    # Asset URLs are not content-hashed, so a long max-age can pin a stale
    # script after a fix ships. Revalidate instead; FileResponse supplies the
    # ETag/Last-Modified that makes the recheck a 304.
    "Cache-Control": "no-cache",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}


def _html(name: str) -> FileResponse:
    path = STATIC_DIR / name
    if not path.is_file():
        raise HTTPException(status_code=404, detail=f"{name} not found")
    return FileResponse(
        path,
        media_type="text/html; charset=utf-8",
        headers={
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
            "X-Frame-Options": "DENY",
            "Content-Security-Policy": (
                "default-src 'self'; script-src 'self'; style-src 'self'; "
                "img-src 'self' data:; connect-src 'self'; form-action 'self'; "
                "frame-ancestors 'none'; base-uri 'none'; object-src 'none'"
            ),
        },
    )


@router.get("/app", include_in_schema=False)
def operator_app() -> FileResponse:
    return _html("app.html")


@router.get("/portal", include_in_schema=False)
def client_portal() -> FileResponse:
    return _html("portal.html")


@router.get("/assets/{asset_path:path}", include_in_schema=False)
def asset(asset_path: str) -> FileResponse:
    # asset_path is relative to the assets/ directory, e.g. css/app.css.
    parts = Path(asset_path).parts
    if not parts or any(part in {".", ".."} or part.startswith("/") for part in parts):
        raise HTTPException(status_code=404, detail="asset not found")
    assets_dir = (STATIC_DIR / "assets").resolve()
    path = (assets_dir / Path(*parts)).resolve()
    if assets_dir not in path.parents or not path.is_file():
        raise HTTPException(status_code=404, detail="asset not found")
    media_type = _CONTENT_TYPES.get(path.suffix.lower(), "application/octet-stream")
    return FileResponse(path, media_type=media_type, headers=_SATELLITE_HEADERS)
