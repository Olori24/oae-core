import os
from contextlib import contextmanager
from uuid import uuid4

import pytest

from oae.api import migrations as migrations_module
from oae.api.db import _bootstrap_postgres, _ConnectionAdapter
from oae.api.migrations import (
    CREATE_MIGRATION_TABLE_SQL,
    INSERT_MIGRATION_SQL,
    MIGRATION_LOCK_SQL,
    SELECT_APPLIED_MIGRATIONS_SQL,
    apply_postgres_migrations,
    ensure_postgres_migrations,
    migration_files,
)


class _MigrationCursor:
    def __init__(self):
        self.calls = []

    def execute(self, query, params=()):
        self.calls.append((query, params))

    def fetchall(self):
        return []

    def fetchone(self):
        return (1,)


class _MigrationConnection:
    def __init__(self):
        self.cursor_instance = _MigrationCursor()
        self.committed = False

    @contextmanager
    def cursor(self):
        yield self.cursor_instance

    def commit(self):
        self.committed = True

    def rollback(self):
        self.rolled_back = True

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


def test_postgres_migration_files_are_ordered_and_present():
    names = [path.name for path in migration_files()]

    assert names == [
        "0001_workspace_foundation.sql",
        "0002_durable_job_worker_foundation.sql",
        "0003_transactional_outbox_sse.sql",
        "0004_realtime_event_metadata.sql",
        "0005_worker_authorization_foundation.sql",
        "0006_principal_and_authorization_decision_metadata.sql",
        "0007_tenant_row_security.sql",
        "0008_job_result_payload.sql",
        "0009_engineering_change_sets.sql",
        "0010_engineering_agent_runs.sql",
        "0011_agent_run_execution_leases.sql",
        "0012_conversation_interface.sql",
        "0013_greenfield_workspaces.sql",
        "0100_persistent_continuity.sql",
        "0101_conversation_history_controls.sql",
        "0102_worker_rls_policies.sql",
        "0103_prompt_missions.sql",
        "0104_tool_connections.sql",
        "0105_oauth_server.sql",
        "0106_llm_brain.sql",
        "0107_hosted_apps.sql",
        "0108_connector_metadata.sql",
        "0109_hosted_apps_worker_grants.sql",
        "0110_hosted_submissions.sql",
        "0111_hosted_submission_breakdown.sql",
        "0112_user_sessions.sql",
        "0113_tenant_skills.sql",
        "0114_identity_data_rights.sql",
        "0115_submission_status_lifecycle.sql",
        "0116_owner_business_controls.sql",
        "0117_platform_admin.sql",
    ]


def test_workspace_migration_declares_tenant_scoped_persistence():
    migration = migration_files()[0].read_text(encoding="utf-8")

    assert "CREATE TABLE IF NOT EXISTS workspaces" in migration
    assert "CREATE TABLE IF NOT EXISTS workspace_manifest_entries" in migration
    assert "tenant_id TEXT NOT NULL" in migration
    assert "retention_expires_at TIMESTAMPTZ NOT NULL" in migration


def test_worker_migration_declares_leases_attempts_and_outbox():
    migration = migration_files()[1].read_text(encoding="utf-8")

    assert "lease_token TEXT" in migration
    assert "CREATE TABLE IF NOT EXISTS job_attempts" in migration
    assert "CREATE TABLE IF NOT EXISTS outbox_events" in migration


def test_outbox_sse_migration_declares_durable_replay_and_relay_leases():
    migration = migration_files()[2].read_text(encoding="utf-8")

    assert "ADD COLUMN IF NOT EXISTS tenant_sequence BIGINT" in migration
    assert "ADD COLUMN IF NOT EXISTS aggregate_sequence BIGINT" in migration
    assert "relay_lease_token TEXT" in migration
    assert "ck_outbox_event_sequences_paired" in migration
    assert "CREATE TABLE IF NOT EXISTS tenant_event_cursors" in migration
    assert "CREATE TABLE IF NOT EXISTS aggregate_event_cursors" in migration
    assert "CREATE TABLE IF NOT EXISTS tenant_event_publication_cursors" in migration
    assert "CREATE TABLE IF NOT EXISTS realtime_events" in migration
    assert "UNIQUE (tenant_id, tenant_sequence)" in migration
    assert "UNIQUE (tenant_id, aggregate_type, aggregate_id, aggregate_sequence)" in migration
    assert "CREATE UNIQUE INDEX IF NOT EXISTS uq_outbox_events_tenant_sequence" in migration
    assert "CREATE UNIQUE INDEX IF NOT EXISTS uq_outbox_events_aggregate_sequence" in migration
    assert "CREATE OR REPLACE FUNCTION oae_notify_realtime_event()" in migration
    assert "PERFORM pg_notify('oae_realtime_event', NEW.id)" in migration


def test_realtime_event_metadata_migration_preserves_correlation_fields():
    migration = migration_files()[3].read_text(encoding="utf-8")

    assert "ALTER TABLE realtime_events ADD COLUMN IF NOT EXISTS correlation_id TEXT" in migration
    assert "ALTER TABLE realtime_events ADD COLUMN IF NOT EXISTS causation_id TEXT" in migration


def test_worker_authorization_migration_binds_approvals_to_tenant_scoped_jobs():
    migration = migration_files()[4].read_text(encoding="utf-8")

    assert "CREATE TABLE IF NOT EXISTS worker_authorizations" in migration
    assert "tenant_id TEXT NOT NULL REFERENCES tenants(id)" in migration
    assert "status IN ('pending', 'approved', 'rejected', 'revoked', 'expired')" in migration
    assert "ALTER TABLE jobs ADD COLUMN IF NOT EXISTS authorization_id TEXT" in migration
    assert "FOREIGN KEY (tenant_id, authorization_id)" in migration


def test_principal_role_migration_tracks_decision_and_revocation_metadata():
    migration = migration_files()[5].read_text(encoding="utf-8")

    assert "ALTER TABLE api_keys ADD COLUMN IF NOT EXISTS principal_id TEXT" in migration
    assert "ALTER TABLE api_keys ADD COLUMN IF NOT EXISTS principal_role TEXT" in migration
    assert "ALTER TABLE worker_authorizations ADD COLUMN IF NOT EXISTS decided_role TEXT" in migration
    assert "ALTER TABLE worker_authorizations ADD COLUMN IF NOT EXISTS revoked_at TIMESTAMPTZ" in migration


def test_migration_ledger_uses_fixed_queries_for_its_fixed_table_name():
    connection = _MigrationConnection()

    assert apply_postgres_migrations(connection, migrations=[]) == []
    queries = [query for query, _ in connection.cursor_instance.calls]

    # Advisory lock first: concurrent background instances serialise
    # instead of racing DDL.
    assert queries == [MIGRATION_LOCK_SQL, CREATE_MIGRATION_TABLE_SQL, SELECT_APPLIED_MIGRATIONS_SQL]
    assert "{" not in CREATE_MIGRATION_TABLE_SQL
    assert "{" not in SELECT_APPLIED_MIGRATIONS_SQL
    assert "%s" in INSERT_MIGRATION_SQL
    assert connection.committed is True


@pytest.mark.postgres_integration
@pytest.mark.skipif(not os.environ.get("OAE_POSTGRES_TEST_URL"), reason="isolated PostgreSQL test URL not configured")
def test_all_postgres_migrations_apply_in_an_isolated_schema():
    import psycopg

    schema = f"oae_migration_test_{uuid4().hex}"
    with psycopg.connect(os.environ["OAE_POSTGRES_TEST_URL"]) as connection:
        connection.execute(f'CREATE SCHEMA "{schema}"')
        try:
            connection.execute(f'SET search_path TO "{schema}"')
            # Reuse the same base-schema bootstrap used by the API and migration CLI.
            _bootstrap_postgres(
                _ConnectionAdapter(connection, "postgres"),
                os.environ["OAE_POSTGRES_TEST_URL"] + "#schema=" + schema,
            )
            applied = apply_postgres_migrations(connection)
            expected = [path.name for path in migration_files()]
            assert applied == expected

            rows = connection.execute(
                "SELECT table_name FROM information_schema.tables WHERE table_schema = %s",
                (schema,),
            ).fetchall()
            tables = {row[0] for row in rows}
            assert {
                "oae_projects",
                "oae_memory_records",
                "oae_tasks",
                "oae_execution_runs",
                "oae_checkpoints",
                "oae_decisions",
                "oae_conversation_state",
            } <= tables
            ledger = connection.execute(
                "SELECT name FROM oae_schema_migrations ORDER BY name"
            ).fetchall()
            assert {row[0] for row in ledger} == set(expected)
        finally:
            connection.execute("SET search_path TO public")
            connection.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')


def test_ensure_migrations_refuses_worker_only_configuration(monkeypatch):
    monkeypatch.setattr(
        migrations_module.settings, "worker_database_url", "postgresql://oae_worker@db/main"
    )
    with pytest.raises(RuntimeError, match="schema owner"):
        ensure_postgres_migrations("")


def test_ensure_migrations_refuses_to_run_as_worker_role(monkeypatch):
    url = "postgresql://oae_worker@db/main"
    monkeypatch.setattr(migrations_module.settings, "worker_database_url", url)
    with pytest.raises(RuntimeError, match="separate roles"):
        ensure_postgres_migrations(url)


def test_ensure_migrations_bootstraps_applies_and_refreshes_grants(monkeypatch):
    monkeypatch.setattr(
        migrations_module.settings,
        "worker_database_url",
        "postgresql://oae_worker@db/main",
    )
    bootstrapped = []
    monkeypatch.setattr(
        migrations_module,
        "_bootstrap_postgres",
        lambda adapter, url: bootstrapped.append(url),
    )
    connection = _MigrationConnection()
    applied = ensure_postgres_migrations(
        "postgresql://owner@db/main", connect=lambda _url: connection
    )
    # Fake ledger is empty, so every migration is applied exactly once,
    # then worker grants are refreshed for the newly created tables.
    assert applied == [path.name for path in migration_files()]
    assert bootstrapped == ["postgresql://owner@db/main"]
    queries = [query for query, _ in connection.cursor_instance.calls]
    assert queries[0] == MIGRATION_LOCK_SQL
    assert any("GRANT SELECT, INSERT, UPDATE, DELETE" in q for q in queries)
    assert connection.committed is True


@pytest.mark.postgres_integration
@pytest.mark.skipif(not os.environ.get("OAE_POSTGRES_TEST_URL"), reason="isolated PostgreSQL test URL not configured")
def test_ensure_migrations_on_fresh_database_creates_worker_tables():
    """Production regression: bootstrap-only DB has no workers/outbox_events.

    Auto-migrate on background start must create them (and be a no-op on
    the second start), without a separate oae-migrate run.
    """
    import psycopg
    from psycopg import sql

    base_url = os.environ["OAE_POSTGRES_TEST_URL"]
    database = f"oae_automigrate_test_{uuid4().hex}"
    with psycopg.connect(base_url, autocommit=True) as connection:
        connection.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)))
    fresh_url = base_url.rsplit("/", 1)[0] + "/" + database
    try:
        applied = ensure_postgres_migrations(fresh_url)
        assert applied == [path.name for path in migration_files()]
        assert ensure_postgres_migrations(fresh_url) == []
        with psycopg.connect(fresh_url) as connection:
            tables = {
                row[0]
                for row in connection.execute(
                    "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
                ).fetchall()
            }
            assert {"workers", "outbox_events", "worker_authorizations"} <= tables
    finally:
        with psycopg.connect(base_url, autocommit=True) as connection:
            connection.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(
                    sql.Identifier(database)
                )
            )
