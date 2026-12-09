-- Apply once to a database initialized with the original 20-scenario minimum.
BEGIN;
ALTER TABLE risk.risk_run DROP CONSTRAINT risk_run_lookback_check;
ALTER TABLE risk.risk_run ADD CONSTRAINT risk_run_lookback_check
    CHECK (lookback BETWEEN 1 AND 5000);
COMMIT;
