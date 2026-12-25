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
    assert "Connect LLM" in js and "free key" in js  # compact label, free-key path kept in words
    for preset in ("api.groq.com/openai/v1", "generativelanguage.googleapis.com",
                   "openrouter.ai/api/v1", "console.groq.com/keys"):
        assert preset in js
    assert "body.base_url = preset.base_url" in js
    assert "NOT verified" in js
    assert "oae-brain-disconnect" in js
    html = (ROOT / "frontend" / "index.html").read_text()
    assert 'data-cfasync="false"' in html
    assert "oae-core-shell-v18" in (ROOT / "frontend" / "sw.js").read_text()


def test_brain_api_key_input_visible_above_connect():
    # CEO screenshot 20 Dec: no place to paste API key on phone. Root cause was
    # the mobile rule hiding .oae-input-mini, which wrapped MODEL + API KEY.
    form = JS.split('id="oae-brain-form"')[1].split("</form>")[0]
    assert "Paste your API key" in form
    assert 'id="oae-brain-key" type="password"' in form
    assert 'placeholder="Paste API key here"' in form
    assert 'autocapitalize="none"' in form and 'spellcheck="false"' in form
    # key field is not wrapped in the mobile-hidden class, and sits above Connect
    assert 'class="oae-input-mini"><span>API KEY' not in form
    assert form.index('id="oae-brain-key"') < form.index("Connect brain")
    assert form.index('id="oae-brain-provider"') < form.index('id="oae-brain-key"')
    # model preset field also visible, prefilled by preset sync
    assert 'id="oae-brain-model"' in form
    assert '$("oae-brain-model").value = preset.model' in JS
    assert 'base_url:"https://api.groq.com/openai/v1", model:"openai/gpt-oss-120b"' in JS
    # CSS: brain fields are full-width column, never display:none on mobile
    assert ".oae-brain-field{display:flex;flex-direction:column" in CSS
    assert ".oae-brain-key-field input" in CSS
    assert "@media(max-width:760px){.oae-brain-form .oae-brain-field" in CSS
    assert ".oae-brain-connect-btn{min-height:52px;width:100%" in CSS


def test_every_connector_one_tap_no_stress():
    # CEO: connection should not be stress, for ALL connectors.
    # Token/URL fields visible labelled (were mobile-hidden .oae-input-mini)
    assert "Paste token (if needed)" in JS and 'id="oae-tool-token" type="password"' in JS
    assert 'class="oae-input-mini"><span>TOKEN' not in JS
    assert 'id="oae-tool-url-wrap"' in JS and "Server / base URL" in JS
    # One primary Connect per card; token route is a quiet secondary
    assert "oae-connector-primary" in JS and "oae-connector-quiet" in JS
    assert ".oae-connector-primary{min-height:52px}" in CSS
    # Connected card: state with account + Test/Try/Disconnect, no Connect again
    assert 'alreadyConn.status === "connected"' in JS
    assert "Connected${alreadyConn.account_label" in JS
    # OAuth return lands on Tools, verifies account in this workspace
    assert 'ensureAdvanced("tools")' in JS
    assert "Checking your account" in JS
    assert "no ${label} connection is in this workspace yet" in JS
    assert 'localStorage.setItem("oae.pending_connect", c.kind)' in JS


def test_composer_clears_immediately_optimistic_restore_on_failure():
    send = JS.split("async function send()")[1]
    # clears before any await / network call
    assert send.index('input.value = ""; input.style.height = "auto";') < send.index("await createSession()")
    assert "appendOptimisticUser(content)" in send
    assert 'data-optimistic' in JS
    # restore only on failure, never after server persisted the message
    assert "restoreComposer();" in send
    assert "if (messagePersisted) return;" in send
    assert "messagePersisted = true;" in send
