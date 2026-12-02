"""The console's page and its scripts and styles (static/console). Its data comes from vrm/console/api.py."""
from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import HTMLResponse, Response

TYPES = {".js": "text/javascript", ".css": "text/css"}
IMAGES = {".png": "image/png", ".svg": "image/svg+xml"}  # static/brand: the Ajoni logo
NO_CACHE = {"Cache-Control": "no-cache"}  # after an update, the next load is the new console, not a stale copy


def make_router(console_key: str, folder: Path) -> APIRouter:
    r = APIRouter()

    @r.get("/console", response_class=HTMLResponse)
    async def console_page() -> HTMLResponse:
        if not console_key:
            raise HTTPException(503, "Set CONSOLE_KEY to enable the console.")
        return HTMLResponse((folder / "index.html").read_text(encoding="utf-8"), headers=NO_CACHE)

    @r.get("/static/console/{name}")
    async def console_asset(name: str) -> Response:
        path = (folder / name).resolve()
        if path.parent != folder.resolve() or path.suffix not in TYPES or not path.exists():
            raise HTTPException(404)
        return Response(path.read_text(encoding="utf-8"), media_type=TYPES[path.suffix], headers=NO_CACHE)

    @r.get("/static/brand/{name}")
    async def brand_asset(name: str) -> Response:
        brand = (folder.parent / "brand").resolve()
        path = (brand / name).resolve()
        if path.parent != brand or path.suffix not in IMAGES or not path.exists():
            raise HTTPException(404)
        return Response(path.read_bytes(), media_type=IMAGES[path.suffix], headers={"Cache-Control": "max-age=86400"})

    return r
