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
    peak_gross_profit: Decimal
    current_net_profit: Decimal
    current_gross_profit: Decimal
    exit_floor: Decimal
    gross_exit_floor: Decimal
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
    current_gross_profit: Decimal | None = None,
    reversal_confirmed: bool = False,
    activation_usdt: Decimal = DEFAULT_ACTIVATION_USDT,
    minimum_giveback_usdt: Decimal = DEFAULT_MIN_GIVEBACK_USDT,
    giveback_fraction: Decimal = DEFAULT_GIVEBACK_FRACTION,
    minimum_locked_net_usdt: Decimal = MIN_LOCKED_NET_USDT,
) -> tuple[dict[str, str], ProfitLockDecision]:
    """Track gross and net peaks; exit a retracement only at positive net PnL.

    Arm when either gross or net profit reaches max(0.02 USDT, 1 bp of
    position notional). A retracement from either peak can trigger an exit,
    but only while fresh estimated net PnL remains positive. There is deliberately
    no fixed minimum-profit floor: fees and conservative slippage are already
    deducted by the caller's fresh net-PnL estimate. A confirmed multi-timeframe
    reversal remains a risk exit even when net PnL is negative. If price gaps to
    zero or below, do not submit an ordinary profit-taking market close; wait
    for recovery or a confirmed reversal / exchange-side protective exit.
    """
    current = _decimal(current_net_profit, "current net profit")
    gross = current if current_gross_profit is None else _decimal(current_gross_profit, "current gross profit")
    notional = _decimal(notional_usdt, "position notional")
    activation = _decimal(activation_usdt, "activation threshold")
    min_giveback = _decimal(minimum_giveback_usdt, "minimum giveback")
    fraction = _decimal(giveback_fraction, "giveback fraction")
    floor = _decimal(minimum_locked_net_usdt, "minimum locked profit")
    if (notional <= ZERO or activation <= ZERO or min_giveback <= ZERO
            or not ZERO < fraction < D("1") or floor < ZERO):
        raise ValueError("Invalid profit-lock configuration")

    previous_peak = ZERO
    previous_gross_peak = ZERO
    armed = False
    if record is not None:
        if not isinstance(record, dict):
            raise ValueError("Malformed profit-lock record")
        previous_peak = _decimal(record.get("peak_net_profit", "0"), "saved peak")
        previous_gross_peak = _decimal(record.get("peak_gross_profit", "0"), "saved gross peak")
        armed_value = record.get("armed", "false")
        if armed_value not in {"true", "false"}:
            raise ValueError("Malformed profit-lock armed flag")
        armed = armed_value == "true"
        if previous_peak < ZERO or previous_gross_peak < ZERO:
            raise ValueError("Saved profit peaks cannot be negative")

    was_armed = armed
    peak = max(previous_peak, current)
    gross_peak = max(previous_gross_peak, gross)
    activation_level = max(activation, notional * D("0.0001"))
    # Arm from the first meaningful favourable price move, even while fees
    # still leave estimated net PnL below zero.
    if not armed and max(peak, gross_peak) >= activation_level:
        armed = True
        reason = "PROFIT_LOCK_ARMED"
        action = "HOLD"
    else:
        reason = "PROFIT_LOCK_TRACKING" if not armed else "PEAK_UPDATED"
        action = "HOLD"

    giveback = max(min_giveback, peak * fraction)
    exit_floor = max(floor, peak - giveback) if armed else ZERO
    gross_giveback = max(min_giveback, gross_peak * fraction)
    gross_exit_floor = max(ZERO, gross_peak - gross_giveback) if armed else ZERO
    if reversal_confirmed:
        action, reason = "EXIT", "REVERSAL_EXIT"
    elif armed and current > ZERO and (
        current <= exit_floor or (gross_peak >= activation_level and gross <= gross_exit_floor)
    ):
        action, reason = "EXIT", "PROFIT_RETRACEMENT"
    elif was_armed and current <= ZERO:
        # A fast move can gap through the positive-profit trigger between polls.
        # Do not turn an ordinary profit-taking exit into a zero/negative close.
        action, reason = "HOLD", "PROFIT_FLOOR_BREACHED_WAIT_FOR_RECOVERY"

    updated = {
        "peak_net_profit": str(peak),
        "peak_gross_profit": str(gross_peak),
        "armed": "true" if armed else "false",
    }
    decision = ProfitLockDecision(
        action=action, reason=reason, peak_net_profit=peak,
        peak_gross_profit=gross_peak, current_net_profit=current,
        current_gross_profit=gross, exit_floor=exit_floor,
        gross_exit_floor=gross_exit_floor, armed=armed,
    )
    return updated, decision
