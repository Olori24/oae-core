"""Mobile bottom chrome: one primary, honest banner, calm motion.

Skills: charles_design_laws (Von Restorff: exactly one standout primary;
never hide risk), app_tab_bars_anti_ai_slop (bar never competes/covers),
shareable_app_micro_animations (press feedback 120ms, transform only),
high_craft_transitions (dropdown morph from its button, 180ms).
Before at 390px: filled yellow banner button + gold Send + gold active
tab stacked in 212px of bottom chrome.
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CSS = (ROOT / "frontend/command.css").read_text()
JS = (ROOT / "frontend/command.js").read_text()
SLICE = CSS.split("Mobile bottom chrome, one primary", 1)[1]


def test_send_is_only_filled_primary_in_bottom_chrome():
    # Banner action is an outline, not a second filled yellow primary.
    assert ".oae-brain-banner button{border:1px solid rgba(232,196,118,.55);background:transparent" in SLICE
    assert "background:#facc15" not in CSS  # one gold primary colour
    # Send keeps its filled gold primary treatment.
    assert ".oae-send{background:var(--oae-gold)" in CSS


def test_banner_words_stay_visible_and_compact():
    # Honest status + free-key path in words; shorter label, 44px target.
    assert "LLM not connected, replies are rule‑based. Add a free key." in JS
    assert 'aria-label="Connect LLM with a free key">Connect LLM</button>' in JS
    assert "min-height:44px" in CSS.split(".oae-brain-banner button{", 1)[1].split("}", 1)[0]
    assert "@media(max-width:760px)" in SLICE and "margin-bottom:6px" in SLICE
    # No em dash in the banner copy (NSOS copy rule).
    banner = JS.split('id="oae-brain-banner"', 1)[1].split("</div>", 1)[0]
    assert "—" not in banner


def test_press_feedback_transform_only():
    assert "transition:transform .12s ease-out" in SLICE
    assert ".oae-tab:active" in SLICE and "transform:scale(.97)" in SLICE
    assert ".oae-send:active" in SLICE and ".oae-brain-banner button:active" in SLICE


def test_plus_menu_morphs_from_button():
    assert "transform-origin:bottom left" in SLICE
    assert "@keyframes oae-plus-morph" in SLICE
    assert "animation:oae-plus-morph .18s ease-out" in SLICE


def test_reduced_motion_and_forced_colors():
    reduced = SLICE.split("@media(prefers-reduced-motion:reduce)", 1)[1]
    assert ".oae-plus-menu{animation:none}" in reduced
    assert "transform:none" in reduced
    assert "@media(forced-colors:active)" in SLICE
    assert "border:1px solid CanvasText" in SLICE
