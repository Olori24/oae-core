-- Hosted generated deployment: public live URL per mission.
CREATE TABLE IF NOT EXISTS hosted_apps (
    slug TEXT PRIMARY KEY, mission_id TEXT NOT NULL UNIQUE, tenant_id TEXT NOT NULL,
    name TEXT NOT NULL, html TEXT NOT NULL, sha256 TEXT NOT NULL,
    status TEXT NOT NULL, created_at TEXT NOT NULL, deployed_at TEXT
);
