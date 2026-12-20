"""Premium loaders slice (premium_css_loaders skill), OAE family.

Named patterns: Skeleton shimmer rows/cards/bubbles for content waits,
Orbit dots beside clear AI status text, Button loading state for short
actions. Honest queued/running/waiting/failed/done words from real
state, no fake progress percent, aria-busy + polite status text,
decorative shapes aria-hidden, reduced-motion and forced-colors
fallbacks, ~300ms delay before showing, timeout -> retry wired to the
existing loader/action. Deep Forest/Gold and the tab bar stay intact.
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
COMMAND_JS = (ROOT / "frontend/command.js").read_text()
COMMAND_CSS = (ROOT / "frontend/command.css").read_text()
PM_JS = (ROOT / "frontend/prompt-mission.js").read_text()
PM_CSS = (ROOT / "frontend/prompt-mission.css").read_text()
TOOLS_JS = (ROOT / "frontend/tools.js").read_text()
INDEX_HTML = (ROOT / "frontend/index.html").read_text()
ALL_JS = COMMAND_JS + PM_JS + TOOLS_JS


def test_named_pattern_family_present():
    for text in (COMMAND_JS, COMMAND_CSS, PM_JS, PM_CSS, TOOLS_JS):
        assert "Premium loaders" in text
    assert "Skeleton" in COMMAND_JS and "shimmer" in COMMAND_CSS
    assert "Orbit dots" in COMMAND_JS
    assert "Button loading state" in COMMAND_JS
    # One family only: no bounce/equalizer/dual-ring slop creeping in.
    for banned in ("dot-bounce", "equalizer", "dual-ring", "ripple"):
        assert banned not in ALL_JS and banned not in COMMAND_CSS


def test_skeleton_surfaces_not_spinner_only():
    # Conversation, history, connectors, clients, build stages: skeletons.
    assert 'skeletonMessages("Loading your conversation")' in COMMAND_JS
    assert 'skeletonMessages("Loading conversation")' in COMMAND_JS
    assert 'skeletonRows("Loading conversations"' in COMMAND_JS
    assert 'skeletonCards("Loading connectors"' in COMMAND_JS
    assert 'skeletonRows("Loading connected tools"' in COMMAND_JS
    assert 'skeletonRows("Loading connected clients"' in COMMAND_JS
    assert 'stageSkeleton("Loading your build")' in PM_JS
    assert 'stageSkeleton("Creating your mission and plan")' in PM_JS
    assert 'skeletonRows("Loading connected tools")' in TOOLS_JS
    assert 'class="oae-skeleton oae-skel-cards"' in INDEX_HTML
    # Plain "Loading…" text placeholders are gone from the surfaces.
    assert ">Loading…</div>" not in COMMAND_JS
    assert "Loading connectors…" not in INDEX_HTML


def test_aria_busy_status_and_hidden_decoration():
    assert 'el.setAttribute("aria-busy", "true")' in COMMAND_JS
    assert 'el.setAttribute("aria-busy", "false")' in COMMAND_JS
    for container in ('id="oae-messages"', 'id="oae-session-list"',
                      'id="oae-tool-catalog"', 'id="oae-tools-list"',
                      'id="oae-clients-list"'):
        assert f'{container}' in COMMAND_JS
    assert COMMAND_JS.count('aria-busy="false"') >= 5
    # Polite status words for screen readers; shapes are decoration.
    assert 'role="status" aria-live="polite"' in COMMAND_JS
    assert 'class="oae-sr-only"' in COMMAND_JS
    assert 'aria-hidden="true"' in COMMAND_JS
    assert 'panel.setAttribute("aria-busy", "false")' in PM_JS
    assert 'id="oae-pm-honest-status"' in PM_JS
    assert 'role="status" aria-live="polite"' in PM_JS
    assert 'listEl.setAttribute("aria-busy", "true")' in TOOLS_JS


def test_delay_and_no_fake_percent():
    assert "LOADER_DELAY_MS = 300" in COMMAND_JS
    assert "LOADER_DELAY_MS = 300" in PM_JS
    assert "}, LOADER_DELAY_MS);" in COMMAND_JS and "el.innerHTML = html;" in COMMAND_JS
    # No invented progress percent in loader code or copy.
    # Skeleton line widths ("72%") are geometry, not progress: no
    # percent-complete copy and no progressbar implying a real percent.
    assert not re.search(r"\d{1,3}\s*%\s*(complete|done|loaded)", ALL_JS)
    assert 'role="progressbar"' not in ALL_JS
    assert "aria-valuenow" not in ALL_JS
    assert "progress" not in COMMAND_CSS.lower() or "no fake" in COMMAND_CSS.lower()


def test_honest_queued_running_waiting_failed_done():
    for word in ("Queued — waiting for a worker", "Running", "Waiting",
                 "Failed", "Done"):
        assert word in COMMAND_JS or word in PM_JS
    assert "const honestStatus = (status)" in COMMAND_JS
    assert "function honestMissionStatus(mission)" in PM_JS
    assert '"Waiting for approval — nothing has run yet"' in COMMAND_JS
    assert '"Waiting for your approval — nothing is generated yet"' in PM_JS
    # Unknown run state defaults to queued/waiting, never "running".
    assert 'honestStatus(meta.status||"queued")' in COMMAND_JS
    assert 'honestStatus(meta.status||"running")' not in COMMAND_JS
    # Stage pending reads as queued, awaiting as waiting.
    assert '{pending: "queued", awaiting: "waiting"}' in PM_JS


def test_orbit_only_beside_status_text():
    assert "OAE is thinking…" in COMMAND_JS
    assert "Queued — preparing your build plan…" in COMMAND_JS
    assert "${orbitDots}<span>${esc(label)}</span>" in COMMAND_JS
    assert "${active ? orbitDots : \"\"}<span>${esc(honestMissionStatus(mission))}</span>" in PM_JS
    # Running stage: orbit beside the stage title/status words.
    assert 'stage.status === "running" ? orbitDots' in PM_JS
    assert ".oae-orbit-dots" in COMMAND_CSS


def test_button_loading_state_verbs_and_width():
    for verb in ("Testing…", "Trying…", "Disconnecting…", "Reconnecting…",
                 "Connecting…", "Revoking…", "Sending…"):
        assert verb in COMMAND_JS
    for verb in ("Approving…", "Rejecting…", "Retrying…"):
        assert verb in PM_JS
    assert '"Testing…"' in TOOLS_JS
    # Width kept, repeat taps blocked, idle label restored.
    assert "btn.style.minWidth = `${btn.offsetWidth}px`" in COMMAND_JS
    assert "btn.disabled = true" in COMMAND_JS
    assert "btn.dataset.idleLabel" in COMMAND_JS
    assert ".oae-btn-loading::before" in COMMAND_CSS


def test_timeout_and_retry_wiring():
    assert "LOADER_TIMEOUT_MS = 30000" in COMMAND_JS
    assert "const withTimeout" in COMMAND_JS
    assert "timed out — no response yet" in COMMAND_JS
    # Failed loads retry through the existing loaders.
    assert '"Retry", loadConnectedTools' in COMMAND_JS
    assert '"Retry", loadToolCatalog' in COMMAND_JS
    assert '"Retry", loadConnectedClients' in COMMAND_JS
    assert '"Retry", bootstrap' in COMMAND_JS
    assert "() => openSession(id)" in COMMAND_JS
    assert "() => loadSessions(query)" in COMMAND_JS
    # Connector Test/Try timeout tells the user to tap again.
    assert "Tap ${label} again to retry" in COMMAND_JS
    # Model timeout surfaces with a retry of the same call.
    assert "OAE timed out waiting for a reply" in COMMAND_JS
    assert '"Retry reply"' in COMMAND_JS
    # Long waits: approval/run watching time out honestly with retry.
    assert '"Keep watching"' in COMMAND_JS
    assert '"Retry watching"' in COMMAND_JS
    assert "does not mean the run failed" in COMMAND_JS
    # Prompt mission: poll timeout resumes watching; create failure
    # retries the same prompt; mission retry stays the existing retry.
    assert '"Resume watching"' in PM_JS
    assert "Timed out watching progress" in PM_JS
    assert '"Retry creating mission"' in PM_JS
    assert "createMission(state.lastPrompt)" in PM_JS
    assert '$("oae-pm-retry-button").onclick = retry' in PM_JS
    assert "listEl.querySelector(\".oae-load-retry\").onclick = refresh" in TOOLS_JS


def test_reduced_motion_and_forced_colors():
    reduced = COMMAND_CSS.split("@media(prefers-reduced-motion:reduce){", 1)[-1]
    assert ".oae-skel-line::after" in reduced
    assert ".oae-orbit-dots{animation:none}" in COMMAND_CSS
    assert ".oae-btn-loading::before{animation:none}" in COMMAND_CSS
    assert "@media(forced-colors:active)" in COMMAND_CSS
    assert "CanvasText" in COMMAND_CSS
    assert "@media(forced-colors:active)" in PM_CSS
    assert ".oae-pm-sheet{animation:none}" in PM_CSS


def test_deep_forest_gold_and_tabbar_intact():
    assert "--oae-gold:#e8c476" in COMMAND_CSS
    assert "background:#0a1a10" in COMMAND_CSS  # skeleton on Deep Forest
    assert "rgba(232,196,118,.16)" in COMMAND_CSS  # one soft gold sweep
    assert ".oae-tabbar{display:none}" in COMMAND_CSS
    assert 'class="oae-tab is-active" data-tab="chat"' in COMMAND_JS
    assert "linear-gradient" not in PM_CSS
