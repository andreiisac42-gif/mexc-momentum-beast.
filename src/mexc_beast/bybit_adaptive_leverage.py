"""Context-aware leverage selector for Bybit Demo plans.

A zero leverage decision means NO TRADE. This module is deterministic and
has no exchange connectivity.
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
    max_leverage: int = 3,
) -> LeverageDecision:
    """Choose 0x (skip) or 1-3x from signal quality and market conditions."""
    values = (spread_bps, atr_pct, regime_confidence)
    if any(not value.is_finite() for value in values):
        return LeverageDecision(0, "NON_FINITE_MARKET_CONTEXT")
    if not 1 <= score <= 100 or not 1 <= max_leverage <= 3:
        return LeverageDecision(0, "INVALID_SCORE_OR_LEVERAGE_CAP")
    if spread_bps < 0 or atr_pct <= 0 or not 0 <= regime_confidence <= 1:
        return LeverageDecision(0, "INVALID_MARKET_CONTEXT")
    if not 0 <= chart_alignment <= 3:
        return LeverageDecision(0, "INVALID_CHART_ALIGNMENT")

    # Hard no-trade gates: poor liquidity, extreme volatility or no chart support.
    if spread_bps > Decimal("8"):
        return LeverageDecision(0, "SPREAD_TOO_WIDE")
    if atr_pct > Decimal("3.5"):
        return LeverageDecision(0, "VOLATILITY_TOO_HIGH")
    if chart_alignment < 1:
        return LeverageDecision(0, "CHART_CONTEXT_CONFLICT")
    if score < 75:
        return LeverageDecision(0, "SIGNAL_SCORE_TOO_LOW")

    # Uncertain regime caps exposure at 1x; it never boosts risk budget.
    if regime_confidence < Decimal("0.60"):
        return LeverageDecision(1, "LOW_REGIME_CONFIDENCE_CAPPED_1X")
    if (
        score >= 92
        and spread_bps <= Decimal("3")
        and atr_pct <= Decimal("1.5")
        and chart_alignment == 3
        and regime_confidence >= Decimal("0.80")
    ):
        return LeverageDecision(min(3, max_leverage), "ALL_CONTEXTS_STRONG")
    if (
        score >= 85
        and spread_bps <= Decimal("5")
        and atr_pct <= Decimal("2.5")
        and chart_alignment >= 2
    ):
        return LeverageDecision(min(2, max_leverage), "GOOD_CONTEXT")
    return LeverageDecision(1, "BASELINE_CONTEXT_1X")
