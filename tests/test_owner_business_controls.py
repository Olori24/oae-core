"""Owner controls: editable catalogue/branding, stock, Paystack, alerts."""
from pathlib import Path

from oae.api import owner_business
from tests.test_prompt_mission_flow import _client, _create, _tenant

ROOT = Path(__file__).resolve().parents[1]


def _live_fashion(client, headers):
    mission = _create(client, headers, "Build an online shop for my fashion business")
    approved = client.post(
        f"/v1/prompt-missions/{mission['id']}/approve", headers=headers, json={})
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "preview_ready"
    return approved.json()


def test_owner_controls_update_live_app_stock_payment_and_alert(tmp_path, monkeypatch):
    client, _fake = _client(tmp_path, monkeypatch)
    owner = _tenant(client)
    mission = _live_fashion(client, owner)
    slug = mission["live_path"].removeprefix("/apps/")

    sent = {}
    monkeypatch.setattr(owner_business.settings, "resend_api_key", "test-key")
    monkeypatch.setattr(owner_business.settings, "auth_email_from", "OAE <noreply@nsos.top>")

    class Resp:
        status_code = 202

    def fake_post(url, headers=None, json=None, timeout=None):
        sent.update({"url": url, "json": json})
        return Resp()

    monkeypatch.setattr(owner_business.httpx, "post", fake_post)

    patched = client.patch(
        f"/v1/prompt-missions/{mission['id']}/business", headers=owner, json={
            "branding": {"business_name": "Ada Fashion House",
                         "tagline": "Premium Ankara, delivered fast",
                         "accent": "#65e59a", "announcement": "New drop Friday",
                         "whatsapp_phone": "08031234567"},
            "catalogue": [
                {"name": "Ankara dress", "price_ngn": 30000,
                 "detail": "Owner edited", "stock": 2, "active": True},
                {"name": "Limited gele", "price_ngn": 12000,
                 "detail": "Only this week", "stock": 1, "active": True},
                {"name": "Sneakers", "price_ngn": 38000,
                 "detail": "Hidden", "stock": 0, "active": False},
            ],
            "notifications": {"owner_email": "owner@example.com", "enabled": True},
            "payment": {"provider": "Paystack", "mode": "test",
                        "payment_link_url": "https://paystack.com/pay/ada-fashion"},
        })
    assert patched.status_code == 200, patched.text
    body = patched.json()
    assert body["payment"]["ready"] is True
    assert body["notifications"]["ready"] is True
    names = {r["name"]: r for r in body["catalogue"]}
    assert names["Ankara dress"]["price_ngn"] == 30000
    assert names["Ankara dress"]["stock"] == 2
    assert "Limited gele" in names and "Sneakers" not in names

    hosted = client.get(mission["live_path"])
    assert hosted.status_code == 200
    for needle in ("Ada Fashion House", "Premium Ankara", "New drop Friday",
                   "Limited gele", "Only 2 left", "Pay securely with Paystack",
                   "wa.me/2348031234567", "custEmail"):
        assert needle in hosted.text, needle
    assert "Sneakers" not in hosted.text

    order = client.post(f"/apps/{slug}/submissions", json={
        "customer_name": "Bola Buyer", "phone": "08030000000",
        "customer_email": "bola@example.com",
        "items": [{"name": "Ankara dress", "quantity": 2}],
        "idempotency_key": "owner-controls-1",
    })
    assert order.status_code == 201, order.text
    assert order.json()["payment_status"] == "link_sent"
    assert order.json()["payment_url"] == "https://paystack.com/pay/ada-fashion"
    assert order.json()["payment_reference"].startswith("OAE-")
    assert order.json()["notification_sent"] is True
    assert sent["json"]["to"] == ["owner@example.com"]
    assert "Ankara dress" in sent["json"]["text"]

    # Stock exhausted atomically; duplicate does not decrement again.
    duplicate = client.post(f"/apps/{slug}/submissions", json={
        "customer_name": "Bola Buyer", "phone": "08030000000",
        "items": [{"name": "Ankara dress", "quantity": 2}],
        "idempotency_key": "owner-controls-1",
    })
    assert duplicate.json()["created"] is False
    sold_out = client.post(f"/apps/{slug}/submissions", json={
        "customer_name": "Next Buyer", "phone": "08030000001",
        "items": [{"name": "Ankara dress", "quantity": 1}],
        "idempotency_key": "owner-controls-2",
    })
    assert sold_out.status_code == 422 and "Only 0 left" in sold_out.text

    listed = client.get(
        f"/v1/prompt-missions/{mission['id']}/submissions", headers=owner).json()
    assert listed["business"]["inventory"]["sold_out"]
    stored = listed["submissions"][0]
    assert stored["customer_email"] == "bola@example.com"
    assert stored["notification_status"] == "sent"

    paid = client.patch(
        f"/v1/prompt-missions/{mission['id']}/submissions/{stored['id']}",
        headers=owner, json={"status": "confirmed", "payment_status": "paid"})
    assert paid.status_code == 200 and paid.json()["payment_status"] == "paid"

    cancelled = client.patch(
        f"/v1/prompt-missions/{mission['id']}/submissions/{stored['id']}",
        headers=owner, json={"status": "cancelled", "payment_status": "refunded"})
    assert cancelled.status_code == 200
    business = client.get(
        f"/v1/prompt-missions/{mission['id']}/business", headers=owner).json()
    restored = {r["name"]: r for r in business["catalogue"]}
    assert restored["Ankara dress"]["stock"] == 2


def test_owner_controls_reject_secrets_and_bad_links(tmp_path, monkeypatch):
    client, _fake = _client(tmp_path, monkeypatch)
    owner = _tenant(client)
    mission = _live_fashion(client, owner)
    for url in ("https://evil.example/pay", "http://paystack.com/pay/x",
                "https://paystack.com/pay/sk_live_123456789"):
        resp = client.patch(
            f"/v1/prompt-missions/{mission['id']}/business", headers=owner,
            json={"payment": {"payment_link_url": url}})
        assert resp.status_code == 422, url


def test_owner_controls_ui_and_migration_wired():
    js = (ROOT / "frontend/prompt-mission.js").read_text()
    for needle in ("Owner controls", "Save owner controls", "Paystack payment link",
                   "Owner email for new orders", "Mark paid", "data-cat-row"):
        assert needle in js
    migration = (ROOT / "migrations/postgres/0116_owner_business_controls.sql").read_text()
    assert "mission_inventory" in migration and "payment_status" in migration
    assert "oae-core-shell-v18" in (ROOT / "frontend/sw.js").read_text()


def test_owner_alert_retries_text_only_and_reports_error(monkeypatch):
    monkeypatch.setattr(owner_business.settings, "resend_api_key", "test-key")
    monkeypatch.setattr(owner_business.settings, "auth_email_from", "OAE <noreply@nsos.top>")
    calls = []

    class Resp:
        def __init__(self, status_code):
            self.status_code = status_code

        def json(self):
            return {"name": "validation_error"}

    def fake_post(url, headers=None, json=None, timeout=None):
        calls.append(json)
        return Resp(422 if len(calls) == 1 else 202)

    monkeypatch.setattr(owner_business.httpx, "post", fake_post)
    mission = {"name": "Ada Fashion House", "brief": {"owner_business": {
        "notifications": {"owner_email": "owner@example.com", "enabled": True}}}}
    submission = {"kind": "order", "total_ngn": 64500,
                  "customer_name": "Bola Buyer", "phone": "08030000000",
                  "items": [{"name": "Ankara dress", "quantity": 2}],
                  "status": "pending", "payment_status": "link_sent"}
    result = owner_business.notify_owner(mission, submission)
    assert result["sent"] is True
    assert len(calls) == 2 and "html" in calls[0] and "html" not in calls[1]
    assert "NGN 64,500" in calls[1]["subject"]
