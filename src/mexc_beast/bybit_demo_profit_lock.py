"""Persistent, fee-aware profit-lock state machine for Bybit Demo positions.

This module is deliberately pure: it never submits exchange orders. The runner
must verify the live position and protection before acting on an EXIT decision.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

D = Decimal
ZERO = D("0")
DEFAULT_ACTIVATION_USDT = D("0.02")
DEFAULT_MIN_GIVEBACK_USDT = D("0.01")
DEFAULT_GIVEBACK_FRACTION = D("0.15")
MIN_LOCKED_NET_USDT = ZERO


@dataclass(frozen=True, slots=True)
class ProfitLockDecision:
    action: str
    reason: str
    peak_net_profit: Decimal
    current_net_profit: Decimal
    exit_floor: Decimal
    armed: bool


def _decimal(value: Any, name: str) -> Decimal:
    try:
        result = D(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"Invalid {name}") from exc
    if not result.is_finite():
        raise ValueError(f"Invalid {name}")
    return result


def evaluate_profit_lock(
    record: dict[str, Any] | None,
    *,
    current_net_profit: Decimal,
    notional_usdt: Decimal,
    reversal_confirmed: bool = False,
    activation_usdt: Decimal = DEFAULT_ACTIVATION_USDT,
    minimum_giveback_usdt: Decimal = DEFAULT_MIN_GIVEBACK_USDT,
    giveback_fraction: Decimal = DEFAULT_GIVEBACK_FRACTION,
    minimum_locked_net_usdt: Decimal = MIN_LOCKED_NET_USDT,
) -> tuple[dict[str, str], ProfitLockDecision]:
    """Arm early and take a retracement exit at any still-positive estimated net PnL.

    The activation threshold is max(0.02 USDT, 1 bp of position notional).
    Once armed, a pullback of max(0.01 USDT, 15% of peak net profit) triggers
    an exit whenever estimated net PnL remains positive. There is deliberately
    no fixed minimum-profit floor: fees and conservative slippage are already
    deducted by the caller's fresh net-PnL estimate. A confirmed multi-timeframe
    reversal remains a risk exit even when net PnL is negative. If price gaps to
    zero or below, do not submit an ordinary profit-taking market close; wait
    for recovery or a confirmed reversal / exchange-side protective exit.
    """
    current = _decimal(current_net_profit, "current net profit")
    notional = _decimal(notional_usdt, "position notional")
    activation = _decimal(activation_usdt, "activation threshold")
    min_giveback = _decimal(minimum_giveback_usdt, "minimum giveback")
    fraction = _decimal(giveback_fraction, "giveback fraction")
    floor = _decimal(minimum_locked_net_usdt, "minimum locked profit")
    if (notional <= ZERO or activation <= ZERO or min_giveback <= ZERO
            or not ZERO < fraction < D("1") or floor < ZERO):
        raise ValueError("Invalid profit-lock configuration")

    previous_peak = ZERO
    armed = False
    if record is not None:
        if not isinstance(record, dict):
            raise ValueError("Malformed profit-lock record")
        previous_peak = _decimal(record.get("peak_net_profit", "0"), "saved peak")
        armed_value = record.get("armed", "false")
        if armed_value not in {"true", "false"}:
            raise ValueError("Malformed profit-lock armed flag")
        armed = armed_value == "true"
        if previous_peak < ZERO:
            raise ValueError("Saved peak cannot be negative")

    was_armed = armed
    peak = max(previous_peak, current)
    activation_level = max(activation, notional * D("0.0001"))
    if not armed and peak >= activation_level:
        armed = True
        reason = "PROFIT_LOCK_ARMED"
        action = "HOLD"
    else:
        reason = "PROFIT_LOCK_TRACKING" if not armed else "PEAK_UPDATED"
        action = "HOLD"

    giveback = max(min_giveback, peak * fraction)
    exit_floor = max(floor, peak - giveback) if armed else ZERO
    if reversal_confirmed:
        action, reason = "EXIT", "REVERSAL_EXIT"
    elif armed and current <= exit_floor and current > ZERO:
        action, reason = "EXIT", "PROFIT_RETRACEMENT"
    elif was_armed and current <= ZERO:
        # A fast move can gap through the positive-profit trigger between polls.
        # Do not turn an ordinary profit-taking exit into a zero/negative close.
        action, reason = "HOLD", "PROFIT_FLOOR_BREACHED_WAIT_FOR_RECOVERY"

    updated = {
        "peak_net_profit": str(peak),
        "armed": "true" if armed else "false",
    }
    decision = ProfitLockDecision(
        action=action, reason=reason, peak_net_profit=peak,
        current_net_profit=current, exit_floor=exit_floor, armed=armed,
    )
    return updated, decision
