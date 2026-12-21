-- Hosted app submissions: public customers submit orders/bookings from
-- /apps/{slug}; only the owning tenant can read them. The public route
-- resolves the live hosted app first, then inserts inside that tenant's
-- RLS context. Prices/totals are recomputed server-side.
CREATE TABLE IF NOT EXISTS hosted_submissions (
    id TEXT PRIMARY KEY,
    slug TEXT NOT NULL,
    mission_id TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('order', 'booking')),
    customer_name TEXT NOT NULL,
    phone TEXT NOT NULL,
    items JSONB NOT NULL,
    total_ngn INTEGER NOT NULL DEFAULT 0 CHECK (total_ngn >= 0),
    scheduled_date TEXT,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'done')),
    idempotency_key TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (slug, idempotency_key),
    UNIQUE (tenant_id, id)
);

CREATE INDEX IF NOT EXISTS idx_hosted_submissions_tenant_mission_created
    ON hosted_submissions(tenant_id, mission_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_hosted_submissions_slug_created
    ON hosted_submissions(slug, created_at DESC);

ALTER TABLE hosted_submissions ENABLE ROW LEVEL SECURITY;
ALTER TABLE hosted_submissions FORCE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS hosted_submissions_tenant_isolation ON hosted_submissions;
CREATE POLICY hosted_submissions_tenant_isolation ON hosted_submissions
    USING (tenant_id = current_setting('oae.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('oae.tenant_id', true));

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'oae_worker') THEN
        RAISE NOTICE 'oae_worker role missing; skipping hosted-submissions grants';
        RETURN;
    END IF;
    BEGIN
        EXECUTE 'GRANT SELECT, INSERT, UPDATE, DELETE ON hosted_submissions TO oae_worker';
        EXECUTE 'DROP POLICY IF EXISTS oae_worker_access ON hosted_submissions';
        EXECUTE 'CREATE POLICY oae_worker_access ON hosted_submissions '
            'FOR ALL TO oae_worker USING (true) WITH CHECK (true)';
    EXCEPTION WHEN insufficient_privilege THEN
        RAISE WARNING 'could not grant hosted_submissions DML to oae_worker';
    END;
END $$;
