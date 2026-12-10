-- Keep existing organization caps in their original USD currency. New limits are explicitly INR.
ALTER TABLE reimbursement_policies
    ADD COLUMN currency text CHECK (currency IN ('USD', 'INR')),
    ADD COLUMN legacy_usd_limit_cents integer CHECK (legacy_usd_limit_cents IS NULL OR legacy_usd_limit_cents >= 0);

UPDATE reimbursement_policies SET currency = 'USD' WHERE currency IS NULL;

ALTER TABLE reimbursement_policies
    ALTER COLUMN currency SET NOT NULL,
    ALTER COLUMN currency SET DEFAULT 'INR';
