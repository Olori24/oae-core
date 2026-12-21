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
    assert 'class="oae-mode-strip"' not in COMMAND_JS  # UNSLOP: three identical cards cut
    assert "Execute requires an active governed authorization" in COMMAND_JS
    assert ".oae-mode-strip" not in COMMAND_CSS
    # Raised muted tones for dark-surface contrast; gold primary action.
    assert "--oae-muted:#a7bcb0" in COMMAND_CSS
    assert ".oae-send{background:var(--oae-gold)" in COMMAND_CSS
    # Mobile tap targets.
    assert ".oae-examples button{min-height:44px}" in COMMAND_CSS


def _media_block(css, width):
    # Concatenate every block at this width: later slices append their own
    # breakpoint blocks, and rindex() would silently shadow earlier rules.
    marker = f"@media(max-width:{width}px){{"
    blocks, pos = [], 0
    while True:
        start = css.find(marker, pos)
        if start < 0:
            return "\n".join(blocks)
        depth, i = 0, start + len(marker) - 1
        while True:
            depth += {"{": 1, "}": -1}.get(css[i], 0)
            if depth == 0:
                break
            i += 1
        blocks.append(css[start:i + 1])
        pos = i + 1


def test_mobile_first_landing_360_to_430():
    block = _media_block(APP_CSS, 430)
    # 16px form text prevents iOS focus zoom; controls meet 44px targets.
    assert "font-size:16px" in block
    assert ".welcome-screen .button{min-height:48px}" in block
    assert ".welcome-screen .text-link{display:inline-flex;align-items:center;min-height:44px" in block
    assert ".faq-list summary{display:flex;align-items:center;min-height:52px" in block
    assert "env(safe-area-inset-left)" in block
    assert ".welcome-screen{overflow-x:clip}" in APP_CSS
    small = _media_block(APP_CSS, 360)
    assert ".welcome-story h1{font-size:31px}" in small


def test_mobile_first_workspace_drawer_composer_controls():
    block = _media_block(COMMAND_CSS, 430)
    assert ".oae-context-line{display:none}" in block  # header cannot clip
    assert ".oae-composer textarea{font-size:16px" in block
    assert ".oae-mode-strip" not in block
    assert "env(safe-area-inset-bottom)" in block
    tablet = _media_block(COMMAND_CSS, 760)
    for rule in (".oae-menu-toggle{width:44px;height:44px",
                 ".oae-icon-button{width:44px;height:44px",
                 ".oae-send{height:44px",
                 ".oae-continuity-button{min-height:44px}",
                 ".oae-history-search{height:44px}",
                 ".oae-session-actions button{width:40px;height:44px}"):
        assert rule in tablet, rule
    small = _media_block(COMMAND_CSS, 360)
    assert ".oae-command-sidebar{width:min(300px,92vw)}" in small
