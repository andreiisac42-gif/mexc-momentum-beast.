"""Strategy-aware invalidation rules for bot-owned Bybit Demo positions.

A loss exit requires both a qualified opposite playbook and multi-timeframe
confirmation. A score is evidence ranking, not a win probability.
"""
from __future__ import annotations

from mexc_beast.bybit_strategy_engine import choose_strategy


def confirmed_strategy_reversal(row, direction: str) -> tuple[bool, str]:
    """Return a reason only when an opposite strategy and 3/4 TFs agree."""
    if row is None or direction not in {"LONG", "SHORT"}:
        return False, "INVALID_POSITION_DIRECTION"
    opposite = "SHORT" if direction == "LONG" else "LONG"
    signal = getattr(row, "signal", None)
    if signal is not None:
        choice = choose_strategy(row)
        if choice is None or choice.direction != opposite:
            return False, "NO_QUALIFIED_OPPOSITE_STRATEGY"
        strategy_reason = f"OPPOSITE_{choice.name}_SCORE_{choice.score}"
    else:
        # A scanner rejection can still carry explicit timeframe divergence
        # diagnostics. It is not treated as a fresh strategy entry.
        strategy_reason = "TIMEFRAME_DIVERGENCE_ONLY"

    directions: dict[str, str] = {}
    if signal is not None:
        for item in getattr(signal, "timeframe_returns", ()) or ():
            interval = str(getattr(item, "interval", ""))
            value = str(getattr(item, "direction", "")).upper()
            if interval:
                directions[interval] = value
    if not directions:
        for raw in getattr(row, "rejection", ()) or ():
            prefix = "TIMEFRAME_DIVERGENCE_DETAIL:"
            if not str(raw).startswith(prefix):
                continue
            for item in str(raw)[len(prefix):].split(";"):
                if "=" not in item:
                    continue
                interval, value = item.split("=", 1)
                directions[interval] = value.split(":", 1)[0].upper()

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
