from math import ceil
import csv
from pathlib import Path


def position_pnl(quantity, current_price, historical_start, historical_end):
    """Считает прибыль или убыток по одной позиции за один сценарий."""
    position_value = quantity * current_price
    historical_return = (historical_end - historical_start) / historical_start
    return position_value * historical_return


positions = [
    {"ticker": "A", "quantity": 100, "current_price": 200},
    {"ticker": "B", "quantity": 50, "current_price": 600},
]

csv_path = Path(__file__).with_name("prices.csv")
prices_by_date = {}

with csv_path.open(encoding="utf-8", newline="") as file:
    for row in csv.DictReader(file):
        date = row["date"]
        ticker = row["ticker"]
        price = float(row["close_price"])

        daily_prices = prices_by_date.setdefault(date, {})
        daily_prices[ticker] = price

dates = sorted(prices_by_date)
historical_prices = {}

for position in positions:
    ticker = position["ticker"]
    historical_prices[ticker] = []

    for date in dates:
        if ticker not in prices_by_date[date]:
            raise ValueError(f"Нет цены для акции {ticker} за {date}")

        historical_prices[ticker].append(prices_by_date[date][ticker])

scenario_pnls = []
number_of_prices = len(historical_prices[positions[0]["ticker"]])

for i in range(1, number_of_prices):
    portfolio_pnl = 0

    for position in positions:
        prices = historical_prices[position["ticker"]]
        portfolio_pnl += position_pnl(
            position["quantity"],
            position["current_price"],
            prices[i - 1],
            prices[i],
        )

    scenario_pnls.append(portfolio_pnl)
    print(f"День {i} → день {i + 1}: {portfolio_pnl:.2f} ₽")

losses = sorted(-pnl for pnl in scenario_pnls)
var_rank = ceil(0.95 * len(losses))
var_95 = losses[var_rank - 1]

print(f"Однодневный VaR 95%: {var_95:.2f} ₽")