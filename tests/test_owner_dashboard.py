from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from oae.api.hosted_submissions import submission_analytics, whatsapp_link

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 24, 20, 0, tzinfo=ZoneInfo("Africa/Lagos"))


def _sub(status="pending", total=10000, when="2026-12-24T10:00:00+01:00",
         kind="order", items=None):
    return {"status": status, "total_ngn": total, "created_at": when,
            "kind": kind, "items": items or [{"name": "Ankara Jacket", "quantity": 2}]}


def test_analytics_revenue_windows_and_cancelled_excluded():
    rows = [_sub(), _sub(status="done", total=5000, when="2026-12-20T10:00:00+01:00"),
            _sub(status="cancelled", total=99999),
            _sub(status="confirmed", total=3000, when="2026-12-01T10:00:00+01:00", kind="booking")]
    a = submission_analytics(rows, now=NOW)
    assert a["revenue_today_ngn"] == 10000 and a["today_count"] == 1
    assert a["revenue_7d_ngn"] == 15000
    assert a["revenue_total_ngn"] == 18000
    assert a["pending_count"] == 1 and a["confirmed_count"] == 1
    assert a["cancelled_count"] == 1 and a["bookings_count"] == 1
    assert a["top_items"][0] == {"name": "Ankara Jacket", "quantity": 6}


def test_whatsapp_link_nigerian_and_invalid():
    assert whatsapp_link("0803 123 4567", "hi there").startswith(
        "https://wa.me/2348031234567?text=hi%20there")
    assert whatsapp_link("+2348031234567") == "https://wa.me/2348031234567"
    assert whatsapp_link("123") is None


def test_dashboard_ui_and_status_lifecycle_wired():
    js = (ROOT / "frontend/prompt-mission.js").read_text()
    for needle in ("OWNER DASHBOARD", "Share on WhatsApp", "Copy live link",
                   "Top sellers", "data-submission-status", "Mark done"):
        assert needle in js
    src = (ROOT / "src/oae/api/prompt_missions.py").read_text()
    assert "pending|confirmed|done|cancelled" in src
    assert "submission_analytics" in src and "whatsapp_url" in src
    assert "oae-core-shell-v17" in (ROOT / "frontend/sw.js").read_text()
