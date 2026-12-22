from __future__ import annotations

from dataclasses import replace
from decimal import Decimal

ZERO = Decimal("0")


def equity_scaled_portfolio_config(
    config,
    equity: Decimal,
    *,
    max_position_equity_fraction: Decimal = Decimal("0.20"),
    max_gross_exposure_equity_multiple: Decimal = Decimal("2.0"),
):
    """Return portfolio limits scaled to current equity, not starting balance.

    This lets a growing paper account increase its nominal allocation gradually,
    while a drawdown automatically reduces the next allocation ceiling.
    """
    values = (equity, max_position_equity_fraction, max_gross_exposure_equity_multiple)
    if any(not value.is_finite() for value in values):
        raise ValueError("equity allocation inputs must be finite")
    if equity <= ZERO:
        raise ValueError("equity must be positive")
    if max_position_equity_fraction <= ZERO or max_position_equity_fraction > Decimal("1"):
        raise ValueError("max_position_equity_fraction must be in (0, 1]")
    if max_gross_exposure_equity_multiple < Decimal("1"):
        raise ValueError("max_gross_exposure_equity_multiple must be >= 1")
    return replace(
        config,
        max_position_notional=equity * max_position_equity_fraction,
        max_gross_exposure=equity * max_gross_exposure_equity_multiple,
    )
