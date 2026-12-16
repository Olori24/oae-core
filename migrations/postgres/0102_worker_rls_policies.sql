-- Cross-tenant worker access WITHOUT BYPASSRLS.
--
-- Managed PostgreSQL (e.g. Enzonic) console users are not superusers, so
-- CREATE ROLE ... BYPASSRLS fails with 42501. BYPASSRLS is not needed:
-- a permissive policy scoped TO the worker role grants that role -- and
-- only that role -- access to every row, while the API role remains bound
-- by the oae_tenant_isolation policies. Permissive policies are OR'd, but
-- a policy with a TO clause applies only to the named roles, so tenant
-- isolation for every other role is unchanged.
--
-- Security properties of the worker role under this design:
--   * NOBYPASSRLS, NOSUPERUSER, NOCREATEDB, NOCREATEROLE (enforced below
--     when the migration can alter the role).
--   * Not the table owner and holding no DDL grants, so it cannot alter
--     or drop policies, disable RLS, or change table definitions.
--   * DML only, via explicit GRANTs in the deployment procedure
--     (docs/DEPLOYMENT.md). This migration deliberately does not GRANT:
--     table privileges are an operator decision, and the migration may
--     run in environments (tests, other schemas) with no worker login.
--
-- Idempotent: safe to re-run. If the oae_worker role does not exist yet,
-- it is created NOLOGIN (the operator then sets LOGIN + password and the
-- GRANTs); if the migration user lacks CREATEROLE, role creation is
-- skipped with a notice and the operator must create the role and re-run
-- this migration (or run the equivalent SQL in docs/DEPLOYMENT.md).

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'oae_worker') THEN
        BEGIN
            CREATE ROLE oae_worker NOLOGIN NOBYPASSRLS NOSUPERUSER
                NOCREATEDB NOCREATEROLE NOREPLICATION;
        EXCEPTION WHEN insufficient_privilege THEN
            RAISE NOTICE 'oae_worker role missing and migration user lacks '
                'CREATEROLE; create the role and re-run migration 0102';
        END;
    END IF;
END $$;

DO $$
DECLARE
    table_name text;
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'oae_worker') THEN
        RETURN;
    END IF;

    -- Strip any privilege escalation if the role pre-existed with it.
    -- Guarded: altering another role needs CREATEROLE/admin; on managed
    -- Postgres the role creator can do this, other migration users may
    -- not. Failure here must not block policy creation, but is loud.
    BEGIN
        ALTER ROLE oae_worker NOBYPASSRLS NOSUPERUSER NOCREATEDB
            NOCREATEROLE NOREPLICATION;
    EXCEPTION WHEN insufficient_privilege THEN
        RAISE WARNING 'could not harden oae_worker role attributes; '
            'verify rolbypassrls/rolsuper are false manually';
    END;

    -- One permissive, worker-only policy on every RLS-enabled table in
    -- the current schema (covers present and, on re-run, future tables).
    FOR table_name IN
        SELECT c.relname
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = current_schema()
          AND c.relkind = 'r'
          AND c.relrowsecurity
    LOOP
        EXECUTE format('DROP POLICY IF EXISTS oae_worker_access ON %I', table_name);
        EXECUTE format(
            'CREATE POLICY oae_worker_access ON %I '
            'FOR ALL TO oae_worker USING (true) WITH CHECK (true)',
            table_name
        );
    END LOOP;
END $$;
