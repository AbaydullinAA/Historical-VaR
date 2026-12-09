"""Расчётное ядро, адаптированное из прототипа Айдара (коммит 6213a27)."""

from decimal import Decimal


def position_pnl(quantity, current_price, historical_start, historical_end):
    """Считает прибыль или убыток по одной позиции за один сценарий."""
    position_value = quantity * current_price
    change = historical_end - historical_start
    return position_value * change / historical_start


def scenario_pnls(
    quantities: dict[int, int],
    current_prices: dict[int, Decimal],
    historical_prices: dict[int, list[Decimal]],
) -> list[Decimal]:
    pnls = []
    number_of_prices = len(next(iter(historical_prices.values())))
    for i in range(1, number_of_prices):
        portfolio_pnl = Decimal(0)
        for instrument, quantity in quantities.items():
            prices = historical_prices[instrument]
            portfolio_pnl += position_pnl(
                quantity, current_prices[instrument], prices[i - 1], prices[i],
            )
        pnls.append(portfolio_pnl)
    return pnls


def loss_at_var_rank(pnls: list[Decimal]) -> Decimal:
    losses = sorted(pnl.copy_negate() for pnl in pnls)
    rank = (95 * len(losses) + 99) // 100
    return losses[rank - 1]
