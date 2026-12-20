"""Design-skills slice: mobile floating-pill tab bar, anti-slop rules.

CEO direction: apply the app-tab-bars / Impeccable / OpenDesign skills to
OAE. The bar must hold at most five labelled destinations, each wired to
a real surface (no dead buttons), with 44px+ targets, an active state
that reads without colour alone, safe-area padding, and a layout that
never covers the composer. Preview sheet and history drawer keep their
escape routes and open above the bar.
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
COMMAND_JS = (ROOT / "frontend/command.js").read_text()
COMMAND_CSS = (ROOT / "frontend/command.css").read_text()
PM_JS = (ROOT / "frontend/prompt-mission.js").read_text()
PM_CSS = (ROOT / "frontend/prompt-mission.css").read_text()
INDEX_HTML = (ROOT / "frontend/index.html").read_text()

TABS = re.findall(r'class="oae-tab[^"]*" data-tab="(\w+)"', COMMAND_JS)


def test_at_most_five_labelled_destinations():
    assert TABS == ["chat", "history", "preview", "tools", "more"]
    assert len(TABS) <= 5
    for label in ("Chat", "History", "Preview", "Tools", "More"):
        assert f"<span>{label}</span>" in COMMAND_JS
    assert '<nav class="oae-tabbar" aria-label="Workspace">' in COMMAND_JS
    # Authored SVG icons, not unicode glyphs/emoji standing in for icons.
    tabbar = COMMAND_JS.split('class="oae-tabbar"')[1].split("</nav>")[0]
    assert tabbar.count('<svg viewBox="0 0 24 24"') == 5


def test_every_destination_is_a_real_surface():
    # Chat: back to the conversation, overlays closed.
    assert 'name === "chat"' in COMMAND_JS
    assert "oae-chat-stage" in COMMAND_JS
    # History: the real drawer, which carries the real conversation search.
    assert 'name === "history"' in COMMAND_JS
    assert "setDrawer(true)" in COMMAND_JS
    assert 'id="oae-history-search"' in COMMAND_JS
    # Preview: the real bottom sheet.
    assert 'name === "preview"' in COMMAND_JS
    assert "window.OAEPromptMission.open()" in COMMAND_JS
    assert "window.OAEPromptMission" in PM_JS
    # Tools: Advanced opened and the connected-tools section scrolled to.
    assert 'name === "tools"' in COMMAND_JS
    assert 'ensureAdvanced("tools")' in COMMAND_JS
    assert 'querySelector(".oae-tools-bar")' in COMMAND_JS
    # More: the real Advanced controls toggle.
    assert 'name === "more"' in COMMAND_JS
    assert 'ensureAdvanced("more")' in COMMAND_JS


def test_active_state_not_colour_alone():
    assert 'setAttribute("aria-current", "page")' in COMMAND_JS
    assert 'removeAttribute("aria-current")' in COMMAND_JS
    assert 'data-tab="chat" aria-current="page"' in COMMAND_JS
    # Filled pill + inset ring + heavier label + heavier icon stroke.
    assert ".oae-tab.is-active{" in COMMAND_CSS
    assert "box-shadow:inset 0 0 0 1px" in COMMAND_CSS
    assert "font-weight:800" in COMMAND_CSS
    assert ".oae-tab.is-active svg{" in COMMAND_CSS
    assert "stroke-width:2.3" in COMMAND_CSS
    # Active state stays honest when surfaces change via other routes
    # (header Preview toggle, menu button, Escape, backdrop, swipe).
    assert "function syncTabbar()" in COMMAND_JS
    assert "MutationObserver(syncTabbar)" in COMMAND_JS
    assert "oae-pm-open" in COMMAND_JS


def test_tap_targets_and_label_contrast():
    assert "min-width:44px;min-height:52px" in COMMAND_CSS
    # Inactive labels are a readable paper-green, not faint grey.
    assert "color:#b7cabd" in COMMAND_CSS
    assert "#oae-command-center .oae-tab:focus-visible{" in COMMAND_CSS


def test_safe_area_and_never_covers_composer():
    # In-flow layout row under the composer, not a fixed overlay.
    assert ".oae-command-main{grid-template-rows:auto minmax(0,1fr) auto auto}" in COMMAND_CSS
    tabbar_block = COMMAND_CSS.split(".oae-tabbar{display:flex", 1)[1].split("}", 1)[0]
    assert "position:fixed" not in tabbar_block
    assert "env(safe-area-inset-bottom)" in tabbar_block
    # Composer drops its own safe-area copy so the inset is paid once.
    assert ".oae-composer-wrap{padding-bottom:8px}" in COMMAND_CSS
    # Composer pinned to wrap width: no right-edge clip of Send on phones.
    assert ".oae-composer,.oae-toolbar,.oae-composer-foot,.oae-pending-attachments{width:100%}" in COMMAND_CSS
    # env() only reports real insets with viewport-fit=cover.
    assert "viewport-fit=cover" in INDEX_HTML


def test_hidden_on_desktop():
    # Base rule hides the bar; only the mobile breakpoint shows it.
    assert ".oae-tabbar{display:none}" in COMMAND_CSS
    mobile = COMMAND_CSS.split("@media(max-width:760px){\n  .oae-command-main", 1)[1]
    assert ".oae-tabbar{display:flex" in mobile


def test_sheet_and_drawer_stay_above_bar_with_escape_routes():
    assert ".oae-pm-sheet{position:fixed" in PM_CSS
    assert "z-index:140" in PM_CSS  # sheet
    assert "z-index:130" in PM_CSS  # sheet backdrop
    assert "z-index:120" in COMMAND_CSS  # drawer
    assert '"Escape"' in PM_JS
    assert 'e.key === "Escape" && drawerOpen()' in COMMAND_JS


def test_reduced_motion_and_no_generic_gradient():
    assert "@media(prefers-reduced-motion:reduce){.oae-tab{transition:none}}" in COMMAND_CSS
    assert ".oae-pm-sheet{animation:none}" in PM_CSS
    # One gold accent on Deep Forest; the sheet's generic gradient is gone.
    assert "linear-gradient" not in PM_CSS
    assert "background:#0a2013" in PM_CSS
    assert ".oae-pm-kicker{color:#e8c476}" in PM_CSS
    # Small sheet text lifted to readable contrast.
    assert ".oae-pm-stage-status{color:#93b39e}" in PM_CSS
    assert ".oae-pm-timeline time{color:#93b39e}" in PM_CSS
    assert "#oae-command-center .oae-pm-sheet button:focus-visible" in PM_CSS
