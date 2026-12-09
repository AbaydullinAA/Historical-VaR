CREATE EXTENSION IF NOT EXISTS btree_gist;
CREATE SCHEMA risk;
SET search_path = risk, public;

CREATE TABLE portfolio (
    portfolio_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    code text NOT NULL UNIQUE CHECK (code <> ''),
    name text NOT NULL CHECK (name <> '')
);

CREATE TABLE instrument (
    instrument_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    ticker text NOT NULL UNIQUE CHECK (ticker <> ''),
    name text NOT NULL CHECK (name <> '')
);

CREATE TABLE portfolio_snapshot (
    snapshot_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    portfolio_id bigint NOT NULL REFERENCES portfolio,
    as_of date NOT NULL,
    revision integer NOT NULL CHECK (revision > 0),
    published boolean NOT NULL DEFAULT false,
    UNIQUE (portfolio_id, as_of, revision)
);

CREATE TABLE position (
    snapshot_id bigint NOT NULL REFERENCES portfolio_snapshot,
    instrument_id bigint NOT NULL REFERENCES instrument,
    quantity integer NOT NULL CHECK (quantity > 0),
    PRIMARY KEY (snapshot_id, instrument_id)
);

CREATE TABLE price_set (
    price_set_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_name text NOT NULL,
    sha256 text NOT NULL UNIQUE CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    sealed boolean NOT NULL DEFAULT false
);

CREATE TABLE price (
    price_set_id bigint NOT NULL REFERENCES price_set,
    trade_date date NOT NULL,
    instrument_id bigint NOT NULL REFERENCES instrument,
    close numeric(18,8) NOT NULL CHECK (close > 0 AND close <> 'NaN'::numeric),
    PRIMARY KEY (price_set_id, trade_date, instrument_id)
);

CREATE TABLE risk_limit (
    limit_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    portfolio_id bigint NOT NULL REFERENCES portfolio,
    valid_from date NOT NULL,
    valid_to date NOT NULL,
    amount numeric(18,2) NOT NULL CHECK (amount > 0 AND amount <> 'NaN'::numeric),
    CHECK (valid_from < valid_to),
    EXCLUDE USING gist (portfolio_id WITH =, daterange(valid_from, valid_to, '[)') WITH &&)
);

CREATE TABLE risk_run (
    run_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    snapshot_id bigint NOT NULL REFERENCES portfolio_snapshot,
    price_set_id bigint NOT NULL REFERENCES price_set,
    limit_id bigint REFERENCES risk_limit,
    lookback integer NOT NULL CHECK (lookback BETWEEN 1 AND 5000),
    method text NOT NULL DEFAULT 'historical-95-v1' CHECK (method = 'historical-95-v1'),
    portfolio_value numeric(20,2) NOT NULL
        CHECK (portfolio_value >= 0 AND portfolio_value <> 'NaN'::numeric),
    var_amount numeric(20,2) CHECK (var_amount >= 0 AND var_amount <> 'NaN'::numeric),
    completed_at timestamptz,
    CHECK ((completed_at IS NULL) = (var_amount IS NULL))
);

CREATE TABLE scenario_result (
    run_id bigint NOT NULL REFERENCES risk_run,
    trade_date date NOT NULL,
    previous_date date NOT NULL,
    pnl numeric(20,2) NOT NULL CHECK (pnl <> 'NaN'::numeric),
    CHECK (previous_date < trade_date),
    PRIMARY KEY (run_id, trade_date)
);

CREATE INDEX run_snapshot_idx ON risk_run (snapshot_id, run_id DESC);
CREATE INDEX scenario_loss_idx ON scenario_result (run_id, pnl, trade_date);

-- A common row lock serializes changes in a child table with sealing its parent.
CREATE FUNCTION guard_position() RETURNS trigger LANGUAGE plpgsql
SET search_path = risk, pg_temp AS $$
DECLARE parent_id bigint;
DECLARE locked boolean;
BEGIN
    IF TG_OP = 'UPDATE' AND NEW.snapshot_id <> OLD.snapshot_id THEN
        RAISE EXCEPTION 'A position cannot move to another snapshot';
    END IF;
    parent_id := CASE WHEN TG_OP = 'DELETE' THEN OLD.snapshot_id ELSE NEW.snapshot_id END;
    SELECT published INTO locked FROM portfolio_snapshot WHERE snapshot_id = parent_id FOR UPDATE;
    IF locked IS DISTINCT FROM false THEN
        RAISE EXCEPTION 'Snapshot % must be a draft', parent_id;
    END IF;
    RETURN CASE WHEN TG_OP = 'DELETE' THEN OLD ELSE NEW END;
END;
$$;

CREATE FUNCTION guard_snapshot() RETURNS trigger LANGUAGE plpgsql
SET search_path = risk, pg_temp AS $$
BEGIN
    IF TG_OP <> 'INSERT' AND OLD.published THEN
        RAISE EXCEPTION 'Published snapshots are immutable';
    END IF;
    IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
    IF NEW.published AND (TG_OP = 'INSERT' OR NOT EXISTS (
        SELECT 1 FROM position WHERE snapshot_id = NEW.snapshot_id
    )) THEN
        RAISE EXCEPTION 'Publish only an existing draft with positions';
    END IF;
    RETURN NEW;
END;
$$;

CREATE FUNCTION guard_price() RETURNS trigger LANGUAGE plpgsql
SET search_path = risk, pg_temp AS $$
DECLARE parent_id bigint;
DECLARE locked boolean;
BEGIN
    IF TG_OP = 'UPDATE' AND NEW.price_set_id <> OLD.price_set_id THEN
        RAISE EXCEPTION 'A quote cannot move to another price set';
    END IF;
    parent_id := CASE WHEN TG_OP = 'DELETE' THEN OLD.price_set_id ELSE NEW.price_set_id END;
    SELECT sealed INTO locked FROM price_set WHERE price_set_id = parent_id FOR UPDATE;
    IF locked IS DISTINCT FROM false THEN
        RAISE EXCEPTION 'Price set % must be open', parent_id;
    END IF;
    RETURN CASE WHEN TG_OP = 'DELETE' THEN OLD ELSE NEW END;
END;
$$;

CREATE FUNCTION guard_price_set() RETURNS trigger LANGUAGE plpgsql
SET search_path = risk, pg_temp AS $$
BEGIN
    IF TG_OP <> 'INSERT' AND OLD.sealed THEN
        RAISE EXCEPTION 'Sealed price sets are immutable';
    END IF;
    IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
    IF NEW.sealed AND (TG_OP = 'INSERT' OR NOT EXISTS (
        SELECT 1 FROM price WHERE price_set_id = NEW.price_set_id
    )) THEN
        RAISE EXCEPTION 'Seal only an existing set with quotes';
    END IF;
    RETURN NEW;
END;
$$;

CREATE FUNCTION guard_run() RETURNS trigger LANGUAGE plpgsql
SET search_path = risk, pg_temp AS $$
DECLARE snapshot_portfolio bigint;
DECLARE valuation_date date;
DECLARE expected_var numeric;
DECLARE scenarios integer;
BEGIN
    IF TG_OP <> 'INSERT' AND OLD.completed_at IS NOT NULL THEN
        RAISE EXCEPTION 'Completed runs are immutable';
    END IF;
    IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
    IF TG_OP = 'INSERT' AND NEW.completed_at IS NOT NULL THEN
        RAISE EXCEPTION 'Insert the run before adding its scenarios';
    END IF;
    IF TG_OP = 'UPDATE' AND
       (NEW.run_id, NEW.snapshot_id, NEW.price_set_id, NEW.limit_id, NEW.lookback,
        NEW.method, NEW.portfolio_value) IS DISTINCT FROM
       (OLD.run_id, OLD.snapshot_id, OLD.price_set_id, OLD.limit_id, OLD.lookback,
        OLD.method, OLD.portfolio_value) THEN
        RAISE EXCEPTION 'Run inputs are immutable';
    END IF;
    SELECT portfolio_id, as_of INTO snapshot_portfolio, valuation_date
    FROM portfolio_snapshot WHERE snapshot_id = NEW.snapshot_id AND published;
    IF NOT FOUND OR NOT EXISTS (
        SELECT 1 FROM price_set WHERE price_set_id = NEW.price_set_id AND sealed
    ) THEN
        RAISE EXCEPTION 'Runs require a published snapshot and a sealed price set';
    END IF;
    IF NEW.limit_id IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM risk_limit WHERE limit_id = NEW.limit_id AND portfolio_id = snapshot_portfolio
        AND valuation_date >= valid_from AND valuation_date < valid_to
    ) THEN
        RAISE EXCEPTION 'The applied limit must cover the snapshot portfolio and date';
    END IF;
    IF NEW.completed_at IS NOT NULL THEN
        IF NOT EXISTS (SELECT 1 FROM price
                       WHERE price_set_id = NEW.price_set_id AND trade_date = valuation_date)
           OR EXISTS (
               WITH recent AS (
                   SELECT DISTINCT trade_date FROM price
                   WHERE price_set_id = NEW.price_set_id AND trade_date <= valuation_date
                   ORDER BY trade_date DESC LIMIT (NEW.lookback + 1)
               ), expected AS (
                   SELECT trade_date, lag(trade_date) OVER (ORDER BY trade_date) AS previous_date
                   FROM recent
               )
               SELECT trade_date, previous_date FROM scenario_result WHERE run_id = NEW.run_id
               EXCEPT
               SELECT trade_date, previous_date FROM expected WHERE previous_date IS NOT NULL
           ) THEN
            RAISE EXCEPTION 'Scenarios must match consecutive dates in the saved price window';
        END IF;
        SELECT count(*) INTO scenarios FROM scenario_result WHERE run_id = NEW.run_id;
        SELECT greatest(0, -pnl) INTO expected_var
        FROM scenario_result WHERE run_id = NEW.run_id
        ORDER BY pnl DESC, trade_date
        OFFSET ((95 * NEW.lookback + 99) / 100 - 1) LIMIT 1;
        IF scenarios <> NEW.lookback OR NEW.var_amount IS DISTINCT FROM expected_var THEN
            RAISE EXCEPTION 'Scenario count or historical VaR does not match the run';
        END IF;
    END IF;
    RETURN NEW;
END;
$$;

CREATE FUNCTION guard_scenario() RETURNS trigger LANGUAGE plpgsql
SET search_path = risk, pg_temp AS $$
DECLARE parent_id bigint;
DECLARE finished timestamptz;
DECLARE valuation_date date;
BEGIN
    IF TG_OP = 'UPDATE' AND NEW.run_id <> OLD.run_id THEN
        RAISE EXCEPTION 'A scenario cannot move to another run';
    END IF;
    parent_id := CASE WHEN TG_OP = 'DELETE' THEN OLD.run_id ELSE NEW.run_id END;
    SELECT r.completed_at, s.as_of INTO finished, valuation_date
    FROM risk_run r JOIN portfolio_snapshot s USING (snapshot_id)
    WHERE r.run_id = parent_id FOR UPDATE OF r;
    IF NOT FOUND OR finished IS NOT NULL THEN
        RAISE EXCEPTION 'Scenario changes require an open run';
    END IF;
    IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
    IF NEW.trade_date > valuation_date THEN
        RAISE EXCEPTION 'Scenario date cannot follow valuation date';
    END IF;
    RETURN NEW;
END;
$$;

CREATE FUNCTION guard_limit() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'Limit periods are immutable; insert the next period';
END;
$$;

CREATE TRIGGER position_guard BEFORE INSERT OR UPDATE OR DELETE ON position
FOR EACH ROW EXECUTE FUNCTION guard_position();
CREATE TRIGGER snapshot_guard BEFORE INSERT OR UPDATE OR DELETE ON portfolio_snapshot
FOR EACH ROW EXECUTE FUNCTION guard_snapshot();
CREATE TRIGGER price_guard BEFORE INSERT OR UPDATE OR DELETE ON price
FOR EACH ROW EXECUTE FUNCTION guard_price();
CREATE TRIGGER price_set_guard BEFORE INSERT OR UPDATE OR DELETE ON price_set
FOR EACH ROW EXECUTE FUNCTION guard_price_set();
CREATE TRIGGER run_guard BEFORE INSERT OR UPDATE OR DELETE ON risk_run
FOR EACH ROW EXECUTE FUNCTION guard_run();
CREATE TRIGGER scenario_guard BEFORE INSERT OR UPDATE OR DELETE ON scenario_result
FOR EACH ROW EXECUTE FUNCTION guard_scenario();
CREATE TRIGGER limit_guard BEFORE UPDATE OR DELETE ON risk_limit
FOR EACH ROW EXECUTE FUNCTION guard_limit();

CREATE VIEW completed_risk AS
SELECT r.run_id, p.portfolio_id, p.code, s.as_of, s.revision, r.price_set_id,
       r.lookback, r.method, r.portfolio_value, r.var_amount, r.limit_id,
       l.amount AS limit_amount, r.completed_at,
       CASE WHEN l.amount IS NOT NULL THEN greatest(r.var_amount - l.amount, 0) END AS excess,
       CASE WHEN l.amount IS NULL THEN 'NO_LIMIT'
            WHEN r.var_amount > l.amount THEN 'BREACH'
            ELSE 'OK' END AS status
FROM risk_run r
JOIN portfolio_snapshot s USING (snapshot_id)
JOIN portfolio p USING (portfolio_id)
LEFT JOIN risk_limit l ON l.limit_id = r.limit_id
WHERE r.completed_at IS NOT NULL;
