"""Worker access without BYPASSRLS (migration 0102).

The oae_worker role gets a permissive policy scoped TO itself on every
RLS table; every other role stays bound by tenant isolation. These tests
run against real PostgreSQL (skipped without OAE_POSTGRES_TEST_URL).
"""

from pathlib import Path

import pytest

from tests.postgres_integration import postgres_connection

pytestmark = pytest.mark.postgres_integration

MIGRATION = (
    Path(__file__).parents[1]
    / "migrations"
    / "postgres"
    / "0102_worker_rls_policies.sql"
)


def _seed(cursor):
    cursor.execute(
        "INSERT INTO tenants (id, name, created_at) VALUES "
        "('tenant-a', 'A', '2026-12-16'), ('tenant-b', 'B', '2026-12-16') "
        "ON CONFLICT (id) DO NOTHING"
    )
    for tenant in ("tenant-a", "tenant-b"):
        cursor.execute(
            "INSERT INTO jobs (id, tenant_id, status, operation, payload,"
            " created_at, updated_at) VALUES (%s, %s, 'queued', 'noop',"
            " '{}', '2026-12-16', '2026-12-16') ON CONFLICT (id) DO NOTHING",
            (f"job-{tenant}", tenant),
        )


def _prepare_roles(cursor):
    # Migration 0102 already ran via the fixture; re-running must be safe.
    cursor.execute(MIGRATION.read_text(encoding="utf-8"))
    cursor.execute(
        "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles"
        " WHERE rolname = 'oae_api_test') THEN"
        " CREATE ROLE oae_api_test NOLOGIN NOBYPASSRLS; END IF; END $$"
    )
    cursor.execute("GRANT USAGE ON SCHEMA public TO oae_worker, oae_api_test")
    # Fixture schema is disposable and search_path-scoped; grant there too.
    cursor.execute(
        "SELECT current_schema()"
    )
    schema = cursor.fetchone()[0]
    for role in ("oae_worker", "oae_api_test"):
        cursor.execute(f'GRANT USAGE ON SCHEMA "{schema}" TO {role}')
        cursor.execute(
            f'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES'
            f' IN SCHEMA "{schema}" TO {role}'
        )


def test_worker_role_has_no_bypassrls(postgres_schema):
    with postgres_connection(postgres_schema) as connection:
        with connection.cursor() as cursor:
            _prepare_roles(cursor)
            cursor.execute(
                "SELECT rolbypassrls, rolsuper, rolcreaterole, rolcreatedb"
                " FROM pg_roles WHERE rolname = 'oae_worker'"
            )
            assert cursor.fetchone() == (False, False, False, False)
            cursor.execute(
                "SELECT count(*) FROM pg_policies"
                " WHERE schemaname = current_schema()"
                " AND policyname = 'oae_worker_access'"
                " AND roles = ARRAY['oae_worker']::name[]"
            )
            worker_policies = cursor.fetchone()[0]
            cursor.execute(
                "SELECT count(*) FROM pg_class c"
                " JOIN pg_namespace n ON n.oid = c.relnamespace"
                " WHERE n.nspname = current_schema() AND c.relkind = 'r'"
                " AND c.relrowsecurity"
            )
            assert worker_policies == cursor.fetchone()[0] > 0
        connection.commit()


def test_worker_sees_all_tenants_api_role_isolated(postgres_schema):
    with postgres_connection(postgres_schema) as connection:
        with connection.cursor() as cursor:
            _prepare_roles(cursor)
            _seed(cursor)

            # Worker: cross-tenant claim view, no tenant setting needed.
            cursor.execute("SET LOCAL ROLE oae_worker")
            cursor.execute("SELECT tenant_id FROM jobs ORDER BY tenant_id")
            assert [row[0] for row in cursor.fetchall()] == [
                "tenant-a",
                "tenant-b",
            ]
            # Worker can also write across tenants (relay projection).
            cursor.execute(
                "UPDATE jobs SET status = 'running' WHERE id = 'job-tenant-b'"
            )
            assert cursor.rowcount == 1
            cursor.execute("RESET ROLE")

            # API role: only its tenant, and cannot write another tenant.
            cursor.execute("SET LOCAL ROLE oae_api_test")
            cursor.execute("SELECT set_config('oae.tenant_id', 'tenant-a', true)")
            cursor.execute("SELECT tenant_id FROM jobs")
            assert [row[0] for row in cursor.fetchall()] == ["tenant-a"]
            cursor.execute(
                "UPDATE jobs SET status = 'running' WHERE id = 'job-tenant-b'"
            )
            assert cursor.rowcount == 0
            with pytest.raises(Exception, match="row-level security"):
                cursor.execute(
                    "INSERT INTO jobs (id, tenant_id, status, operation,"
                    " payload, created_at, updated_at) VALUES"
                    " ('job-foreign', 'tenant-b', 'queued', 'noop', '{}',"
                    " '2026-12-16', '2026-12-16')"
                )
            connection.rollback()
