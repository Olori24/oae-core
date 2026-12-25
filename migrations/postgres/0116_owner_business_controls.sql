-- Owner business controls: inventory + payment/notification state.
CREATE TABLE IF NOT EXISTS mission_inventory (
    tenant_id TEXT NOT NULL,
    mission_id TEXT NOT NULL,
    item_name TEXT NOT NULL,
    stock INTEGER NOT NULL CHECK (stock >= 0),
    updated_at TEXT NOT NULL,
    PRIMARY KEY (tenant_id, mission_id, item_name)
);
CREATE INDEX IF NOT EXISTS idx_mission_inventory_mission
    ON mission_inventory(tenant_id, mission_id);
ALTER TABLE mission_inventory ENABLE ROW LEVEL SECURITY;
ALTER TABLE mission_inventory FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS mission_inventory_tenant_isolation ON mission_inventory;
CREATE POLICY mission_inventory_tenant_isolation ON mission_inventory
    USING (tenant_id = current_setting('oae.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('oae.tenant_id', true));

ALTER TABLE hosted_submissions
    ADD COLUMN IF NOT EXISTS customer_email TEXT,
    ADD COLUMN IF NOT EXISTS payment_status TEXT NOT NULL DEFAULT 'unpaid'
        CHECK (payment_status IN ('unpaid', 'link_sent', 'paid', 'refunded')),
    ADD COLUMN IF NOT EXISTS payment_reference TEXT,
    ADD COLUMN IF NOT EXISTS payment_url TEXT,
    ADD COLUMN IF NOT EXISTS notification_status TEXT NOT NULL DEFAULT 'not_sent';
