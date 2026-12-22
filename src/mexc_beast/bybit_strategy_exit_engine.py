"""Strategy-aware invalidation rules for bot-owned Bybit Demo positions.

A loss exit requires a qualified opposite playbook and multi-timeframe
confirmation. Scanner rejection text alone is never sufficient evidence.
"""
from __future__ import annotations

from mexc_beast.bybit_strategy_engine import choose_strategy


def confirmed_strategy_reversal(row, direction: str) -> tuple[bool, str]:
    """Return a reason only when an opposite strategy and 3/4 TFs agree."""
    if row is None or direction not in {"LONG", "SHORT"}:
        return False, "INVALID_POSITION_DIRECTION"
    opposite = "SHORT" if direction == "LONG" else "LONG"
    signal = getattr(row, "signal", None)
    if signal is None:
        return False, "NO_QUALIFIED_OPPOSITE_STRATEGY"

    choice = choose_strategy(row)
    if choice is None or choice.direction != opposite:
        return False, "NO_QUALIFIED_OPPOSITE_STRATEGY"
    strategy_reason = f"OPPOSITE_{choice.name}_SCORE_{choice.score}"

    directions: dict[str, str] = {}
    for item in getattr(signal, "timeframe_returns", ()) or ():
        interval = str(getattr(item, "interval", ""))
        value = str(getattr(item, "direction", "")).upper()
        if interval:
            directions[interval] = value

    required = {"Min1", "Min5", "Min15", "Min60"}
    confirmed = (
        required.issubset(directions)
        and directions["Min1"] == opposite
        and directions["Min5"] == opposite
        and sum(directions[item] == opposite for item in required) >= 3
    )
    return (True, f"CONFIRMED_STRATEGY_REVERSAL:{strategy_reason}") if confirmed else (
        False, "MULTI_TIMEFRAME_REVERSAL_NOT_CONFIRMED"
    )
