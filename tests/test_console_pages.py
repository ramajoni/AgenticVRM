"""The console's page and assets, and the brand images (static/brand) - no network."""
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from vrm.console import pages

STATIC = Path(__file__).resolve().parents[1] / "static"


def client():
    app = FastAPI()
    app.include_router(pages.make_router("ck", STATIC / "console"))
    return TestClient(app)


def test_the_logo_is_served_and_nothing_else_from_outside_the_brand_folder():
    c = client()
    r = c.get("/static/brand/ajoni-logo.png")
    assert r.status_code == 200 and r.headers["content-type"] == "image/png" and r.content[:8] == b"\x89PNG\r\n\x1a\n"
    assert "max-age" in r.headers["cache-control"]
    for bad in ("/static/brand/..%2Fchat.html", "/static/brand/missing.png", "/static/brand/..%2F..%2F.env"):
        assert c.get(bad).status_code == 404, bad


def test_the_console_page_uses_the_ajoni_logo_and_inter():
    page = client().get("/console").text
    assert 'src="/static/brand/ajoni-logo.png"' in page and "family=Inter" in page
