"""PostgreSQL adapter shared by the console and the independent VaR module."""

import csv
import hashlib
import io
import re
from datetime import date
from decimal import Decimal
from pathlib import Path

from psycopg import Connection

from var_method import Result, calculate


ROOT = Path(__file__).resolve().parent
SQL_DIR = ROOT / "sql"


def queries() -> dict[str, str]:
    script = (SQL_DIR / "02_queries.sql").read_text(encoding="utf-8")
    _, *blocks = re.split(r"^-- name: (\w+)\s*\n", script, flags=re.MULTILINE)
    return dict(zip(blocks[::2], blocks[1::2]))


def query(conn: Connection, query_name: str, **parameters):
    return conn.execute(queries()[query_name], parameters)


def import_prices(conn: Connection, path: Path) -> int:
    """Import and seal the exact CSV content in one transaction."""
    raw = path.read_bytes()
    fingerprint = hashlib.sha256(raw).hexdigest()
    records = csv.DictReader(io.StringIO(raw.decode("utf-8-sig"), newline=""))
    if records.fieldnames not in [["trade_date", "ticker", "close"], ["date", "ticker", "close_price"]]:
        raise ValueError("Заголовок CSV должен быть trade_date,ticker,close или date,ticker,close_price")
    date_column, _, price_column = records.fieldnames

    with conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
        # A concurrent importer of these same bytes waits for the unique key.
        inserted = conn.execute(
            """INSERT INTO risk.price_set (source_name, sha256) VALUES (%s, %s)
               ON CONFLICT (sha256) DO NOTHING RETURNING price_set_id""",
            (path.name, fingerprint),
        ).fetchone()
        if inserted is None:
            existing = conn.execute(
                "SELECT price_set_id, sealed FROM risk.price_set WHERE sha256 = %s",
                (fingerprint,),
            ).fetchone()
            if not existing or not existing[1]:
                raise ValueError("Этот файл уже связан с незапечатанным набором цен")
            return existing[0]
        price_set_id = inserted[0]
        instruments = dict(conn.execute(
            "SELECT ticker, instrument_id FROM risk.instrument"
        ).fetchall())
        rows = []
        seen = set()
        for row in records:
            try:
                if None in row or None in row.values():
                    raise ValueError("ожидаются три поля")
                day = date.fromisoformat(row[date_column])
                instrument = instruments[row["ticker"]]
                close = Decimal(row[price_column])
                if (not close.is_finite() or not 0 < close < Decimal("10000000000")
                        or close.as_tuple().exponent < -8):
                    raise ValueError("цена должна быть положительной, до 10 цифр до точки и до 8 после")
                key = (day, instrument)
                if key in seen:
                    raise ValueError("повтор даты и акции")
            except (ValueError, KeyError, ArithmeticError) as error:
                raise ValueError(f"CSV, строка {records.line_num}: {error}") from error
            seen.add(key)
            rows.append((price_set_id, day, instrument, close))
        if not rows:
            raise ValueError("CSV не содержит котировок")
        with conn.cursor() as cursor:
            cursor.executemany(
                "INSERT INTO risk.price (price_set_id, trade_date, instrument_id, close) "
                "VALUES (%s, %s, %s, %s)", rows,
            )
        conn.execute("UPDATE risk.price_set SET sealed = true WHERE price_set_id = %s", (price_set_id,))
        return price_set_id


def load_inputs(conn: Connection, snapshot_id: int, price_set_id: int, lookback: int):
    if not 1 <= lookback <= 5000:
        raise ValueError("Допустимое окно — от 1 до 5000 сценариев")
    snapshot = conn.execute(
        "SELECT portfolio_id, as_of FROM risk.portfolio_snapshot WHERE snapshot_id = %s AND published",
        (snapshot_id,),
    ).fetchone()
    if not snapshot:
        raise ValueError("Требуется опубликованный снимок")
    if not conn.execute(
        "SELECT 1 FROM risk.price_set WHERE price_set_id = %s AND sealed", (price_set_id,)
    ).fetchone():
        raise ValueError("Требуется запечатанный набор цен")

    portfolio_id, as_of = snapshot
    quantities = dict(conn.execute(
        "SELECT instrument_id, quantity FROM risk.position WHERE snapshot_id = %s",
        (snapshot_id,),
    ).fetchall())
    dates = [row[0] for row in conn.execute(
        """SELECT DISTINCT trade_date FROM risk.price
           WHERE price_set_id = %s AND trade_date <= %s
           ORDER BY trade_date DESC LIMIT %s""",
        (price_set_id, as_of, lookback + 1),
    )]
    if len(dates) != lookback + 1 or dates[0] != as_of:
        raise ValueError("Нужны котировки на дату оценки и ещё на указанное число торговых дат")
    dates.reverse()
    rows = conn.execute(
        """SELECT trade_date, instrument_id, close FROM risk.price
           WHERE price_set_id = %s AND trade_date BETWEEN %s AND %s
           AND instrument_id = ANY(%s)""",
        (price_set_id, dates[0], dates[-1], list(quantities)),
    )
    closes = {(day, instrument): close for day, instrument, close in rows}
    return portfolio_id, quantities, dates, closes


def save_run(
    conn: Connection, snapshot_id: int, price_set_id: int, limit_id: int | None,
    lookback: int, result: Result,
) -> int:
    """Caller owns the transaction covering header, scenarios and completion."""
    row = conn.execute(
        """INSERT INTO risk.risk_run (snapshot_id, price_set_id, limit_id, lookback, portfolio_value)
           VALUES (%s, %s, %s, %s, %s) RETURNING run_id""",
        (snapshot_id, price_set_id, limit_id, lookback, result.value),
    ).fetchone()
    run_id = row[0]
    with conn.cursor() as cursor:
        cursor.executemany(
            """INSERT INTO risk.scenario_result (run_id, trade_date, previous_date, pnl)
               VALUES (%s, %s, %s, %s)""",
            [(run_id, item.date, item.previous_date, item.pnl) for item in result.scenarios],
        )
    conn.execute(
        "UPDATE risk.risk_run SET var_amount = %s, completed_at = clock_timestamp() WHERE run_id = %s",
        (result.var, run_id),
    )
    return run_id


def run_risk(conn: Connection, snapshot_id: int, price_set_id: int, lookback: int) -> int:
    with conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        portfolio_id, quantities, dates, closes = load_inputs(conn, snapshot_id, price_set_id, lookback)
        limit = conn.execute(
            """SELECT limit_id FROM risk.risk_limit
               WHERE portfolio_id = %s AND daterange(valid_from, valid_to, '[)') @> %s::date""",
            (portfolio_id, dates[-1]),
        ).fetchone()
        result = calculate(quantities, dates, closes)
        return save_run(conn, snapshot_id, price_set_id, limit[0] if limit else None, lookback, result)


def reproduce(conn: Connection, run_id: int) -> Result:
    run = conn.execute(
        """SELECT snapshot_id, price_set_id, lookback, portfolio_value, var_amount
           FROM risk.risk_run WHERE run_id = %s AND completed_at IS NOT NULL""",
        (run_id,),
    ).fetchone()
    if run is None:
        raise ValueError("Завершённый расчёт не найден")
    snapshot_id, price_set_id, lookback, value, var = run
    _, quantities, dates, closes = load_inputs(conn, snapshot_id, price_set_id, lookback)
    result = calculate(quantities, dates, closes)
    saved = conn.execute(
        """SELECT trade_date, previous_date, pnl FROM risk.scenario_result
           WHERE run_id = %s ORDER BY trade_date""", (run_id,),
    ).fetchall()
    expected = [(item.date, item.previous_date, item.pnl) for item in result.scenarios]
    if (result.value, result.var, expected) != (value, var, saved):
        raise ValueError("Воспроизведённые результаты отличаются от сохранённых")
    return result
