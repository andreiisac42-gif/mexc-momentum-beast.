"""Unified market-signal to Bybit Demo risk-plan pipeline.

This module creates proposals only. It never sends exchange orders.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal, ROUND_DOWN, ROUND_UP

from mexc_beast.bybit_demo_risk import DemoOrderPlan, DemoRiskConfig, build_demo_order_plan
from mexc_beast.bybit_scan import BybitSignalRow
from mexc_beast.bybit_strategy_engine import StrategyChoice, choose_strategy
from mexc_beast.exchange.bybit_public import BybitInstrument

ZERO = Decimal("0")
ONE = Decimal("1")
MAX_TARGET_R_MULTIPLIER = Decimal("4.0")


@dataclass(frozen=True, slots=True)
class BybitDecision:
    symbol: str
    status: str
    reason: str
    plan: DemoOrderPlan | None
    strategy_name: str | None = None
    strategy_score: int = 0


def _round_to_step(value: Decimal, step: Decimal, rounding: str) -> Decimal:
    units = (value / step).to_integral_value(
        rounding=ROUND_DOWN if rounding == "down" else ROUND_UP
    )
    return units * step


def build_bybit_decision(
    row: BybitSignalRow,
    instrument: BybitInstrument,
    *,
    equity: Decimal,
    available_balance: Decimal,
    open_positions: int,
    total_open_notional: Decimal = ZERO,
    daily_loss_pct: Decimal = ZERO,
    drawdown_pct: Decimal = ZERO,
    risk_limit_tiers: list[dict] | None = None,
    existing_symbol_notional: Decimal = ZERO,
    max_notional_override: Decimal | None = None,
    config: DemoRiskConfig = DemoRiskConfig(),
) -> BybitDecision:
    """Turn a qualified scanner row into a fully bounded plan-only decision."""
    signal = row.signal
    if signal is None:
        return BybitDecision(row.symbol, "NO_TRADE", ",".join(row.rejection) or "NO_SIGNAL", None)
    if row.symbol != instrument.symbol or signal.symbol != instrument.symbol:
        return BybitDecision(row.symbol, "NO_TRADE", "INSTRUMENT_MISMATCH", None)
    if row.atr_pct is None or not row.atr_pct.is_finite() or row.atr_pct <= ZERO:
        return BybitDecision(row.symbol, "NO_TRADE", "ATR_CONTEXT_UNAVAILABLE", None)

    # The short-term ATR used for stop sizing is not a substitute for the
    # higher-timeframe regime ATR. Reject high-volatility regimes independently.
    diagnostics = tuple(
        str(item) for item in (getattr(signal, "chart_diagnostics", ()) or ())
    )
    diagnostic_values = {
        item.split("=", 1)[0]: item.split("=", 1)[1]
        for item in diagnostics if "=" in item
    }
    regime_name = diagnostic_values.get("REGIME_NAME", "UNKNOWN").upper()
    regime_atr_raw = diagnostic_values.get("REGIME_ATR_PCT")
    if regime_atr_raw is not None:
        try:
            regime_atr_pct = Decimal(regime_atr_raw)
        except Exception:
            return BybitDecision(row.symbol, "NO_TRADE", "REGIME_CONTEXT_INVALID", None)
        if not regime_atr_pct.is_finite() or regime_atr_pct < ZERO:
            return BybitDecision(row.symbol, "NO_TRADE", "REGIME_CONTEXT_INVALID", None)
        if regime_atr_pct >= Decimal("2.5"):
            return BybitDecision(row.symbol, "NO_TRADE", "HIGHER_TIMEFRAME_VOLATILITY_TOO_HIGH", None)
    if regime_name == "HIGH_VOLATILITY":
        return BybitDecision(row.symbol, "NO_TRADE", "HIGHER_TIMEFRAME_VOLATILITY_TOO_HIGH", None)

    regime_bias = diagnostic_values.get("REGIME_BIAS", "NEUTRAL").upper()
    if regime_bias not in {"LONG", "SHORT", "NEUTRAL"}:
        return BybitDecision(row.symbol, "NO_TRADE", "REGIME_CONTEXT_INVALID", None)
    breakout_in_direction = (
        "BREAKOUT_UP" in diagnostics if signal.direction == "LONG"
        else "BREAKOUT_DOWN" in diagnostics
    )
    if (regime_bias in {"LONG", "SHORT"}
            and regime_bias != signal.direction
            and row.regime_confidence >= Decimal("0.60")
            and not breakout_in_direction):
        return BybitDecision(
            row.symbol, "NO_TRADE", "HIGHER_TIMEFRAME_REGIME_OPPOSES_SIGNAL", None
        )

    # Do not chase a move that is already statistically stretched. The
    # scanner's score can remain high during late momentum bursts; require both
    # RSI and Stochastic to confirm exhaustion before rejecting the direction.
    indicator_values = {}
    for item in diagnostics:
        if "=" not in item:
            continue
        name, raw = item.split("=", 1)
        if name in {"RSI14", "STOCH14"}:
            try:
                value = Decimal(raw)
            except Exception:
                return BybitDecision(row.symbol, "NO_TRADE", "INDICATOR_CONTEXT_INVALID", None)
            if not value.is_finite() or not ZERO <= value <= Decimal("100"):
                return BybitDecision(row.symbol, "NO_TRADE", "INDICATOR_CONTEXT_INVALID", None)
            indicator_values[name] = value
    rsi = indicator_values.get("RSI14")
    stochastic = indicator_values.get("STOCH14")
    if rsi is not None and stochastic is not None:
        if signal.direction == "LONG" and rsi >= Decimal("80") and stochastic >= Decimal("85"):
            return BybitDecision(row.symbol, "NO_TRADE", "LONG_OVERBOUGHT_EXTENSION", None)
        if signal.direction == "SHORT" and rsi <= Decimal("30") and stochastic <= Decimal("25"):
            return BybitDecision(row.symbol, "NO_TRADE", "SHORT_OVERSOLD_EXTENSION", None)

    strategy = choose_strategy(row)
    if strategy is None:
        return BybitDecision(
            row.symbol, "NO_TRADE", "NO_STRATEGY_MATCHED_MARKET_REGIME", None
        )

    entry = row.last_price
    atr_distance = entry * row.atr_pct / Decimal("100") * strategy.stop_atr_multiplier
    if entry <= ZERO or atr_distance <= ZERO:
        return BybitDecision(row.symbol, "NO_TRADE", "INVALID_ENTRY_OR_ATR", None)

    if signal.direction == "LONG":
        stop = _round_to_step(entry - atr_distance, instrument.tick_size, "down")
    elif signal.direction == "SHORT":
        stop = _round_to_step(entry + atr_distance, instrument.tick_size, "up")
    else:
        return BybitDecision(row.symbol, "NO_TRADE", "INVALID_SIGNAL_DIRECTION", None)

    # Select a target that can clear the configured net reward/risk after
    # estimated round-trip fees and slippage. Never extend beyond 4R: if the
    # required target is farther away, the risk planner rejects the capped plan.
    cost_rate = config.taker_fee_rate + config.slippage_rate
    if (not cost_rate.is_finite() or cost_rate < ZERO or cost_rate >= ONE
            or not config.minimum_reward_risk.is_finite()
            or config.minimum_reward_risk <= ZERO):
        return BybitDecision(row.symbol, "NO_TRADE", "INVALID_COST_OR_REWARD_RISK_CONFIG", None)
    stop_distance = abs(entry - stop)
    stop_cost = (entry + stop) * cost_rate
    all_in_stop_risk = stop_distance + stop_cost
    required_reward_distance = (
        config.minimum_reward_risk * all_in_stop_risk
        + (Decimal("2") * entry * cost_rate)
    ) / (ONE - cost_rate)
    base_reward_distance = stop_distance * strategy.target_r_multiple
    maximum_reward_distance = stop_distance * max(MAX_TARGET_R_MULTIPLIER, strategy.target_r_multiple)
    target_distance = min(
        maximum_reward_distance,
        max(base_reward_distance, required_reward_distance),
    )
    if signal.direction == "LONG":
        target = _round_to_step(entry + target_distance, instrument.tick_size, "up")
    else:
        target = _round_to_step(entry - target_distance, instrument.tick_size, "down")

    # First build a candidate under the published instrument-level maximum.
    contract_cap = max(1, min(100, int(instrument.max_leverage)))
    effective_config = replace(config, max_leverage=min(config.max_leverage, contract_cap))
    planner_args = dict(
        symbol=instrument.symbol,
        direction=signal.direction,
        score=signal.score,
        entry_price=entry,
        stop_loss=stop,
        take_profit=target,
        equity=equity,
        available_balance=available_balance,
        quantity_step=instrument.qty_step,
        minimum_quantity=instrument.min_qty,
        minimum_notional=instrument.min_notional,
        open_positions=open_positions,
        total_open_notional=total_open_notional,
        daily_loss_pct=daily_loss_pct,
        drawdown_pct=drawdown_pct,
        spread_bps=row.spread_bps,
        atr_pct=row.atr_pct,
        regime_confidence=row.regime_confidence,
        chart_alignment=row.chart_alignment,
        max_notional_override=max_notional_override,
        config=effective_config,
    )
    plan = build_demo_order_plan(**planner_args)
    if not plan.accepted or risk_limit_tiers is None:
        return BybitDecision(
            row.symbol,
            "PLAN_READY" if plan.accepted else "NO_TRADE",
            plan.reason,
            plan,
            strategy.name,
            strategy.score,
        )

    if (not existing_symbol_notional.is_finite()
            or existing_symbol_notional < ZERO):
        return BybitDecision(row.symbol, "NO_TRADE", "INVALID_SYMBOL_EXPOSURE", None)
    valid_tiers = []
    try:
        for tier in risk_limit_tiers:
            if tier.get("symbol") != instrument.symbol:
                raise ValueError("risk tier symbol mismatch")
            limit = Decimal(str(tier["risk_limit_value"]))
            tier_leverage = Decimal(str(tier["max_leverage"]))
            if (not limit.is_finite() or limit <= ZERO
                    or not tier_leverage.is_finite()
                    or tier_leverage < Decimal("1")
                    or tier_leverage > Decimal("100")):
                raise ValueError("invalid risk tier values")
            valid_tiers.append((limit, tier_leverage))
    except (KeyError, TypeError, ValueError, ArithmeticError):
        return BybitDecision(row.symbol, "NO_TRADE", "RISK_TIER_DATA_INVALID", None)
    valid_tiers.sort(key=lambda item: item[0])
    if not valid_tiers:
        return BybitDecision(row.symbol, "NO_TRADE", "RISK_TIER_DATA_UNAVAILABLE", None)

    # Bybit risk limits include existing position value plus active entry-order
    # value. Pick the first tier that can contain both existing exposure and this
    # candidate; use its leverage ceiling, then rebuild quantity under that ceiling.
    combined_value = existing_symbol_notional + (plan.notional or ZERO)
    selected_tier = next(
        (tier for tier in valid_tiers if combined_value <= tier[0]), None
    )
    # If the unconstrained candidate exceeds the largest tier, try sizing it
    # down to the remaining capacity of that tier rather than submitting an
    # oversized order or rejecting a safely reducible candidate.
    if selected_tier is None:
        selected_tier = valid_tiers[-1]
    tier_limit, tier_max_leverage = selected_tier
    effective_max_leverage = min(
        effective_config.max_leverage, int(tier_max_leverage)
    )
    if effective_max_leverage < 1:
        return BybitDecision(row.symbol, "NO_TRADE", "RISK_TIER_LEVERAGE_INVALID", None)
    remaining_tier_notional = tier_limit - existing_symbol_notional
    if remaining_tier_notional <= ZERO:
        return BybitDecision(row.symbol, "NO_TRADE", "RISK_TIER_POSITION_VALUE_EXCEEDED", None)
    if plan.leverage > effective_max_leverage or (plan.notional or ZERO) > remaining_tier_notional:
        tier_config = replace(effective_config, max_leverage=effective_max_leverage)
        tier_args = dict(planner_args)
        tier_args["config"] = tier_config
        tier_args["max_notional_override"] = (
            min(remaining_tier_notional, max_notional_override)
            if max_notional_override is not None else remaining_tier_notional
        )
        plan = build_demo_order_plan(**tier_args)
    if not plan.accepted:
        return BybitDecision(row.symbol, "NO_TRADE", plan.reason, plan)
    if (plan.leverage > effective_max_leverage
            or existing_symbol_notional + (plan.notional or ZERO) > tier_limit):
        return BybitDecision(row.symbol, "NO_TRADE", "RISK_TIER_PREFLIGHT_FAILED", None)
    return BybitDecision(
        row.symbol, "PLAN_READY", plan.reason, plan,
        strategy.name, strategy.score,
    )
