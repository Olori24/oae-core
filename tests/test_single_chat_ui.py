"""Single-chat UI: one conversation, preview in a bottom sheet.

CEO direction: two conversations on one screen is needless. The prompt ->
preview flow must not render its own composer/panel in the chat stage; the
one composer dispatches the build, and plan/approval/preview live in a
toggleable bottom sheet so the screen stays free.
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
COMMAND_JS = (ROOT / "frontend/command.js").read_text()
COMMAND_CSS = (ROOT / "frontend/command.css").read_text()
PM_JS = (ROOT / "frontend/prompt-mission.js").read_text()
PM_CSS = (ROOT / "frontend/prompt-mission.css").read_text()


def test_only_one_composer_in_chat():
    # The prompt-mission flow has no form/textarea of its own.
    assert "oae-pm-form" not in PM_JS
    assert "oae-pm-input" not in PM_JS
    assert "<textarea" not in PM_JS
    # Exactly one chat textarea overall: the main composer.
    assert COMMAND_JS.count("<textarea") == 1
    assert 'id="oae-input"' in COMMAND_JS


def test_preview_is_bottom_sheet_not_chat_panel():
    assert "oae-chat-stage" not in PM_JS
    assert "stage.prepend" not in PM_JS
    assert "oae-pm-sheet" in PM_JS
    assert ".oae-pm-sheet{position:fixed" in PM_CSS
    assert "bottom:0" in PM_CSS
    # Hidden until opened; toggle lives in the header.
    assert "panel.hidden = true" in PM_JS
    assert "oae-pm-toggle" in PM_JS
    assert ".oae-command-header" in PM_JS


def test_sheet_escape_routes():
    assert "oae-pm-close" in PM_JS
    assert "oae-pm-backdrop" in PM_JS
    assert '"Escape"' in PM_JS
    assert "touchend" in PM_JS  # swipe-down to close


def test_single_chat_dispatches_build_to_sheet():
    assert "oae:build-prompt" in COMMAND_JS
    assert "oae:build-prompt" in PM_JS
    assert "window.OAEPromptMission" in PM_JS
    # No duplicate product-brief pane in the conversation.
    assert "appendProductBrief" not in COMMAND_JS


def test_sheet_controls_meet_tap_targets():
    assert ".oae-pm-toggle{" in PM_CSS and "min-height:44px" in PM_CSS
    assert ".oae-pm-close{" in PM_CSS and "width:44px;height:44px" in PM_CSS

def test_bubbles_user_right_oae_left():
    assert ".oae-message.user{align-self:flex-end" in COMMAND_CSS
    assert ".oae-message.assistant{align-self:flex-start}" in COMMAND_CSS
    assert ".oae-messages{display:flex;flex-direction:column}" in COMMAND_CSS
