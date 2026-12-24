-- Owner dashboard order lifecycle: pending -> confirmed -> done, or cancelled.
-- Widens the 0110 status CHECK (was pending/done only).
ALTER TABLE hosted_submissions
    DROP CONSTRAINT IF EXISTS hosted_submissions_status_check;
ALTER TABLE hosted_submissions
    ADD CONSTRAINT hosted_submissions_status_check
    CHECK (status IN ('pending', 'confirmed', 'done', 'cancelled'));
