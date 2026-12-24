"""Hosted orders, approvals bar, UNSLOP sweep, fast iterate, watchdog proof."""

from datetime import date, timedelta
from pathlib import Path

from tests.test_prompt_mission_flow import _client, _create, _tenant

ROOT = Path(__file__).resolve().parents[1]
COMMAND_JS = (ROOT / "frontend/command.js").read_text()
COMMAND_CSS = (ROOT / "frontend/command.css").read_text()
PROMPT_JS = (ROOT / "frontend/prompt-mission.js").read_text()
PROMPT_CSS = (ROOT / "frontend/prompt-mission.css").read_text()
APP_CSS = (ROOT / "frontend/app.css").read_text()


def _live_bakery(client, headers):
    mission = _create(client, headers, "Build an app for my bakery")
    approved = client.post(
        f"/v1/prompt-missions/{mission['id']}/approve", headers=headers, json={}
    )
    assert approved.status_code == 200, approved.text
    body = approved.json()
    assert body["status"] == "preview_ready", body
    assert body["live_path"], body
    return body


def _order_payload(key="order-key-0001", item="Chocolate cake slice", quantity=2):
    return {
        "customer_name": "Adaeze Test",
        "phone": "+234 800 000 0000",
        "items": [{"name": item, "quantity": quantity}],
        "idempotency_key": key,
    }


def test_public_order_reaches_owner_server_priced_idempotent(tmp_path, monkeypatch):
    client, _fake = _client(tmp_path, monkeypatch)
    owner = _tenant(client)
    mission = _live_bakery(client, owner)
    slug = mission["live_path"].removeprefix("/apps/")

    hosted = client.get(mission["live_path"])
    assert hosted.status_code == 200
    assert "data-hosted-submission-bridge" in hosted.text
    assert "Orders and bookings are sent to the owner" in hosted.text
    assert "Owner queue" in hosted.text or "statRecords" in hosted.text
    assert "connect-src 'self'" in hosted.headers["content-security-policy"]
    preview = client.get(mission["preview_path"])
    assert "data-hosted-submission-bridge" not in preview.text

    first = client.post(f"/apps/{slug}/submissions", json=_order_payload())
    assert first.status_code == 201, first.text
    body = first.json()
    assert body["created"] is True and body["kind"] == "order"
    # 2 x ₦2,500 subtotal + Lagos shipping ₦2,500 + VAT 7.5% ₦375.
    assert body["total_ngn"] == 7875
    assert body["subtotal_ngn"] == 5000 and body["shipping_ngn"] == 2500
    assert body["vat_ngn"] == 375 and body["shipping_zone"] == "lagos"
    assert "Adaeze" not in first.text and "800" not in first.text

    duplicate = client.post(f"/apps/{slug}/submissions", json=_order_payload())
    assert duplicate.status_code == 201, duplicate.text
    assert duplicate.json()["id"] == body["id"]
    assert duplicate.json()["created"] is False

    listed = client.get(
        f"/v1/prompt-missions/{mission['id']}/submissions", headers=owner
    )
    assert listed.status_code == 200, listed.text
    data = listed.json()
    assert data["pending_count"] == 1 and data["total_ngn"] == 7875
    stored = data["submissions"][0]
    assert stored["subtotal_ngn"] + stored["shipping_ngn"] + stored["vat_ngn"] == 7875
    assert len(data["submissions"]) == 1
    assert data["submissions"][0]["customer_name"] == "Adaeze Test"

    done = client.patch(
        f"/v1/prompt-missions/{mission['id']}/submissions/{body['id']}",
        headers=owner,
        json={"status": "done"},
    )
    assert done.status_code == 200, done.text
    assert done.json()["status"] == "done"


def test_public_submission_validation_and_tenant_isolation(tmp_path, monkeypatch):
    client, _fake = _client(tmp_path, monkeypatch)
    owner = _tenant(client)
    other = _tenant(client, "Other Tenant")
    mission = _live_bakery(client, owner)
    slug = mission["live_path"].removeprefix("/apps/")

    bad_item = client.post(
        f"/apps/{slug}/submissions",
        json=_order_payload("bad-item-0001", item="Solar panel"),
    )
    assert bad_item.status_code == 422
    honeypot = _order_payload("honeypot-0001")
    honeypot["website"] = "spam.example"
    assert client.post(f"/apps/{slug}/submissions", json=honeypot).status_code == 422
    bad_phone = _order_payload("bad-phone-001")
    bad_phone["phone"] = "call-me"
    assert client.post(f"/apps/{slug}/submissions", json=bad_phone).status_code == 422
    assert client.post("/apps/no-such-app-12345678/submissions",
                       json=_order_payload("missing-00001")).status_code == 404

    # Other workspace cannot read or update this mission's customer details.
    assert client.get(
        f"/v1/prompt-missions/{mission['id']}/submissions", headers=other
    ).status_code == 404

    viewer = client.post(
        "/v1/principal-keys", headers=owner,
        json={"principal_role": "viewer", "principal_id": "viewer-sub"},
    )
    assert viewer.status_code == 201, viewer.text
    viewer_headers = {"Authorization": f"Bearer {viewer.json()['api_key']}"}
    assert client.get(
        f"/v1/prompt-missions/{mission['id']}/submissions", headers=viewer_headers
    ).status_code == 403


def test_booking_and_solar_submissions_are_server_priced(tmp_path, monkeypatch):
    client, _fake = _client(tmp_path, monkeypatch)
    owner = _tenant(client)
    tomorrow = (date.today() + timedelta(days=1)).isoformat()

    clinic = _create(client, owner, "Build an app for my clinic")
    clinic = client.post(
        f"/v1/prompt-missions/{clinic['id']}/approve", headers=owner, json={}
    ).json()
    clinic_slug = clinic["live_path"].removeprefix("/apps/")
    booking = client.post(f"/apps/{clinic_slug}/submissions", json={
        "customer_name": "Bola Test", "phone": "08030000000",
        "items": [{"name": "General consultation", "quantity": 1}],
        "scheduled_date": tomorrow, "idempotency_key": "booking-key-01",
    })
    assert booking.status_code == 201, booking.text
    assert booking.json()["kind"] == "booking"
    assert booking.json()["total_ngn"] == 7500

    solar = _create(client, owner, "Build an app for my solar business")
    solar = client.post(
        f"/v1/prompt-missions/{solar['id']}/approve", headers=owner, json={}
    ).json()
    solar_slug = solar["live_path"].removeprefix("/apps/")
    quote = client.post(f"/apps/{solar_slug}/submissions", json={
        "customer_name": "Chidi Test", "phone": "08030000001",
        "items": [{"name": "Solar installation", "quantity": 1}],
        "scheduled_date": tomorrow,
        "details": {"panels": 12, "size_m2": 120, "battery_ngn": 1450000},
        "idempotency_key": "solar-key-0001",
    })
    assert quote.status_code == 201, quote.text
    assert quote.json()["kind"] == "booking"
    assert quote.json()["total_ngn"] == 6550000


def test_approvals_bar_and_owner_submissions_ui():
    assert 'id = "oae-approvals-bar"' in PROMPT_JS
    assert "Plan ready:" in PROMPT_JS and "Approve &amp; build" in PROMPT_JS
    assert "/v1/tool-call-approvals?status=pending" in PROMPT_JS
    assert "Tool write:" in PROMPT_JS and "Approve &amp; run" in PROMPT_JS
    assert "approvalSummary" in PROMPT_JS and "oae-approval-details" in PROMPT_JS
    assert "Another approver must decide this one." in PROMPT_JS
    assert 'aria-live", "polite"' in PROMPT_JS
    assert ".oae-approval-primary{min-height:44px" in PROMPT_CSS
    assert "CUSTOMER ORDERS &amp; BOOKINGS" in PROMPT_JS
    assert "Mark done" in PROMPT_JS
    assert "/submissions" in PROMPT_JS


def test_unslop_glyph_layout_motion_sweep():
    for glyph in ("✓", "✕", "☰", "＋", "●", "○", "⚠"):
        assert glyph not in COMMAND_JS, glyph
        assert glyph not in PROMPT_JS, glyph
    assert 'class="oae-mode-strip"' not in COMMAND_JS
    assert ".oae-mode-strip" not in COMMAND_CSS
    assert "stroke-dashoffset" not in PROMPT_CSS
    assert "transition:background" not in COMMAND_CSS
    assert "transition: background" not in APP_CSS
    assert 'content:"✓"' not in APP_CSS
    assert "oae-core-shell-v15" in (ROOT / "frontend/sw.js").read_text()


def test_fast_iterate_reuses_verified_build_and_skips_critique(tmp_path, monkeypatch):
    client, fake = _client(tmp_path, monkeypatch)
    owner = _tenant(client)
    mission = _live_bakery(client, owner)
    calls = {"count": 0}
    original_run = fake.run

    def counting_run(*args, **kwargs):
        calls["count"] += 1
        return original_run(*args, **kwargs)

    fake.run = counting_run
    iterated = client.post(
        f"/v1/prompt-missions/{mission['id']}/iterate",
        headers=owner,
        json={"prompt": "Add Sourdough Loaf for ₦4,500"},
    )
    assert iterated.status_code == 200, iterated.text
    body = iterated.json()
    assert body["status"] == "preview_ready"
    assert body["live_path"] == mission["live_path"]
    assert calls["count"] == 0  # scaffold not regenerated for a correction
    assert body["evidence"]["build"]["fast_iterate"] is True
    assert body["evidence"]["verification"]["critique"]["brain_mode"] == "skipped_fast_iterate"
    hosted = client.get(body["live_path"])
    assert "Sourdough Loaf" in hosted.text


def test_events_poll_returns_mission_without_second_fetch():
    assert "result.mission" in PROMPT_JS
    source = (ROOT / "src/oae/api/prompt_missions.py").read_text()
    assert "public = _public(mission, watchdog=watchdog)" in source
    assert '"mission": public' in source


def test_watchdog_proof_covers_stuck_states():
    watchdog_tests = (ROOT / "tests/test_stuck_build_watchdog.py").read_text()
    for marker in ("stale_queued", "expired_lease", "dead_job", "missing_job",
                   "Retry stuck build"):
        assert marker in watchdog_tests or marker in PROMPT_JS, marker
    assert "watchdog" in PROMPT_JS


def test_hosted_submissions_migration_is_tenant_scoped():
    migration = (ROOT / "migrations/postgres/0110_hosted_submissions.sql").read_text()
    assert "CREATE TABLE IF NOT EXISTS hosted_submissions" in migration
    assert "FORCE ROW LEVEL SECURITY" in migration
    assert "oae.tenant_id" in migration
    assert "UNIQUE (slug, idempotency_key)" in migration
    assert "oae_worker_access" not in migration  # worker never needs customer PII


def test_iterate_enqueue_uses_new_idempotency_epoch(monkeypatch):
    from oae.api import prompt_missions as pm

    keys = []

    class FakeRepo:
        def enqueue(self, **kwargs):
            keys.append(kwargs["idempotency_key"])
            return type("Job", (), {"id": f"job-{len(keys)}"})()

    monkeypatch.setattr(pm, "_durable", lambda: True)
    monkeypatch.setattr(pm, "DurableJobRepository", FakeRepo)
    mission = {"id": "mission-1", "tenant_id": "tenant-1", "attempts": 0, "evidence": {}}
    pm._enqueue_stage(mission, "build")
    pm._next_iteration_epoch(mission)
    pm._enqueue_stage(mission, "build")
    assert keys[0] != keys[1]
    assert keys[1].endswith(":0:1")


def test_execution_approval_waiting_row_has_no_self_approve():
    assert "oae:execution-approval" in COMMAND_JS
    assert "Execution approval waiting." in PROMPT_JS
    assert "Another approver must decide" in PROMPT_JS


def test_commerce_zones_free_shipping_and_unknown_zone(tmp_path, monkeypatch):
    client, _fake = _client(tmp_path, monkeypatch)
    owner = _tenant(client)
    mission = _live_bakery(client, owner)
    slug = mission["live_path"].removeprefix("/apps/")

    pickup = _order_payload("pickup-key-01")
    pickup["details"] = {"shipping_zone": "pickup"}
    body = client.post(f"/apps/{slug}/submissions", json=pickup).json()
    assert body["total_ngn"] == 5375 and body["shipping_ngn"] == 0

    nationwide = _order_payload("nation-key-01")
    nationwide["details"] = {"shipping_zone": "nationwide"}
    body = client.post(f"/apps/{slug}/submissions", json=nationwide).json()
    assert body["total_ngn"] == 12875 and body["shipping_ngn"] == 7500

    big = _order_payload("big-order-001", quantity=20)  # subtotal ₦50,000
    body = client.post(f"/apps/{slug}/submissions", json=big).json()
    assert body["subtotal_ngn"] == 50000 and body["shipping_ngn"] == 0
    assert body["vat_ngn"] == 3750 and body["total_ngn"] == 53750

    bad = _order_payload("bad-zone-0001")
    bad["details"] = {"shipping_zone": "moon"}
    assert client.post(f"/apps/{slug}/submissions", json=bad).status_code == 422
