"""Fee-aware early profit exit calculations for Bybit Demo positions."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

D = Decimal
ZERO = D("0")
# Conservative fallback for accounts where the exchange fee endpoint is unavailable.
FALLBACK_TAKER_FEE_RATE = D("0.0006")
DEFAULT_SLIPPAGE_RATE = D("0.0002")
DEFAULT_MIN_NET_PROFIT_USDT = D("0.05")


@dataclass(frozen=True, slots=True)
class NetProfitEstimate:
    gross_unrealised_pnl: Decimal
    estimated_entry_fee: Decimal
    estimated_exit_fee: Decimal
    slippage_reserve: Decimal
    estimated_net_pnl: Decimal
    close_threshold: Decimal


def estimate_net_profit(
    position: dict[str, Any],
    *,
    taker_fee_rate: Decimal,
    slippage_rate: Decimal = DEFAULT_SLIPPAGE_RATE,
    min_net_profit_usdt: Decimal = DEFAULT_MIN_NET_PROFIT_USDT,
) -> NetProfitEstimate | None:
    """Estimate conservative net PnL; return None when position data is incomplete."""
    try:
        size = D(str(position["size"]))
        entry = D(str(position.get("avgPrice") or position["entryPrice"]))
        mark = D(str(position.get("markPrice") or position["markPrice"]))
        gross = D(str(position["unrealisedPnl"]))
    except (KeyError, ValueError, TypeError, InvalidOperation):
        return None
    values = (size, entry, mark, gross, taker_fee_rate, slippage_rate, min_net_profit_usdt)
    if any(not value.is_finite() for value in values):
        return None
    if (size <= ZERO or entry <= ZERO or mark <= ZERO or gross < ZERO
            or taker_fee_rate < ZERO or taker_fee_rate > D("0.01")
            or slippage_rate < ZERO or slippage_rate > D("0.01")
            or min_net_profit_usdt < ZERO):
        return None

    entry_notional = size * entry
    exit_notional = size * mark
    # Prefer exchange-supplied openFee if present; otherwise reserve a taker fee.
    try:
        supplied_open_fee = position.get("openFee")
        entry_fee = D(str(supplied_open_fee)) if supplied_open_fee not in (None, "") else entry_notional * taker_fee_rate
    except (ValueError, TypeError, InvalidOperation):
        return None
    if not entry_fee.is_finite() or entry_fee < ZERO:
        return None
    exit_fee = exit_notional * taker_fee_rate
    slippage = exit_notional * slippage_rate
    threshold = min_net_profit_usdt
    net = gross - entry_fee - exit_fee - slippage
    return NetProfitEstimate(gross, entry_fee, exit_fee, slippage, net, threshold)


def should_take_profit(estimate: NetProfitEstimate | None) -> bool:
    """Only close when estimated PnL clears every fee and slippage reserve."""
    return estimate is not None and estimate.estimated_net_pnl >= estimate.close_threshold
