"""Console entry point. Set VAR_DATABASE_URL before running commands."""

import argparse
import os
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import NamedTuple

import psycopg

from repository import ROOT, SQL_DIR, import_prices, query, reproduce, run_risk


class Command(NamedTuple):
    help: str
    arguments: tuple[tuple[str, type], ...]


QUERIES = {
    "create-portfolio": Command("создать портфель", (("code", str), ("name", str))),
    "create-draft": Command("создать черновик", (("code", str), ("as_of", date), ("revision", int))),
    "positions": Command("показать состав", (("snapshot_id", int),)),
    "set-position": Command("добавить или изменить позицию", (
        ("snapshot_id", int), ("ticker", str), ("quantity", int),
    )),
    "delete-position": Command("удалить ошибочную позицию", (("snapshot_id", int), ("ticker", str))),
    "publish": Command("опубликовать снимок", (("snapshot_id", int),)),
    "set-limit": Command("задать лимит на период [начало, конец)", (
        ("code", str), ("valid_from", date), ("valid_to", date), ("amount", Decimal),
    )),
    "breaches": Command("показать превышения на дату", (("as_of", date),)),
    "worst": Command("показать пять худших сценариев", (("run_id", int),)),
    "trend": Command("показать динамику VaR", (("code", str),)),
}


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="command", required=True)
    for name, spec in QUERIES.items():
        sub = subs.add_parser(name, help=spec.help)
        for field, converter in spec.arguments:
            sub.add_argument(field, type=date.fromisoformat if converter is date else converter)
        if name in {"breaches", "trend"}:
            sub.add_argument("--lookback", type=int, default=100)
    subs.add_parser("init", help="применить DDL в базе без схемы risk")
    subs.add_parser("demo", help="выполнить демонстрацию в новой схеме risk")
    subs.add_parser("demo-aidar", help="запустить расчёт по исходному CSV Айдара")
    upload = subs.add_parser("import-prices", help="импортировать CSV")
    upload.add_argument("file", type=Path)
    run = subs.add_parser("run", help="рассчитать и сохранить VaR")
    run.add_argument("snapshot_id", type=int)
    run.add_argument("price_set_id", type=int)
    run.add_argument("--lookback", type=int, default=100)
    replay = subs.add_parser("reproduce", help="воспроизвести сохранённый расчёт")
    replay.add_argument("run_id", type=int)
    return parser, vars(parser.parse_args())


def show(cursor):
    print(" | ".join(column.name for column in cursor.description))
    rows = cursor.fetchall()
    if not rows:
        print("(нет строк)")
    for row in rows:
        print(" | ".join("—" if field is None else str(field) for field in row))


def require_row(cursor, message: str):
    row = cursor.fetchone()
    if row is None:
        raise ValueError(message)
    return row


def show_run(conn, run_id):
    show(conn.execute(
        """SELECT run_id, code, as_of, revision, lookback, portfolio_value, var_amount,
                  limit_amount, excess, status
           FROM risk.completed_risk WHERE run_id = %s""", (run_id,),
    ))


def demo(conn):
    day1, day2 = date(2026, 6, 26), date(2026, 6, 29)
    conn.execute((SQL_DIR / "03_demo.sql").read_text(encoding="utf-8"))
    price_set_id = import_prices(conn, ROOT / "data" / "prices.csv")
    with conn.transaction():
        for code, name, limits in [
            ("CORE", "Основной портфель", (1700, 1500)),
            ("DEF", "Защитный портфель", (800, 900)),
            ("NEW", "Новый портфель", None),
        ]:
            query(conn, "create_portfolio", code=code, name=name)
            if limits:
                for start, end, amount in [
                    (date(2026, 1, 1), day2, limits[0]), (day2, date(2027, 1, 1), limits[1]),
                ]:
                    query(conn, "set_limit", code=code, valid_from=start, valid_to=end, amount=amount)

        snapshots = []
        for code, day, positions in [
            ("CORE", day1, {"ALFA": 250, "BETA": 100}),
            ("CORE", day2, {"ALFA": 300, "BETA": 100}),
            ("DEF", day2, {"GAMMA": 80}),
            ("NEW", day2, {"BETA": 20, "GAMMA": 25}),
        ]:
            snapshot_id = query(conn, "create_draft", code=code, as_of=day, revision=1).fetchone()[0]
            if code == "CORE" and day == day2:
                print("Черновик CORE до исправлений")
                query(conn, "set_position", snapshot_id=snapshot_id, ticker="ALFA", quantity=280)
                query(conn, "set_position", snapshot_id=snapshot_id, ticker="GAMMA", quantity=5)
                show(query(conn, "positions", snapshot_id=snapshot_id))
                query(conn, "delete_position", snapshot_id=snapshot_id, ticker="GAMMA")
            for ticker, quantity in positions.items():
                query(conn, "set_position", snapshot_id=snapshot_id, ticker=ticker, quantity=quantity)
            query(conn, "publish", snapshot_id=snapshot_id)
            snapshots.append(snapshot_id)
            if code == "CORE" and day == day2:
                print("\nОпубликованный состав CORE")
                show(query(conn, "positions", snapshot_id=snapshot_id))

    print(f"\nВерсия цен: {price_set_id}")
    runs = []
    for snapshot_id in snapshots:
        run_id = run_risk(conn, snapshot_id, price_set_id, 100)
        runs.append(run_id)
    print("\nСохранённые расчёты (₽)")
    show(conn.execute("SELECT run_id, code, as_of, portfolio_value, var_amount, limit_amount, excess, status "
                      "FROM risk.completed_risk WHERE run_id = ANY(%s) ORDER BY run_id", (runs,)))
    print("\nПревышения на дату оценки")
    show(query(conn, "breaches", as_of=day2, lookback=100))
    print("\nПять худших сценариев CORE")
    show(query(conn, "worst", run_id=runs[1]))
    print("\nДинамика CORE")
    show(query(conn, "trend", code="CORE", lookback=100))
    result = reproduce(conn, runs[1])
    print(f"\nВоспроизведение #{runs[1]}: VaR {result.var} ₽, совпали все {len(result.scenarios)} сценариев.")


def demo_aidar(conn):
    conn.execute(
        """INSERT INTO risk.instrument (ticker, name) VALUES ('A', 'Акция A'), ('B', 'Акция B')
           ON CONFLICT (ticker) DO NOTHING"""
    )
    price_set_id = import_prices(conn, ROOT / "data" / "aidar_prices.csv")
    as_of = date(2026, 11, 19)
    with conn.transaction():
        query(conn, "create_portfolio", code="AIDAR", name="Портфель из прототипа")
        snapshot_id = query(conn, "create_draft", code="AIDAR", as_of=as_of, revision=1).fetchone()[0]
        for ticker, quantity in [("A", 100), ("B", 50)]:
            query(conn, "set_position", snapshot_id=snapshot_id, ticker=ticker, quantity=quantity)
        query(conn, "publish", snapshot_id=snapshot_id)
        query(conn, "set_limit", code="AIDAR", valid_from=as_of, valid_to=date(2027, 1, 1), amount=700)

    run_id = run_risk(conn, snapshot_id, price_set_id, 3)
    print(f"CSV Айдара: версия цен {price_set_id}, снимок {snapshot_id}")
    show_run(conn, run_id)
    print("\nСценарии в порядке дат")
    show(conn.execute(
        """SELECT previous_date, trade_date, pnl FROM risk.scenario_result
           WHERE run_id = %s ORDER BY trade_date""", (run_id,),
    ))
    result = reproduce(conn, run_id)
    print(f"\nВоспроизведение #{run_id}: VaR {result.var} ₽, совпали все {len(result.scenarios)} сценария.")


def main():
    parser, parameters = parse_args()
    command = parameters.pop("command")
    dsn = os.environ.get("VAR_DATABASE_URL")
    if not dsn:
        parser.exit(2, "Задайте VAR_DATABASE_URL. Пример подключения приведён в README.md.\n")
    try:
        with psycopg.connect(dsn, autocommit=True, connect_timeout=5) as conn:
            if command == "init":
                with conn.transaction():
                    conn.execute((SQL_DIR / "01_schema.sql").read_text(encoding="utf-8"))
                print("Схема risk создана.")
            elif command == "demo":
                demo(conn)
            elif command == "demo-aidar":
                demo_aidar(conn)
            elif command == "import-prices":
                print(f"price_set_id = {import_prices(conn, parameters['file'])}")
            elif command == "run":
                show_run(conn, run_risk(conn, **parameters))
            elif command == "reproduce":
                result = reproduce(conn, **parameters)
                print(f"VaR {result.var} ₽, совпали все {len(result.scenarios)} сценариев.")
            elif command in {"positions", "worst", "breaches", "trend"}:
                show(query(conn, command, **parameters))
            else:
                cursor = query(conn, command.replace("-", "_"), **parameters)
                tuple_row = require_row(cursor, "Объект не найден или уже опубликован")
                print(dict(zip([column.name for column in cursor.description], tuple_row)))
    except psycopg.Error as error:
        parser.exit(1, f"PostgreSQL: {error.diag.message_primary or type(error).__name__}\n")
    except (ValueError, OSError, ArithmeticError) as error:
        parser.exit(1, f"Ошибка: {error}\n")


if __name__ == "__main__":
    main()
