"""Verify the demo and rollback guarantees against a disposable PostgreSQL database."""

import argparse
import os
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

import psycopg

from main_part import loss_at_var_rank, scenario_pnls
from repository import ROOT, import_prices, query, reproduce, save_run


class UncommittedRun(Exception):
    pass


def must_fail(conn, error_type, sql, parameters=()):
    try:
        with conn.transaction():
            conn.execute(sql, parameters)
    except error_type:
        return
    raise AssertionError(f"Expected {error_type.__name__}: {sql}")


def verify(dsn):
    with psycopg.connect(dsn, autocommit=True) as conn, psycopg.connect(dsn, autocommit=True) as observer:
        day = date(2026, 6, 29)
        amount = Decimal
        rows = query(conn, "breaches", as_of=day, lookback=100).fetchall()
        assert len(rows) == 1
        code, _, _, run_id, var, limit, excess = rows[0]
        assert (code, var, limit, excess) == ("CORE", amount("2000"), amount("1500"), amount("500"))
        row = conn.execute(
            """SELECT snapshot_id, price_set_id, limit_id, portfolio_value
               FROM risk.risk_run WHERE run_id = %s""", (run_id,),
        ).fetchone()
        snapshot, price_set, limit_id, value = row
        assert value == amount("50000")
        result = reproduce(conn, run_id)
        assert len(result.scenarios) == 100
        assert result.var == var
        assert import_prices(conn, ROOT / "data" / "prices.csv") == price_set
        assert len(query(conn, "worst", run_id=run_id).fetchall()) == 5
        assert len(query(conn, "trend", code="CORE", lookback=100).fetchall()) == 2
        statuses = dict(conn.execute(
            "SELECT code, status FROM risk.completed_risk WHERE as_of = %s", (day,),
        ).fetchall())
        assert statuses == {"CORE": "BREACH", "DEF": "OK", "NEW": "NO_LIMIT"}

        must_fail(conn, psycopg.errors.ExclusionViolation,
                  "INSERT INTO risk.risk_limit (portfolio_id, valid_from, valid_to, amount) "
                  "SELECT portfolio_id, '2026-06-28', '2026-07-02', 1 FROM risk.portfolio WHERE code = 'CORE'")
        must_fail(conn, psycopg.errors.RaiseException,
                  "UPDATE risk.position SET quantity = 999 WHERE snapshot_id = %s", (snapshot,))
        must_fail(conn, psycopg.errors.RaiseException,
                  "UPDATE risk.price SET close = 1 WHERE price_set_id = %s AND trade_date = %s",
                  (price_set, day))
        must_fail(conn, psycopg.errors.RaiseException,
                  "UPDATE risk.scenario_result SET pnl = 0 WHERE run_id = %s", (run_id,))

        try:
            with conn.transaction():
                new_run = save_run(conn, snapshot, price_set, limit_id, 100, result)
                assert observer.execute(
                    "SELECT 1 FROM risk.completed_risk WHERE run_id = %s", (new_run,),
                ).fetchone() is None
                raise UncommittedRun()
        except UncommittedRun:
            pass
        for table in ("risk.risk_run", "risk.scenario_result"):
            assert observer.execute(f"SELECT 1 FROM {table} WHERE run_id = %s", (new_run,)).fetchone() is None

        first = result.scenarios[0]
        invalid = replace(result, scenarios=[
            replace(first, previous_date=first.previous_date - timedelta(days=1)),
            *result.scenarios[1:],
        ])
        for bad, message in [(invalid, "consecutive dates"), (replace(result, var=var + 1), "historical VaR")]:
            before = conn.execute("SELECT count(*) FROM risk.risk_run").fetchone()
            try:
                with conn.transaction():
                    save_run(conn, snapshot, price_set, limit_id, 100, bad)
            except psycopg.errors.RaiseException as error:
                assert message in error.diag.message_primary
            else:
                raise AssertionError("Invalid run was accepted")
            assert conn.execute("SELECT count(*) FROM risk.risk_run").fetchone() == before

        with TemporaryDirectory() as folder:
            bad_csv = Path(folder) / "duplicate.csv"
            bad_csv.write_text(
                "trade_date,ticker,close\n2026-06-29,ALFA,100\n2026-06-29,ALFA,101\n",
                encoding="utf-8",
            )
            try:
                import_prices(conn, bad_csv)
            except ValueError as error:
                assert "повтор даты" in str(error)
            else:
                raise AssertionError("Duplicate CSV quote was accepted")
            assert conn.execute(
                "SELECT 1 FROM risk.price_set WHERE source_name = 'duplicate.csv'"
            ).fetchone() is None


def verify_aidar(dsn):
    amount = Decimal
    with psycopg.connect(dsn, autocommit=True) as conn:
        run_id, price_set, value, var, limit, excess = conn.execute(
            """SELECT run_id, price_set_id, portfolio_value, var_amount, limit_amount, excess
               FROM risk.completed_risk WHERE code = 'AIDAR' AND lookback = 3
               ORDER BY run_id DESC LIMIT 1"""
        ).fetchone()
        assert (value, var, limit, excess) == tuple(map(amount, ["34386.50", "734.78", "700", "34.78"]))
        assert import_prices(conn, ROOT / "data" / "aidar_prices.csv") == price_set
        result = reproduce(conn, run_id)
        assert [item.pnl for item in result.scenarios] == list(map(amount, ["-51.90", "197.88", "-734.78"]))

    original_pnls = scenario_pnls(
        {1: 100, 2: 50},
        {1: amount("200"), 2: amount("600")},
        {1: list(map(amount, ["100", "97", "98.94", "98.94"])),
         2: list(map(amount, ["500", "505", "505", "489.85"]))},
    )
    assert original_pnls == list(map(amount, ["-300", "400", "-900"]))
    assert loss_at_var_rank(original_pnls) == amount("900")
    print("OK: исходный VaR 900 ₽ и VaR 734,78 ₽ по ценам оценки из PostgreSQL.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--aidar", action="store_true", help="также проверить результат команды demo-aidar")
    args = parser.parse_args()
    dsn = os.environ["VAR_DATABASE_URL"]
    verify(dsn)
    print("OK: VaR, отчёты, 100 сценариев, воспроизводимость, ограничения и откат.")
    if args.aidar:
        verify_aidar(dsn)
