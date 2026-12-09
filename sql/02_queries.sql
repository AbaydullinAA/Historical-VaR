-- name: create_portfolio
INSERT INTO risk.portfolio (code, name)
VALUES (%(code)s, %(name)s)
RETURNING portfolio_id, code, name;

-- name: create_draft
INSERT INTO risk.portfolio_snapshot (portfolio_id, as_of, revision)
SELECT portfolio_id, %(as_of)s, %(revision)s
FROM risk.portfolio WHERE code = %(code)s
RETURNING snapshot_id, as_of, revision;

-- name: positions
SELECT s.snapshot_id, p.code, s.as_of, s.revision, s.published, i.ticker, x.quantity
FROM risk.portfolio_snapshot s
JOIN risk.portfolio p USING (portfolio_id)
LEFT JOIN risk.position x USING (snapshot_id)
LEFT JOIN risk.instrument i USING (instrument_id)
WHERE s.snapshot_id = %(snapshot_id)s
ORDER BY i.ticker;

-- name: set_position
INSERT INTO risk.position (snapshot_id, instrument_id, quantity)
SELECT %(snapshot_id)s, instrument_id, %(quantity)s
FROM risk.instrument WHERE ticker = %(ticker)s
ON CONFLICT (snapshot_id, instrument_id)
DO UPDATE SET quantity = EXCLUDED.quantity
RETURNING snapshot_id, instrument_id, quantity;

-- name: delete_position
DELETE FROM risk.position x USING risk.instrument i
WHERE x.instrument_id = i.instrument_id AND i.ticker = %(ticker)s
AND x.snapshot_id = %(snapshot_id)s
RETURNING x.snapshot_id, x.instrument_id;

-- name: publish
UPDATE risk.portfolio_snapshot SET published = true
WHERE snapshot_id = %(snapshot_id)s AND NOT published
RETURNING snapshot_id, as_of, revision;

-- name: set_limit
INSERT INTO risk.risk_limit (portfolio_id, valid_from, valid_to, amount)
SELECT portfolio_id, %(valid_from)s, %(valid_to)s, %(amount)s
FROM risk.portfolio WHERE code = %(code)s
RETURNING limit_id, valid_from, valid_to, amount;

-- name: breaches
WITH latest AS (
    SELECT DISTINCT ON (portfolio_id) *
    FROM risk.completed_risk
    WHERE as_of = %(as_of)s AND lookback = %(lookback)s
    ORDER BY portfolio_id, revision DESC, completed_at DESC, run_id DESC
)
SELECT code, as_of, revision, run_id, var_amount, limit_amount, excess
FROM latest WHERE status = 'BREACH'
ORDER BY excess DESC, code;

-- name: worst
SELECT s.run_id, s.trade_date, s.previous_date, s.pnl, -s.pnl AS signed_loss
FROM risk.scenario_result s JOIN risk.completed_risk r USING (run_id)
WHERE s.run_id = %(run_id)s
ORDER BY s.pnl, s.trade_date LIMIT 5;

-- name: trend
WITH daily AS (
    SELECT DISTINCT ON (as_of) as_of, run_id, revision, price_set_id, var_amount, status
    FROM risk.completed_risk
    WHERE code = %(code)s AND lookback = %(lookback)s
    ORDER BY as_of, revision DESC, completed_at DESC, run_id DESC
)
SELECT *, var_amount - lag(var_amount) OVER (ORDER BY as_of) AS delta
FROM daily ORDER BY as_of;
