"""Static files of the browser client. The data comes from the media API
routers, which __main__._build_web_client_app() mounts at /api/v1 behind
TailscaleIdentityMiddleware instead of the token check."""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import Response

router = APIRouter()

_STATIC = Path(__file__).parent / "static"

# An explicit list, not StaticFiles: nothing in the package directory is
# served unless it's named here.
_FILES = {
    "index.html": "text/html; charset=utf-8",
    "app.js": "text/javascript; charset=utf-8",
    "app.css": "text/css; charset=utf-8",
    "manifest.webmanifest": "application/manifest+json",
    "icon-192.png": "image/png",
    "icon-512.png": "image/png",
    "apple-touch-icon.png": "image/png",
}
_CACHE = {name: (_STATIC / name).read_bytes() for name in _FILES}


def _serve(name: str) -> Response:
    # no-cache = revalidate each load, so a portal upgrade shows up on the
    # next open of the home-screen app rather than whenever Safari feels like it.
    return Response(_CACHE[name], media_type=_FILES[name], headers={"Cache-Control": "no-cache"})


@router.get("/")
async def index() -> Response:
    return _serve("index.html")


@router.get("/{name}")
async def static_file(name: str) -> Response:
    if name not in _FILES:
        raise HTTPException(status_code=404)
    return _serve(name)
