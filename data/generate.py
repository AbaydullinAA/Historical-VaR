"""Rebuild the deterministic synthetic CSV shipped with the project."""

import csv
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path


def main():
    days = []
    day = date(2026, 6, 29)
    while len(days) < 121:
        if day.weekday() < 5:
            days.append(day)
        day -= timedelta(days=1)
    days.reverse()

    bases = {"ALFA": Decimal(100), "BETA": Decimal(200), "GAMMA": Decimal(50)}
    shocks = {32, 45, 59, 73, 89, 107}
    prices = {ticker: {days[-1]: base} for ticker, base in bases.items()}
    for i in range(len(days) - 1, 0, -1):
        for j, ticker in enumerate(bases):
            change = Decimal((i * (11 + 2 * j) + j * 7) % 23 - 10) / 1000
            if i in shocks and ticker != "GAMMA":
                change = Decimal("-0.04")
            prices[ticker][days[i - 1]] = prices[ticker][days[i]] / (1 + change)

    with Path(__file__).with_name("prices.csv").open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream, lineterminator="\n")
        writer.writerow(["trade_date", "ticker", "close"])
        for day in days:
            for ticker in bases:
                writer.writerow([day, ticker, f"{prices[ticker][day]:.8f}"])


if __name__ == "__main__":
    main()
