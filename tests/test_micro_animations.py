"""Shareable micro-animations: one hero moment, calm, reduced-motion safe."""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CSS = (ROOT / "frontend/prompt-mission.css").read_text()
JS = (ROOT / "frontend/prompt-mission.js").read_text()


def test_hero_moment_named_and_words_beside_motion():
    assert "run completed success pop" in CSS
    assert "oae-pm-success-check" in JS
    assert "Done — your app is live" in JS  # words, never motion alone
    assert "confetti" not in CSS.lower().replace("no confetti", "")


def test_transform_opacity_only_and_reduced_motion():
    assert "@keyframes oae-pm-pop" in CSS and "scale(.97)" in CSS
    assert "prefers-reduced-motion" in CSS
    assert "stroke-dashoffset" not in CSS  # UNSLOP: transform/opacity only
    assert "forced-colors" in CSS
