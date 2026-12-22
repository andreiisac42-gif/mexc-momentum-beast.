"""Context-aware leverage selector for Bybit Demo plans.

A zero leverage decision means NO TRADE. Leverage is capped by the
instrument's published maximum and never changes the fixed loss budget.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True, slots=True)
class LeverageDecision:
    leverage: int
    reason: str


def select_adaptive_leverage(
    *,
    score: int,
    spread_bps: Decimal,
    atr_pct: Decimal,
    regime_confidence: Decimal,
    chart_alignment: int,
    max_leverage: int = 100,
) -> LeverageDecision:
    """Choose 0x or a 10/15/20/30/50/80/100x tier from measured market context."""
    values = (spread_bps, atr_pct, regime_confidence)
    if any(not value.is_finite() for value in values):
        return LeverageDecision(0, "NON_FINITE_MARKET_CONTEXT")
    if not 1 <= score <= 100 or not 1 <= max_leverage <= 100:
        return LeverageDecision(0, "INVALID_SCORE_OR_LEVERAGE_CAP")
    if spread_bps < 0 or atr_pct <= 0 or not 0 <= regime_confidence <= 1:
        return LeverageDecision(0, "INVALID_MARKET_CONTEXT")
    if not 0 <= chart_alignment <= 3:
        return LeverageDecision(0, "INVALID_CHART_ALIGNMENT")

    if spread_bps > Decimal("8"):
        return LeverageDecision(0, "SPREAD_TOO_WIDE")
    if atr_pct > Decimal("3.5"):
        return LeverageDecision(0, "VOLATILITY_TOO_HIGH")
    if chart_alignment < 1:
        return LeverageDecision(0, "CHART_CONTEXT_CONFLICT")
    if score < 75:
        return LeverageDecision(0, "SIGNAL_SCORE_TOO_LOW")

    tier = 10
    reason = "BASELINE_10X"
    if (
        score >= 98 and spread_bps <= Decimal("1")
        and atr_pct <= Decimal("0.8") and chart_alignment == 3
        and regime_confidence >= Decimal("0.95")
    ):
        tier, reason = 100, "EXCEPTIONAL_CONTEXT_100X"
    elif (
        score >= 97 and spread_bps <= Decimal("1.5")
        and atr_pct <= Decimal("1.0") and chart_alignment == 3
        and regime_confidence >= Decimal("0.93")
    ):
        tier, reason = 80, "ELITE_CONTEXT_80X"
    elif (
        score >= 95 and spread_bps <= Decimal("2")
        and atr_pct <= Decimal("1.2") and chart_alignment == 3
        and regime_confidence >= Decimal("0.90")
    ):
        tier, reason = 50, "VERY_STRONG_CONTEXT_50X"
    elif (
        score >= 93 and spread_bps <= Decimal("2.5")
        and atr_pct <= Decimal("1.5") and chart_alignment == 3
        and regime_confidence >= Decimal("0.85")
    ):
        tier, reason = 30, "HIGH_QUALITY_CONTEXT_30X"
    elif (
        score >= 90 and spread_bps <= Decimal("3")
        and atr_pct <= Decimal("1.8") and chart_alignment >= 2
        and regime_confidence >= Decimal("0.80")
    ):
        tier, reason = 20, "STRONG_CONTEXT_20X"
    elif (
        score >= 85 and spread_bps <= Decimal("4")
        and atr_pct <= Decimal("2.2") and chart_alignment >= 2
        and regime_confidence >= Decimal("0.70")
    ):
        tier, reason = 15, "GOOD_CONTEXT_15X"
    elif regime_confidence < Decimal("0.60"):
        tier, reason = 10, "UNCERTAIN_REGIME_BASELINE_10X"

    selected = min(tier, max_leverage)
    if selected < tier:
        reason += "_CAPPED_BY_INSTRUMENT"
    return LeverageDecision(selected, reason)
