"""Poll/get/deploy latency: one snapshot transaction, not six.

Each db() block against the pooler costs set_config + query + commit
round-trips. The active events poll used to open six of them per
request; these tests count pm.db transactions so the shape cannot
silently regress. Auth (require_principal) uses auth.db, not pm.db,
so it is not counted here.
"""

from pathlib import Path

from fastapi.testclient import TestClient

from oae.api import prompt_missions as pm
from oae.api.app import app
from oae.api.db import db as real_db


class _FakeGeneration:
    def run(self, root, *, name, description, **_kwargs):
        generated = Path(root) / "src"
        generated.mkdir(parents=True, exist_ok=True)
        (generated / "main.py").write_text("print('ready')\n", encoding="utf-8")
        (Path(root) / "README.md").write_text(f"# {name}\n", encoding="utf-8")
        return {"status": "production_candidate", "verified": True,
                "readiness_score": 92, "blockers": []}


def _client(tmp_path, monkeypatch):
    import oae.api.db as database

    monkeypatch.setattr(database.settings, "database_url",
                        f"sqlite:///{tmp_path / 'oae.db'}")
    monkeypatch.setattr(database.settings, "workspace_root",
                        str(tmp_path / "workspaces"))
    monkeypatch.setattr(database.settings, "durable_jobs_enabled", False)
    pm._ENSURED.clear()
    pm._EVENTS_DRAIN_LAST.clear()
    monkeypatch.setattr(pm, "VerticalSliceMission", lambda: _FakeGeneration())
    return TestClient(app, raise_server_exceptions=False)


def _ready_mission(client):
    created = client.post("/v1/tenants", json={"name": "Poll Tenant"})
    assert created.status_code == 201, created.text
    headers = {"Authorization": f"Bearer {created.json()['api_key']}"}
    mission = client.post(
        "/v1/prompt-missions", headers=headers,
        json={"prompt": "Build a booking app for a solar business with quotes"},
    ).json()
    approved = client.post(
        f"/v1/prompt-missions/{mission['id']}/approve", headers=headers, json={})
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "preview_ready"
    return headers, approved.json()


def _stored(mission_id):
    with real_db() as conn:
        row = conn.execute(
            "SELECT tenant_id FROM prompt_missions WHERE id=?",
            (mission_id,)).fetchone()
    return pm._get_mission(str(row[0]), mission_id)


def _counting_db(monkeypatch):
    calls = []

    def counting(*args, **kwargs):
        calls.append(1)
        return real_db(*args, **kwargs)

    monkeypatch.setattr(pm, "db", counting)
    return calls


def _active_mission(client, monkeypatch):
    headers, mission = _ready_mission(client)
    stored = _stored(mission["id"])
    stored["status"] = "verifying"
    pm._save_mission(stored)
    heal_calls, drains = [], []
    monkeypatch.setattr(pm, "_durable", lambda: True)
    monkeypatch.setattr(pm, "_drain_durable", lambda: drains.append(1))

    def recording_watchdog(m, *, heal=False):
        heal_calls.append(heal)
        return {"state": "queued", "stale": False, "retry_available": False,
                "message": None, "seconds_waiting": 1, "healed": None}

    monkeypatch.setattr(pm, "_watchdog", recording_watchdog)
    return headers, mission, heal_calls, drains


def test_active_poll_with_events_is_one_snapshot_transaction(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    headers, mission, heal_calls, drains = _active_mission(client, monkeypatch)
    calls = _counting_db(monkeypatch)

    response = client.get(
        f"/v1/prompt-missions/{mission['id']}/events", headers=headers)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "verifying"
    assert body["events"] and body["mission"]["id"] == mission["id"]
    assert heal_calls == [True]  # heals once, not twice
    assert len(drains) == 1
    assert len(calls) == 1  # mission + events snapshot; was 4 (watchdog mocked)


def test_active_poll_after_wait_still_heals_again(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    headers, mission, heal_calls, _ = _active_mission(client, monkeypatch)
    first = client.get(
        f"/v1/prompt-missions/{mission['id']}/events", headers=headers).json()
    calls = _counting_db(monkeypatch)

    response = client.get(
        f"/v1/prompt-missions/{mission['id']}/events"
        f"?after={first['cursor']}&timeout=0.2",
        headers=headers)

    assert response.status_code == 200, response.text
    assert response.json()["events"] == []
    # Heal at entry and again after the wait, when staleness may have
    # developed; snapshot + waited events query + fresh get = 3.
    assert heal_calls == [True, True, True]
    assert len(calls) == 3


def test_get_active_mission_without_heal_skips_reget(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    headers, mission, heal_calls, drains = _active_mission(client, monkeypatch)
    calls = _counting_db(monkeypatch)

    response = client.get(f"/v1/prompt-missions/{mission['id']}", headers=headers)

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "verifying"
    assert heal_calls == [True] and len(drains) == 1
    assert len(calls) == 1  # was get + re-get


def test_deploy_preview_is_one_transaction(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    _, mission = _ready_mission(client)
    stored = _stored(mission["id"])
    # Replay path (already deployed) and fresh path (built) alike.
    calls = _counting_db(monkeypatch)
    for artifact_status in ("deployed", "built"):
        with real_db(stored["tenant_id"]) as conn:
            conn.execute(
                "UPDATE prompt_preview_artifacts SET status=? WHERE mission_id=?",
                (artifact_status, mission["id"]))
        fresh = _stored(mission["id"])
        calls.clear()
        result = pm._run_deploy_preview(fresh)
        assert result["live_path"]
        assert len(calls) == 1, artifact_status
    with real_db(stored["tenant_id"]) as conn:
        row = conn.execute(
            "SELECT status FROM hosted_apps WHERE mission_id=?",
            (mission["id"],)).fetchone()
    assert row and row[0] == "live"
