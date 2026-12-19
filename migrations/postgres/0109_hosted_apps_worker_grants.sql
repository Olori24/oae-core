-- Hosted apps: schema-owner DDL + worker DML grants, no runtime DDL.
--
-- Live failure this fixes: prompt-mission jobs executed by the
-- background worker (role oae_worker, DML-only, no CREATE on schema
-- public) ran CREATE TABLE IF NOT EXISTS hosted_apps at runtime and
-- died with "permission denied for schema public", so builds never
-- reached a hosted URL. PostgreSQL checks the CREATE privilege even
-- when the table already exists.
--
-- Runtime code no longer runs DDL for prompt missions (see
-- prompt_missions._ensure_tables). This migration, applied as the
-- schema owner by background auto-migrate / oae-migrate, is the
-- proper home for the table, the worker RLS policies for the
-- prompt-mission tables (created in 0103, after the 0102 policy
-- loop ran), and the worker's DML grants. Idempotent throughout.

CREATE TABLE IF NOT EXISTS hosted_apps (
    slug TEXT PRIMARY KEY, mission_id TEXT NOT NULL UNIQUE, tenant_id TEXT NOT NULL,
    name TEXT NOT NULL, html TEXT NOT NULL, sha256 TEXT NOT NULL,
    status TEXT NOT NULL, created_at TEXT NOT NULL, deployed_at TEXT
);

DO $$
DECLARE
    table_name text;
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'oae_worker') THEN
        RAISE NOTICE 'oae_worker role missing; skipping hosted-apps worker '
            'grants/policies -- create the role (docs/DEPLOYMENT.md) and '
            're-run migrations so the worker can execute prompt missions';
        RETURN;
    END IF;

    BEGIN
        EXECUTE format('GRANT USAGE ON SCHEMA %I TO oae_worker', current_schema());
        -- DML only: the worker inserts/updates hosted_apps and the
        -- prompt-mission tables; it must never hold CREATE/DDL rights.
        EXECUTE format(
            'GRANT SELECT, INSERT, UPDATE, DELETE ON '
            'hosted_apps, prompt_missions, prompt_mission_events, '
            'prompt_preview_artifacts TO oae_worker'
        );
        IF to_regclass('prompt_mission_events_seq_seq') IS NOT NULL THEN
            EXECUTE 'GRANT USAGE, SELECT ON SEQUENCE '
                'prompt_mission_events_seq_seq TO oae_worker';
        END IF;
    EXCEPTION WHEN insufficient_privilege THEN
        RAISE WARNING 'could not grant prompt-mission DML to oae_worker; '
            'run the GRANTs in docs/DEPLOYMENT.md as the table owner';
    END;

    -- Worker-only permissive policy on every RLS table in this schema,
    -- covering prompt_missions/prompt_mission_events (0103) and any
    -- future RLS table, same design as migration 0102.
    FOR table_name IN
        SELECT c.relname
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = current_schema()
          AND c.relkind = 'r'
          AND c.relrowsecurity
    LOOP
        BEGIN
            EXECUTE format('DROP POLICY IF EXISTS oae_worker_access ON %I', table_name);
            EXECUTE format(
                'CREATE POLICY oae_worker_access ON %I '
                'FOR ALL TO oae_worker USING (true) WITH CHECK (true)',
                table_name
            );
        EXCEPTION WHEN insufficient_privilege THEN
            RAISE WARNING 'could not create oae_worker_access policy on %; '
                'run migration 0102/0109 policy SQL as the table owner', table_name;
        END;
    END LOOP;
END $$;
