-- Platform-owner /admin (CEO standard 2026-12-25): ban status, audit,
-- stored notifications and safe-support notes. Server-gated to a verified
-- platform-owner email in platform_admin.py; no tenant-facing access.
CREATE TABLE IF NOT EXISTS platform_tenant_status (
    tenant_id TEXT PRIMARY KEY,
    banned INTEGER NOT NULL DEFAULT 0,
    reason TEXT,
    updated_by TEXT,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS platform_admin_audit (
    id TEXT PRIMARY KEY,
    actor_tenant_id TEXT,
    actor_email TEXT,
    action TEXT NOT NULL,
    target_tenant_id TEXT,
    detail TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_platform_audit_created
    ON platform_admin_audit(created_at DESC);
CREATE TABLE IF NOT EXISTS platform_notifications (
    id TEXT PRIMARY KEY,
    tenant_id TEXT,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    created_by TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_platform_notifications_tenant
    ON platform_notifications(tenant_id, created_at DESC);
CREATE TABLE IF NOT EXISTS platform_support_notes (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    note TEXT NOT NULL,
    created_by TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_platform_support_notes_tenant
    ON platform_support_notes(tenant_id, created_at DESC);
