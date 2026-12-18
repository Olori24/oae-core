"""Tracked PostgreSQL schema migrations for OAE production persistence.

Migrations are applied by ``oae-migrate`` or automatically when the
background service starts (see :func:`ensure_postgres_migrations`). The
production incident behind the auto-migrate path: the API bootstrap creates
only the legacy base schema, so a fresh production database has no
``workers``/``outbox_events`` tables until the versioned migrations run --
the worker and relay loops then fail with ``relation ... does not exist``
even though the threads start. Applying migrations on background start,
under an advisory lock, makes the deployment self-healing and idempotent:
concurrent instances serialise, and an up-to-date database is a no-op.
"""

import argparse
import logging
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from oae.api.config import settings
from oae.api.db import _bootstrap_postgres, _ConnectionAdapter

logger = logging.getLogger("oae.api.migrations")

MIGRATIONS_DIRECTORY = Path(__file__).parents[3] / "migrations" / "postgres"
MIGRATION_TABLE = "oae_schema_migrations"
# Serialise concurrent migrators (e.g. several warm serverless background
# instances starting at once). Transaction-scoped: released on commit or
# rollback, so a crashed migrator never leaves the lock held.
MIGRATION_LOCK_SQL = "SELECT pg_advisory_xact_lock(hashtextextended('oae:schema-migrations', 0))"
CREATE_MIGRATION_TABLE_SQL = (
    "CREATE TABLE IF NOT EXISTS oae_schema_migrations ("
    "name TEXT PRIMARY KEY, applied_at TIMESTAMPTZ NOT NULL DEFAULT now()"
    ")"
)
SELECT_APPLIED_MIGRATIONS_SQL = "SELECT name FROM oae_schema_migrations"
INSERT_MIGRATION_SQL = "INSERT INTO oae_schema_migrations (name) VALUES (%s)"
WORKER_ROLE_EXISTS_SQL = "SELECT 1 FROM pg_roles WHERE rolname = 'oae_worker'"


def migration_files(directory: Path = MIGRATIONS_DIRECTORY) -> list[Path]:
    """Return the ordered, versioned PostgreSQL migration files."""
    return sorted(path for path in directory.glob("[0-9][0-9][0-9][0-9]_*.sql") if path.is_file())


def apply_postgres_migrations(connection, migrations: Iterable[Path] | None = None) -> list[str]:
    """Apply each unapplied migration in one locked transaction.

    All-or-nothing: either every pending migration and its ledger row
    commit together, or none do and the next start retries from the same
    state. Migration SQL is written idempotently (``IF NOT EXISTS`` /
    guarded constraints and policies), so objects the API bootstrap may
    already have created do not block applying the ledger.
    """
    pending = list(migrations) if migrations is not None else migration_files()
    applied: list[str] = []
    with connection.cursor() as cursor:
        cursor.execute(MIGRATION_LOCK_SQL)
        cursor.execute(CREATE_MIGRATION_TABLE_SQL)
        cursor.execute(SELECT_APPLIED_MIGRATIONS_SQL)
        completed = {row[0] for row in cursor.fetchall()}
        for migration in pending:
            if migration.name in completed:
                continue
            cursor.execute(migration.read_text(encoding="utf-8"))
            cursor.execute(INSERT_MIGRATION_SQL, (migration.name,))
            applied.append(migration.name)
    connection.commit()
    return applied


def _refresh_worker_grants(connection) -> bool:
    """Best-effort DML grants for ``oae_worker`` on the current schema.

    Grants issued before the migration tables existed only cover future
    tables through default privileges of the granting role; if the
    migration user differs, newly created tables (``workers``,
    ``outbox_events``, ...) would deny the worker. Re-granting after
    migrating closes that gap. Runs in its own transaction and never
    fails startup: a migration user without grant authority logs a
    warning and the operator re-runs the GRANTs from docs/DEPLOYMENT.md.
    """
    try:
        with connection.cursor() as cursor:
            cursor.execute(WORKER_ROLE_EXISTS_SQL)
            if cursor.fetchone() is None:
                connection.rollback()
                return False
            cursor.execute(
                "DO $$ BEGIN "
                "EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES "
                "IN SCHEMA %I TO oae_worker', current_schema()); "
                "EXECUTE format('GRANT USAGE, SELECT ON ALL SEQUENCES "
                "IN SCHEMA %I TO oae_worker', current_schema()); "
                "END $$"
            )
        connection.commit()
        return True
    except Exception:
        connection.rollback()
        logger.exception(
            "worker_grant_refresh_failed; re-run the oae_worker GRANTs from docs/DEPLOYMENT.md"
        )
        return False


def ensure_postgres_migrations(
    database_url: str | None = None,
    *,
    connect: Callable[[str], Any] | None = None,
) -> list[str]:
    """Bootstrap the base schema and apply pending migrations; return applied names.

    Must run as the schema owner (``DATABASE_URL``), never as the
    DML-only ``oae_worker`` role, which cannot execute DDL. Refuses to
    run when only the worker URL is configured or when both URLs are the
    same, so a misconfigured background service fails loudly at start
    instead of looping on missing relations.
    """
    url = (database_url or settings.resolved_database_url or "").strip()
    if not url.lower().startswith(("postgres://", "postgresql://")):
        raise RuntimeError(
            "Auto-migrate requires a PostgreSQL DATABASE_URL (schema owner); "
            "OAE_WORKER_DATABASE_URL alone cannot apply migrations. Set "
            "DATABASE_URL on the background service or AUTO_MIGRATE_ENABLED=false "
            "and run oae-migrate separately."
        )
    worker_url = settings.resolved_worker_database_url
    if worker_url and url == worker_url:
        raise RuntimeError(
            "Auto-migrate refuses to run as the worker role: DATABASE_URL and "
            "OAE_WORKER_DATABASE_URL must use separate roles."
        )
    if connect is None:
        import psycopg

        # prepare_threshold=None: transaction-mode pooler safety (see db.py).
        connect = lambda url: psycopg.connect(  # noqa: E731
            url, prepare_threshold=None, connect_timeout=10
        )
    with connect(url) as connection:
        # Initialize the existing base schema before applying versioned
        # migrations. The API bootstrap and the migration path must use
        # the same ordered foundation.
        _bootstrap_postgres(_ConnectionAdapter(connection, "postgres"), url)
        applied = apply_postgres_migrations(connection)
        _refresh_worker_grants(connection)
    if applied:
        logger.info("postgres_migrations_applied applied=%s", applied)
    else:
        logger.info("postgres_migrations_up_to_date")
    return applied


def main() -> int:
    parser = argparse.ArgumentParser(description="Apply OAE PostgreSQL schema migrations.")
    parser.add_argument("--dry-run", action="store_true", help="Print pending migration names without applying them.")
    args = parser.parse_args()
    if settings.database_backend != "postgres":
        raise SystemExit("A PostgreSQL DATABASE_URL is required to apply OAE production migrations.")

    if args.dry_run:
        for migration in migration_files():
            print(migration.name)
        return 0

    applied = ensure_postgres_migrations()
    print("No pending migrations." if not applied else f"Applied: {', '.join(applied)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
