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


def test_bootstrap_probe_present_skips_all_ddl():
    from oae.api import db as dbmod

    class Cur:
        def fetchone(self):
            return (True,)

    class Fake:
        def __init__(self):
            self.sql = []
            self.rollbacks = 0

        def execute(self, q, p=()):
            self.sql.append(q)
            return Cur()

        def rollback(self):
            self.rollbacks += 1

        def commit(self):
            pass

    fake = Fake()
    url = "postgresql://probe-present-test"
    dbmod._POSTGRES_BOOTSTRAPPED_URLS.discard(url)
    dbmod._bootstrap_postgres(fake, url)
    assert len(fake.sql) == 1 and "to_regclass" in fake.sql[0]
    assert not any("ALTER" in q or "CREATE" in q for q in fake.sql)
    assert url in dbmod._POSTGRES_BOOTSTRAPPED_URLS
    # cached: second call executes nothing
    dbmod._bootstrap_postgres(fake, url)
    assert len(fake.sql) == 1


def test_bootstrap_probe_absent_runs_ddl_under_advisory_lock():
    from oae.api import db as dbmod

    class Cur:
        def __init__(self, v):
            self.v = v

        def fetchone(self):
            return (self.v,)

    class Fake:
        def __init__(self):
            self.sql = []

        def execute(self, q, p=()):
            self.sql.append(q)
            return Cur(False) if "to_regclass" in q else Cur(True)

        def rollback(self):
            pass

        def commit(self):
            pass

    fake = Fake()
    url = "postgresql://probe-absent-test"
    dbmod._POSTGRES_BOOTSTRAPPED_URLS.discard(url)
    dbmod._bootstrap_postgres(fake, url)
    assert any("pg_advisory_xact_lock" in q for q in fake.sql)
    assert any("ALTER TABLE jobs" in q for q in fake.sql)
    # probe runs before lock and re-checks inside lock
    assert "to_regclass" in fake.sql[0]
