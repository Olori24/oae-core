"""Latency/security/mobile slice: landing cache+ETag, COOP/CORP, 44px<=760."""
from pathlib import Path

from fastapi.testclient import TestClient

from oae.api.app import app

ROOT = Path(__file__).resolve().parents[1]

def test_landing_etag_304_and_security_headers():
    client = TestClient(app)
    first = client.get("/")
    assert first.status_code == 200
    etag = first.headers["etag"]
    assert "?v=" in first.text  # assets still content-versioned
    assert first.headers["cross-origin-opener-policy"] == "same-origin"
    assert first.headers["cross-origin-resource-policy"] == "same-origin"
    second = client.get("/", headers={"If-None-Match": etag})
    assert second.status_code == 304
    assert second.content == b""

def test_mobile_touch_targets_up_to_760():
    css = (ROOT / "frontend/app.css").read_text()
    assert "@media(max-width:760px){.button{min-height:44px}.nav-item{min-height:44px}" in css
