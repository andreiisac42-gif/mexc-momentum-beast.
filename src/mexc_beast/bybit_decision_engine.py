"""Unified market-signal to Bybit Demo risk-plan pipeline.

This module creates proposals only. It never sends exchange orders.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal, ROUND_DOWN, ROUND_UP

from mexc_beast.bybit_demo_risk import DemoOrderPlan, DemoRiskConfig, build_demo_order_plan
from mexc_beast.bybit_scan import BybitSignalRow
from mexc_beast.exchange.bybit_public import BybitInstrument

ZERO = Decimal("0")
ONE = Decimal("1")
STOP_ATR_MULTIPLIER = Decimal("1.5")
TARGET_R_MULTIPLIER = Decimal("1.8")


@dataclass(frozen=True, slots=True)
class BybitDecision:
    symbol: str
    status: str
    reason: str
    plan: DemoOrderPlan | None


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

    entry = row.last_price
    atr_distance = entry * row.atr_pct / Decimal("100") * STOP_ATR_MULTIPLIER
    if entry <= ZERO or atr_distance <= ZERO:
        return BybitDecision(row.symbol, "NO_TRADE", "INVALID_ENTRY_OR_ATR", None)

    if signal.direction == "LONG":
        stop = _round_to_step(entry - atr_distance, instrument.tick_size, "down")
        target = _round_to_step(entry + atr_distance * TARGET_R_MULTIPLIER,
                                instrument.tick_size, "up")
    elif signal.direction == "SHORT":
        stop = _round_to_step(entry + atr_distance, instrument.tick_size, "up")
        target = _round_to_step(entry - atr_distance * TARGET_R_MULTIPLIER,
                                instrument.tick_size, "down")
    else:
        return BybitDecision(row.symbol, "NO_TRADE", "INVALID_SIGNAL_DIRECTION", None)

    # The selected leverage may never exceed the contract's live leverageFilter.
    contract_cap = max(1, min(100, int(instrument.max_leverage)))
    effective_config = replace(config, max_leverage=min(config.max_leverage, contract_cap))
    plan = build_demo_order_plan(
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
        config=effective_config,
    )
    return BybitDecision(
        row.symbol,
        "PLAN_READY" if plan.accepted else "NO_TRADE",
        plan.reason,
        plan,
    )
