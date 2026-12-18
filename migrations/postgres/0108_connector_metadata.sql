-- Mature connectors: auth method, account, scopes, health metadata.
ALTER TABLE tool_connections ADD COLUMN IF NOT EXISTS auth_method TEXT NOT NULL DEFAULT 'token';
ALTER TABLE tool_connections ADD COLUMN IF NOT EXISTS account_label TEXT;
ALTER TABLE tool_connections ADD COLUMN IF NOT EXISTS scopes TEXT NOT NULL DEFAULT '[]';
ALTER TABLE tool_connections ADD COLUMN IF NOT EXISTS last_tested_at TEXT;
ALTER TABLE tool_connections ADD COLUMN IF NOT EXISTS last_error TEXT;
