"""Stuck-build watchdog: expired lease, stale queue, dead job, visible retry."""
from datetime import datetime, timedelta, timezone
from pathlib import Path

from oae.api import prompt_missions as pm
from oae.api.job_runner import JobRunner


def _mission(status="building", waiting=300, attempts=0):
    old = (datetime.now(timezone.utc) - timedelta(seconds=waiting)).isoformat()
    return {
        "id": "m1", "tenant_id": "t1", "prompt": "Build a bakery app please",
        "name": "Bakery", "status": status, "stages": pm._initial_stages(),
        "brief": {}, "plan": {}, "evidence": {}, "workspace_id": None,
        "created_by": "u1", "approved_by": "u1", "attempts": attempts,
        "created_at": old, "updated_at": old,
    }


def _job(status, **kw):
    now = datetime.now(timezone.utc)
    base = {"id": "j1", "status": status, "stage": "build", "attempt_count": 1,
            "max_attempts": 3, "scheduled_at": now - timedelta(seconds=10),
            "lease_expires_at": now - timedelta(seconds=5),
            "updated_at": now, "failure_code": None,
            "created_at": now - timedelta(seconds=300)}
    base.update(kw)
    return base


def test_watchdog_stale_queued_visible_retry(monkeypatch):
    monkeypatch.setattr(pm, "_durable", lambda: True)
    monkeypatch.setattr(pm, "_latest_job", lambda m: _job("queued"))
    info = pm._watchdog(_mission())
    assert info["state"] == "stale_queued" and info["stale"] is True
    assert info["retry_available"] is True and info["message"]


def test_watchdog_expired_lease_and_retry_scheduled_not_terminal(monkeypatch):
    monkeypatch.setattr(pm, "_durable", lambda: True)
    monkeypatch.setattr(pm, "_latest_job", lambda m: _job("running"))
    info = pm._watchdog(_mission())
    assert info["state"] == "expired_lease" and info["retry_available"] is True
    monkeypatch.setattr(pm, "_latest_job", lambda m: _job("retry_scheduled"))
    mission = _mission(status="failed")
    info = pm._watchdog(mission)
    assert info["state"] == "retry_scheduled"
    assert pm._public(mission, watchdog=info)["terminal"] is False


def test_watchdog_dead_job_heals_by_requeue(monkeypatch):
    monkeypatch.setattr(pm, "_durable", lambda: True)
    monkeypatch.setattr(pm, "_latest_job", lambda m: _job("failed"))
    monkeypatch.setattr(pm, "_requeue_watchdog", lambda m: True)
    pm._WATCHDOG_LAST_HEAL.clear()
    info = pm._watchdog(_mission(), heal=True)
    assert info["state"] == "requeued" and info["healed"] == "requeued"


def test_watchdog_missing_job_fresh_not_stale(monkeypatch):
    monkeypatch.setattr(pm, "_durable", lambda: True)
    monkeypatch.setattr(pm, "_latest_job", lambda m: None)
    info = pm._watchdog(_mission(waiting=5))
    assert info["state"] == "missing_job" and info["stale"] is False


def test_drain_recovers_expired_and_run_lease_retries(monkeypatch):
    import oae.api.job_runner as jr

    calls = []

    class Repo:
        def register_worker(self, **kw):
            return "w1"

        def recover_expired_leases(self):
            calls.append("recover")
            return 1

        def heartbeat_worker(self, worker_id):
            calls.append("heartbeat")

        def claim_next(self, worker_id, operation=None):
            return None

    monkeypatch.setattr(jr, "DurableJobRepository", lambda: Repo())
    assert JobRunner().drain_authorized_queue(worker_name="x", operation="prompt_mission") == 0
    assert calls[0] == "recover" and "heartbeat" in calls

    # run_lease: failure with attempts left retries, never terminal-fails
    from oae.api.durable_jobs import JobLease
    lease = JobLease(job_id="j1", tenant_id="t1", operation="prompt_mission",
                     payload={}, worker_id="w1", lease_token="tok",
                     attempt_number=1, max_attempts=3,
                     lease_expires_at=datetime.now(timezone.utc))
    outcome = []

    class Repo2(Repo):
        def retry(self, lease, code):
            outcome.append(("retry", code))

        def fail(self, *a):
            outcome.append(("fail",))

    monkeypatch.setattr(jr, "DurableJobRepository", lambda: Repo2())
    runner = JobRunner()
    runner._dispatch = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))
    runner.run_lease(lease)
    assert outcome == [("retry", "mission_execution_failed")]


def test_watchdog_ui_visible():
    js = Path("frontend/prompt-mission.js").read_text()
    assert "oae-pm-watchdog" in js and "Retry stuck build" in js
    assert "watchdog.retry_available" in js
