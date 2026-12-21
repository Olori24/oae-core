-- Stored order totals include shipping + VAT (commerce defaults).
-- total_ngn = subtotal_ngn + shipping_ngn + vat_ngn for commerce
-- orders; bookings/solar quotes keep shipping/vat at 0. Legacy rows
-- keep NULL subtotal (read path falls back to total_ngn).
ALTER TABLE hosted_submissions
    ADD COLUMN IF NOT EXISTS subtotal_ngn INTEGER CHECK (subtotal_ngn >= 0),
    ADD COLUMN IF NOT EXISTS shipping_ngn INTEGER NOT NULL DEFAULT 0 CHECK (shipping_ngn >= 0),
    ADD COLUMN IF NOT EXISTS vat_ngn INTEGER NOT NULL DEFAULT 0 CHECK (vat_ngn >= 0),
    ADD COLUMN IF NOT EXISTS shipping_zone TEXT;
