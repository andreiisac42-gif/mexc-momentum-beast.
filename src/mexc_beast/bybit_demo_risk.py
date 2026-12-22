"""Fail-closed risk planner for a future Bybit Demo execution adapter.

This module calculates an order proposal only. It has no network client and
cannot place, amend, or cancel exchange orders.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_DOWN
from typing import Optional

from mexc_beast.bybit_adaptive_leverage import select_adaptive_leverage

ZERO = Decimal("0")
ONE = Decimal("1")


@dataclass(frozen=True, slots=True)
class DemoRiskConfig:
    risk_per_trade: Decimal = Decimal("0.0025")
    max_leverage: int = 100
    max_notional_equity_fraction: Decimal = Decimal("0.50")
    max_margin_equity_fraction: Decimal = Decimal("0.20")
    minimum_reward_risk: Decimal = Decimal("1.5")
    minimum_score: int = 75
    max_open_positions: int = 10
    max_total_notional_equity_fraction: Decimal = Decimal("2.0")
    max_drawdown_pct: Decimal = Decimal("5")
    recovery_multiplier: Decimal = Decimal("1")
    # Conservative per-side taker fee fallback and exit slippage reserve.
    taker_fee_rate: Decimal = Decimal("0.0006")
    slippage_rate: Decimal = Decimal("0.0002")


@dataclass(frozen=True, slots=True)
class DemoOrderPlan:
    accepted: bool
    reason: str
    symbol: str
    direction: str
    order_side: str
    quantity: Optional[Decimal] = None
    entry_price: Optional[Decimal] = None
    stop_loss: Optional[Decimal] = None
    take_profit: Optional[Decimal] = None
    leverage: Optional[int] = None
    notional: Optional[Decimal] = None
    margin_required: Optional[Decimal] = None
    risk_usdt: Optional[Decimal] = None
    reward_risk: Optional[Decimal] = None
    price_risk_usdt: Optional[Decimal] = None
    cost_reserve_usdt: Optional[Decimal] = None
    gross_reward_per_unit: Optional[Decimal] = None
    net_reward_per_unit: Optional[Decimal] = None
    all_in_stop_risk_per_unit: Optional[Decimal] = None
    target_cost_per_unit: Optional[Decimal] = None
    minimum_reward_risk: Optional[Decimal] = None
    stop_fee_per_unit: Optional[Decimal] = None
    stop_slippage_per_unit: Optional[Decimal] = None
    target_fee_per_unit: Optional[Decimal] = None
    target_slippage_per_unit: Optional[Decimal] = None


def _rejected(symbol: str, direction: str, reason: str) -> DemoOrderPlan:
    return DemoOrderPlan(False, reason, symbol, direction, "Buy" if direction == "LONG" else "Sell")


def build_demo_order_plan(
    *,
    symbol: str,
    direction: str,
    score: int,
    entry_price: Decimal,
    stop_loss: Decimal,
    take_profit: Decimal,
    equity: Decimal,
    available_balance: Decimal,
    quantity_step: Decimal,
    minimum_quantity: Decimal,
    minimum_notional: Decimal,
    open_positions: int = 0,
    total_open_notional: Decimal = ZERO,
    daily_loss_pct: Decimal = ZERO,
    drawdown_pct: Decimal = ZERO,
    spread_bps: Decimal = ZERO,
    atr_pct: Decimal = Decimal("1"),
    regime_confidence: Decimal = ONE,
    chart_alignment: int = 3,
    max_notional_override: Optional[Decimal] = None,
    config: DemoRiskConfig = DemoRiskConfig(),
) -> DemoOrderPlan:
    """Build a bounded proposal; never sends an order to an exchange."""
    direction = direction.upper()
    if not symbol or direction not in {"LONG", "SHORT"}:
        return _rejected(symbol, direction, "INVALID_SYMBOL_OR_DIRECTION")

    values = (
        entry_price, stop_loss, take_profit, equity, available_balance,
        quantity_step, minimum_quantity, minimum_notional,
        config.risk_per_trade, config.recovery_multiplier,
        config.max_notional_equity_fraction,
        config.max_margin_equity_fraction, config.minimum_reward_risk,
        config.max_drawdown_pct,
        drawdown_pct, spread_bps, atr_pct, regime_confidence,
        total_open_notional, config.max_total_notional_equity_fraction,
        config.taker_fee_rate, config.slippage_rate,
    )
    if any(not value.is_finite() for value in values):
        return _rejected(symbol, direction, "NON_FINITE_INPUT")
    if any(value <= ZERO for value in (
        entry_price, equity, available_balance, quantity_step,
        minimum_quantity, minimum_notional, config.risk_per_trade,
        config.max_notional_equity_fraction, config.max_margin_equity_fraction,
        config.minimum_reward_risk,
    )):
        return _rejected(symbol, direction, "NON_POSITIVE_INPUT")
    if not 1 <= config.max_leverage <= 100:
        return _rejected(symbol, direction, "LEVERAGE_CAP_MUST_BE_1_TO_100")
    if (
        config.risk_per_trade > Decimal("0.0025")
        or config.recovery_multiplier < ONE
        or config.recovery_multiplier > Decimal("2")
        or config.max_notional_equity_fraction > Decimal("0.50")
        or config.max_margin_equity_fraction > Decimal("0.20")
        or config.minimum_reward_risk < Decimal("1.5")
        or config.max_total_notional_equity_fraction > Decimal("2.0")
        or config.max_drawdown_pct > Decimal("5")
        or config.max_open_positions > 10
        or config.taker_fee_rate < ZERO
        or config.taker_fee_rate > Decimal("0.01")
        or config.slippage_rate < ZERO
        or config.slippage_rate > Decimal("0.01")
    ):
        return _rejected(symbol, direction, "CONFIG_EXCEEDS_HARD_RISK_LIMITS")
    if not 1 <= config.minimum_score <= 100 or not 1 <= score <= 100:
        return _rejected(symbol, direction, "INVALID_SIGNAL_SCORE")
    if score < config.minimum_score:
        return _rejected(symbol, direction, "SIGNAL_SCORE_TOO_LOW")
    if (open_positions < 0 or config.max_open_positions < 1
            or total_open_notional < ZERO):
        return _rejected(symbol, direction, "INVALID_POSITION_COUNT")
    if open_positions >= config.max_open_positions:
        return _rejected(symbol, direction, "MAX_OPEN_POSITIONS_REACHED")
    if drawdown_pct < ZERO:
        return _rejected(symbol, direction, "INVALID_DRAWDOWN_METRIC")
    if drawdown_pct >= config.max_drawdown_pct:
        return _rejected(symbol, direction, "DRAWDOWN_LIMIT_REACHED")

    if direction == "LONG":
        if not stop_loss < entry_price < take_profit:
            return _rejected(symbol, direction, "INVALID_LONG_STOP_OR_TARGET")
    else:
        if not take_profit < entry_price < stop_loss:
            return _rejected(symbol, direction, "INVALID_SHORT_STOP_OR_TARGET")

    stop_distance = abs(entry_price - stop_loss)
    reward_distance = abs(take_profit - entry_price)
    # Size against the full estimated loss at the stop: price movement,
    # taker fee on entry and stop exit, plus conservative exit slippage.
    stop_fee_per_unit = (entry_price + stop_loss) * config.taker_fee_rate
    stop_slippage_per_unit = (entry_price + stop_loss) * config.slippage_rate
    stop_cost_per_unit = stop_fee_per_unit + stop_slippage_per_unit
    all_in_stop_risk_per_unit = stop_distance + stop_cost_per_unit
    target_fee_per_unit = (entry_price + take_profit) * config.taker_fee_rate
    target_slippage_per_unit = (entry_price + take_profit) * config.slippage_rate
    target_cost_per_unit = target_fee_per_unit + target_slippage_per_unit
    net_reward_per_unit = reward_distance - target_cost_per_unit
    if all_in_stop_risk_per_unit <= ZERO or net_reward_per_unit <= ZERO:
        return _rejected(symbol, direction, "FEES_AND_SLIPPAGE_ERASE_EXPECTED_REWARD")
    reward_risk = net_reward_per_unit / all_in_stop_risk_per_unit
    if reward_risk < config.minimum_reward_risk:
        return DemoOrderPlan(
            False, "REWARD_RISK_BELOW_MINIMUM_AFTER_COSTS", symbol, direction,
            "Buy" if direction == "LONG" else "Sell",
            entry_price=entry_price, stop_loss=stop_loss, take_profit=take_profit,
            reward_risk=reward_risk,
            gross_reward_per_unit=reward_distance,
            net_reward_per_unit=net_reward_per_unit,
            all_in_stop_risk_per_unit=all_in_stop_risk_per_unit,
            target_cost_per_unit=target_cost_per_unit,
            minimum_reward_risk=config.minimum_reward_risk,
            stop_fee_per_unit=stop_fee_per_unit,
            stop_slippage_per_unit=stop_slippage_per_unit,
            target_fee_per_unit=target_fee_per_unit,
            target_slippage_per_unit=target_slippage_per_unit,
        )

    leverage_decision = select_adaptive_leverage(
        score=score, spread_bps=spread_bps, atr_pct=atr_pct,
        regime_confidence=regime_confidence, chart_alignment=chart_alignment,
        max_leverage=config.max_leverage,
    )
    leverage = leverage_decision.leverage
    if leverage == 0:
        return _rejected(symbol, direction, "NO_TRADE:" + leverage_decision.reason)

    # Recovery mode scales base risk up to 2x; hard cap remains 0.50% equity.
    risk_budget = equity * config.risk_per_trade * config.recovery_multiplier
    raw_quantity = risk_budget / all_in_stop_risk_per_unit
    portfolio_notional_remaining = max(
        ZERO, equity * config.max_total_notional_equity_fraction - total_open_notional
    )
    max_notional = min(
        equity * config.max_notional_equity_fraction,
        portfolio_notional_remaining,
    )
    if max_notional_override is not None:
        if (not max_notional_override.is_finite()
                or max_notional_override <= ZERO):
            return _rejected(symbol, direction, "INVALID_CONTRACT_NOTIONAL_CAP")
        max_notional = min(max_notional, max_notional_override)
    if max_notional <= ZERO:
        return _rejected(symbol, direction, "PORTFOLIO_NOTIONAL_LIMIT_REACHED")
    margin_budget = min(
        available_balance,
        equity * config.max_margin_equity_fraction,
    )
    margin_limited_notional = margin_budget * Decimal(leverage)
    notional_cap = min(max_notional, margin_limited_notional)
    raw_quantity = min(raw_quantity, notional_cap / entry_price)
    quantity = (raw_quantity / quantity_step).to_integral_value(rounding=ROUND_DOWN) * quantity_step

    if quantity < minimum_quantity:
        return _rejected(symbol, direction, "QUANTITY_BELOW_EXCHANGE_MINIMUM")
    notional = quantity * entry_price
    if notional < minimum_notional:
        return _rejected(symbol, direction, "NOTIONAL_BELOW_EXCHANGE_MINIMUM")

    price_risk = quantity * stop_distance
    cost_reserve = quantity * stop_cost_per_unit
    actual_risk = price_risk + cost_reserve
    if actual_risk > risk_budget:
        return _rejected(symbol, direction, "ALL_IN_RISK_BUDGET_EXCEEDED")
    margin_required = notional / Decimal(leverage)
    if margin_required > margin_budget:
        return _rejected(symbol, direction, "MARGIN_BUDGET_EXCEEDED")

    return DemoOrderPlan(
        True, "PLAN_ONLY_NOT_SUBMITTED", symbol, direction,
        "Buy" if direction == "LONG" else "Sell",
        quantity, entry_price, stop_loss, take_profit, leverage,
        notional, margin_required, actual_risk, reward_risk,
        price_risk, cost_reserve,
        reward_distance, net_reward_per_unit, all_in_stop_risk_per_unit,
        target_cost_per_unit, config.minimum_reward_risk,
        stop_fee_per_unit, stop_slippage_per_unit,
        target_fee_per_unit, target_slippage_per_unit,
    )
