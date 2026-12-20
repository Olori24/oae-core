"""Muse-style clean composer: Advanced/Mode hidden behind More / + menu."""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
JS = (ROOT / "frontend/command.js").read_text()
CSS = (ROOT / "frontend/command.css").read_text()


def test_advanced_and_mode_hidden_until_requested():
    assert "#oae-command-center:not(.show-advanced) .oae-toolbar," in CSS
    assert "#oae-command-center:not(.show-advanced) .oae-advanced-toggle," in CSS
    # Mode select still exists (governance preserved), inside advanced toolbar
    assert 'id="oae-mode"' in JS
    assert "Advanced &amp; mode" in JS


def test_plus_menu_reaches_attach_and_advanced():
    assert 'id="oae-plus"' in JS and 'id="oae-plus-menu"' in JS
    assert 'id="oae-attach"' in JS and "Attach file" in JS
    assert 'id="oae-plus-advanced"' in JS
    assert 'ensureAdvanced("more")' in JS


def test_clean_pill_composer():
    assert 'placeholder="Message OAE…"' in JS
    assert "Describe an engineering task" not in JS
    assert ".oae-composer{position:relative;align-items:center" in CSS
    assert "border-radius:28px" in CSS
    assert ".oae-send{width:44px;height:44px" in CSS
    assert 'aria-label="Send"' in JS and 'aria-label="Voice input"' in JS


def test_no_helper_clutter_above_tabbar():
    assert "Conversation restored" not in JS
    # governance note lives in advanced area, not composer foot
    assert 'class="oae-advanced-note">Ask is read-only.' in JS
    foot = JS.split('class="oae-composer-foot"')[1][:200]
    assert "Ask is read-only" not in foot


def test_llm_banner_and_free_presets_visible():
    js = (ROOT / "frontend" / "command.js").read_text()
    assert "oae-brain-banner" in js
    assert "LLM not connected" in js
    assert "Connect LLM (free key)" in js
    for preset in ("api.groq.com/openai/v1", "generativelanguage.googleapis.com",
                   "openrouter.ai/api/v1", "console.groq.com/keys"):
        assert preset in js
    assert "body.base_url = preset.base_url" in js
    assert "NOT verified" in js
    assert "oae-brain-disconnect" in js
    html = (ROOT / "frontend" / "index.html").read_text()
    assert 'data-cfasync="false"' in html
    assert "oae-core-shell-v3" in (ROOT / "frontend" / "sw.js").read_text()
