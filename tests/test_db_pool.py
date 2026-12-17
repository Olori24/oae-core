"""Connection-pool hardening regression tests (serverless stale connections)."""

from oae.api import db as db_module


def test_pool_checks_stale_connections_and_bounds_waits(monkeypatch):
    captured = {}

    class FakePool:
        check_connection = staticmethod(lambda conn: None)

        def __init__(self, url, **kwargs):
            captured["url"] = url
            captured.update(kwargs)

    import psycopg_pool

    monkeypatch.setattr(psycopg_pool, "ConnectionPool", FakePool)
    monkeypatch.setitem(db_module._POOLS, "postgresql://probe", None)
    db_module._POOLS.pop("postgresql://probe")
    pool = db_module._get_pool("postgresql://probe")
    assert isinstance(pool, FakePool)
    # Stale-connection check + bounded waits: a thawed serverless instance
    # must fail fast / reconnect instead of hanging until FUNCTION_ERROR.
    assert captured["check"] is FakePool.check_connection
    assert captured["timeout"] <= 10
    assert captured["max_idle"] <= 60
    assert captured["kwargs"]["connect_timeout"] <= 5
    assert "statement_timeout" in captured["kwargs"]["options"]
    db_module._POOLS.pop("postgresql://probe", None)
