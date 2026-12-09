"""Historical one-day VaR with a fixed, versioned quantile convention."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal, ROUND_HALF_UP, localcontext

from main_part import loss_at_var_rank, scenario_pnls

CENT = Decimal("0.01")


@dataclass(frozen=True)
class Scenario:
    date: date
    previous_date: date
    pnl: Decimal


@dataclass(frozen=True)
class Result:
    value: Decimal
    var: Decimal
    scenarios: list[Scenario]


def calculate(
    quantities: dict[int, int],
    dates: list[date],
    closes: dict[tuple[date, int], Decimal],
) -> Result:
    """Dates are ascending, last date is the valuation date; closes form a full grid."""
    if not quantities or len(dates) < 2 or dates != sorted(set(dates)):
        raise ValueError("Нужны позиции и не менее двух упорядоченных дат без повторов")
    if any(quantity <= 0 for quantity in quantities.values()):
        raise ValueError("Количество акций должно быть положительным")
    for day in dates:
        for instrument in quantities:
            price = closes.get((day, instrument))
            if price is None or not price.is_finite() or price <= 0:
                raise ValueError(f"Нет корректной цены для акции {instrument} на {day}")

    with localcontext() as context:
        context.prec = 44
        current_prices = {instrument: closes[dates[-1], instrument] for instrument in quantities}
        historical_prices = {
            instrument: [closes[day, instrument] for day in dates]
            for instrument in quantities
        }
        pnls = scenario_pnls(quantities, current_prices, historical_prices)
        scenarios = [
            Scenario(day, previous_day, pnl.quantize(CENT, ROUND_HALF_UP))
            for previous_day, day, pnl in zip(dates[:-1], dates[1:], pnls, strict=True)
        ]
        value = sum(quantity * current_prices[i] for i, quantity in quantities.items())
        return Result(
            value.quantize(CENT, ROUND_HALF_UP),
            max(Decimal("0.00"), loss_at_var_rank([item.pnl for item in scenarios])),
            scenarios,
        )
