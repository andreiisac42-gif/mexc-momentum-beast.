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
DEFAULT_ACTIVATION_USDT = D("2.00")
DEFAULT_MIN_GIVEBACK_USDT = D("0.50")
DEFAULT_GIVEBACK_FRACTION = D("0.25")
MIN_LOCKED_NET_USDT = D("0.05")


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
    """Update one position's peak and decide whether a verified close is due.

    Activation scales with position notional (5 bps), with a 2 USDT floor.
    Once armed, the giveback allowance is max(0.50 USDT, 25% of peak).
    A confirmed multi-timeframe reversal exits regardless of current net PnL;
    reversal is a risk exit, not a profit-lock condition.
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

    peak = max(previous_peak, current)
    activation_level = max(activation, notional * D("0.0005"))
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
    elif armed and current <= exit_floor:
        action, reason = "EXIT", "PROFIT_RETRACEMENT"
    elif armed and current <= floor:
        action, reason = "EXIT", "PROFIT_FLOOR_EXIT"

    updated = {
        "peak_net_profit": str(peak),
        "armed": "true" if armed else "false",
    }
    decision = ProfitLockDecision(
        action=action, reason=reason, peak_net_profit=peak,
        current_net_profit=current, exit_floor=exit_floor, armed=armed,
    )
    return updated, decision
