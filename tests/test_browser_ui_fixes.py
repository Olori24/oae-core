"""Regression tests for live-browser UI defects (contrast, i18n, search, mobile)."""
from pathlib import Path

from fastapi.testclient import TestClient

from oae.api.app import app
from oae.api.config import settings

ROOT = Path(__file__).resolve().parents[1]
COMMAND_CSS = (ROOT / "frontend/command.css").read_text()
COMMAND_JS = (ROOT / "frontend/command.js").read_text()
I18N_JS = (ROOT / "frontend/i18n.js").read_text()
RUNTIME_JS = (ROOT / "frontend/multilingual-runtime.js").read_text()


def test_continuity_and_history_controls_are_dark_on_dark():
    # White surfaces + near-white dark-theme ink caused white-on-white text.
    assert ".oae-continuity-button{background:#0c2115;color:#dff7e8" in COMMAND_CSS
    assert ".oae-continuity-bar{background:#091a10" in COMMAND_CSS
    assert ".oae-history-search{background:#0b1d13;color:#e6f3eb" in COMMAND_CSS
    assert ".oae-session-row .oae-session.is-current{background:#12301d" in COMMAND_CSS
    assert ".oae-language-select{" in COMMAND_CSS


def test_english_restore_and_footer_i18n():
    # Returning to English must replace the translated text, not skip it.
    assert "translated !== original" not in RUNTIME_JS
    assert "node.nodeValue.trim() !== translated" in RUNTIME_JS
    for source in ("OAE · Controlled beta", "Read-only repository analysis",
                   "Understand · Verify · Record", "Sign out"):
        assert source in I18N_JS


def test_mobile_drawer_signout_and_mode_persistence():
    assert 'id="oae-menu-toggle"' in COMMAND_JS
    assert 'id="oae-signout"' in COMMAND_JS
    assert ".oae-command-sidebar.is-open{transform:none}" in COMMAND_CSS
    assert 'const MODE_KEY = "oae.mode"' in COMMAND_JS
    assert "persistMode(state.mode)" in COMMAND_JS
    # New project gives visible feedback on cancel, busy, success and error.
    assert "New project cancelled" in COMMAND_JS
    assert 'button.textContent = "Creating…"' in COMMAND_JS


def test_conversation_search_no_match_returns_empty(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "database_url", f"sqlite:///{tmp_path/'search.db'}")
    client = TestClient(app)
    created = client.post("/v1/tenants", json={"name": "search"})
    assert created.status_code == 201, created.text
    headers = {"Authorization": f"Bearer {created.json()['api_key']}"}
    conv = client.post("/v1/conversations", headers=headers, json={"title": "Alpha session"})
    assert conv.status_code == 201, conv.text
    no_match = client.get("/v1/history/conversations", headers=headers,
                          params={"q": "zzz-no-such-conversation-zzz"})
    assert no_match.status_code == 200, no_match.text
    assert no_match.json() == []
    wildcard = client.get("/v1/history/conversations", headers=headers, params={"q": "%_"})
    assert wildcard.status_code == 200 and wildcard.json() == []
    match = client.get("/v1/history/conversations", headers=headers, params={"q": "alpha"})
    assert match.status_code == 200 and len(match.json()) == 1


def test_index_assets_are_content_versioned():
    # Platform static layer caches /assets/* for hours; versioned URLs are
    # how UI fixes reach returning browsers.
    client = TestClient(app)
    html = client.get("/").text
    for asset in ("app.css", "command.css", "command.js", "i18n.js", "app.js"):
        assert f"/assets/{asset}?v=" in html, asset
    sw = (ROOT / "frontend/sw.js").read_text()
    assert "oae-core-shell-v15" in sw
    # Explicit saved mode wins over restored conversation mode; GET retries.
    assert "localStorage.getItem(MODE_KEY) ? savedMode()" in COMMAND_JS
    assert "[408, 425, 429, 500, 502, 503, 504].includes(response.status)" in COMMAND_JS
    assert "class ApiError" in COMMAND_JS


def test_history_empty_search_returns_200(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "database_url", f"sqlite:///{tmp_path}/empty.db")
    client = TestClient(app)
    created = client.post("/v1/tenants", json={"name": "empty-search"})
    headers = {"Authorization": f"Bearer {created.json()['api_key']}"}
    client.post("/v1/conversations", headers=headers, json={"title": "Alpha"})
    for params in ({}, {"q": ""}, {"q": "   "}):
        r = client.get("/v1/history/conversations", headers=headers, params=params)
        assert r.status_code == 200, r.text


def test_mobile_drawer_has_escape_routes_and_persistence():
    # CEO phone screenshot: drawer covered screen with no way back.
    for marker in ('id="oae-drawer-close"', 'id="oae-drawer-backdrop"',
                   'aria-controls="oae-command-sidebar"', "closeDrawer",
                   '"Escape"', '"popstate"', "touchstart", "touchend",
                   "dx < -48", "setDrawer(false)"):
        assert marker in COMMAND_JS, marker
    # Selecting a conversation or starting a new one closes the drawer.
    assert "closeDrawer(); await openSession" in COMMAND_JS
    assert "closeDrawer(); await createSession" in COMMAND_JS
    # Backdrop + close button only on mobile; scroll locked while open.
    assert ".oae-drawer-backdrop[hidden]{display:none}" in COMMAND_CSS
    assert "body.oae-drawer-open{overflow:hidden}" in COMMAND_CSS
    # Persistence: conversation, mode and project survive reload.
    assert 'localStorage.setItem(SESSION_KEY, state.conversation.id)' in COMMAND_JS
    assert 'localStorage.getItem(SESSION_KEY)' in COMMAND_JS
    assert 'localStorage.setItem("oae.active_project", id)' in COMMAND_JS


def test_detailed_prompt_brief_is_specific_and_build_ready():
    from oae.core.product_builder import _fallback
    brief = _fallback(
        "Build a premium booking app for a solar installation business: "
        "instant quote calculator by home size and panels, booking form with "
        "date picker, customer list with reminder status, and an admin "
        "dashboard with revenue and upcoming jobs. Mobile-first.")
    assert brief.product_name == "Solar Booking Studio"
    assert brief.build_ready and brief.missing == []
    assert any("quote" in w.lower() for w in brief.core_workflows)
    assert "Customer" in brief.entities and brief.notifications


def test_preview_is_working_app_not_brief_render():
    from oae.api.prompt_missions import render_preview_html
    from oae.core.product_builder import _fallback
    brief = _fallback("Build a premium booking app for a solar business: "
                      "quote calculator, booking form, dashboard")
    html = render_preview_html(
        {"name": brief.product_name, "prompt": "x<script>alert(1)</script>",
         "brief": brief.to_dict()},
        {"file_count": 10, "manifest_sha256": "abc",
         "generation": {"readiness_score": 100, "status": "production_candidate"}})
    for marker in ("Instant quote calculator", "Book an installation",
                   "Admin dashboard", "localStorage", "bookingForm"):
        assert marker in html, marker
    assert "<script>alert(1)</script>" not in html


def test_connected_tools_visible_in_advanced():
    """Chat mount hides workspace-layout, so Advanced must carry tools itself."""
    command = (ROOT / "frontend" / "command.js").read_text()
    css = (ROOT / "frontend" / "command.css").read_text()
    assert "oae-tools-bar" in command
    assert 'id="oae-tool-kind"' in command
    for kind in ("github", "vercel", "mcp_http", "http_api", "web"):
        assert f'value="{kind}"' in command
    assert "/v1/tool-connections" in command
    assert "loadConnectedTools" in command
    assert "#oae-command-center:not(.show-advanced) .oae-tools-bar" in css
