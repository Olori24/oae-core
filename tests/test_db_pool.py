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
    assert captured["max_idle"] <= 30
    assert captured["kwargs"]["connect_timeout"] <= 5
    # Transaction-mode pooler: prepared statements must be disabled or
    # auth queries crash with DuplicatePreparedStatement _pg3_0.
    assert captured["kwargs"]["prepare_threshold"] is None
    db_module._POOLS.pop("postgresql://probe", None)

    # Half-open sockets must be detected client-side, bounded.
    assert captured["kwargs"]["keepalives"] == 1
    assert captured["kwargs"]["tcp_user_timeout"] <= 10000
    assert "options" not in captured["kwargs"]  # pooler rejects startup options
