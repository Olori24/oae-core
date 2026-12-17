"""SaaS UI slice: landing proof/pricing honesty + workspace polish guards."""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INDEX = (ROOT / "frontend/index.html").read_text()
APP_CSS = (ROOT / "frontend/app.css").read_text()
COMMAND_CSS = (ROOT / "frontend/command.css").read_text()
COMMAND_JS = (ROOT / "frontend/command.js").read_text()


def test_landing_sections_and_honest_pricing():
    for marker in ('id="proof"', 'id="how-oae-works"', 'id="pilot-pricing"',
                   "Proof, not promises.", "Pilot &amp; pricing, honestly.",
                   "Free <span>during beta</span>", "no card required",
                   "Paid plans", "Not yet", "controlled beta"):
        assert marker in INDEX, marker
    # No fabricated traction claims on the landing page.
    lowered = INDEX.lower()
    for claim in ("trusted by", "testimonial", "customers love",
                  "10,000", "fortune 500", "guaranteed"):
        assert claim not in lowered, claim


def test_landing_keeps_functional_hooks():
    # app.js depends on these ids/forms; redesign must not drop them.
    for hook in ('id="welcome"', 'id="create-form"', 'id="workspace-name"',
                 'id="signin-form"', 'id="api-key"', 'id="welcome-message"',
                 'id="install-promo"', 'id="welcome-install-button"',
                 'id="app"', 'id="key-dialog"', 'id="signout-button"'):
        assert hook in INDEX, hook


def test_landing_palette_and_mobile_rules():
    # Paper / Deep Forest Ink / NSOS Gold scoped to the landing screen.
    assert ".welcome-screen{--paper:#f7f4ec" in APP_CSS
    assert "--forest:#0c1f16" in APP_CSS
    assert "--gold:#8a5f14" in APP_CSS
    assert "@media(max-width:900px)" in APP_CSS
    assert ".proof-grid,.pilot-grid{grid-template-columns:1fr}" in APP_CSS


def test_workspace_mode_strip_and_contrast_polish():
    assert 'class="oae-mode-strip"' in COMMAND_JS
    assert "Only with your authorization" in COMMAND_JS
    assert ".oae-mode-strip{" in COMMAND_CSS
    # Raised muted tones for dark-surface contrast; gold primary action.
    assert "--oae-muted:#a7bcb0" in COMMAND_CSS
    assert ".oae-send{background:var(--oae-gold)" in COMMAND_CSS
    # Mobile tap targets.
    assert ".oae-examples button{min-height:44px}" in COMMAND_CSS
