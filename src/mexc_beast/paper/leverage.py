from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

ZERO = Decimal("0")
ONE = Decimal("1")
MAX_LEVERAGE = Decimal("500")


@dataclass(frozen=True, slots=True)
class LeverageDecision:
    leverage: Decimal
    reason: str
    volatility_cap: Decimal
    tier_cap: Decimal = Decimal("50")
    tier: str = "BASE"


def choose_auto_leverage(
    *,
    score: int,
    volume_ratio: Decimal,
    imbalance: Decimal,
    spread_bps: Decimal,
    timeframe_returns_pct: tuple[Decimal, ...],
    available_balance: Decimal,
    equity: Decimal,
    requested_cap: Decimal = MAX_LEVERAGE,
    contract_cap: Decimal = MAX_LEVERAGE,
    drawdown_pct: Decimal = ZERO,
    loss_streak: int = 0,
    timeframe_alignment: int = 0,
    chart_alignment: int = 0,
    flow_aligned: bool = False,
    microprice_edge_bps: Decimal = ZERO,
    atr_pct: Decimal = ZERO,
    minimum_leverage: Decimal = ONE,
) -> LeverageDecision:
    """Choose a tiered leverage for PAPER simulation from signal and market quality.

    100x/200x/500x are exceptional simulation tiers, never defaults. A tier is
    available only when closed-candle timeframe/chart confluence, directional
    order flow, spread and volatility all meet its thresholds. Volatility,
    contract, drawdown and loss-streak caps can only reduce the selected tier.
    This is not MEXC's maintenance-margin schedule or liquidation calculator.
    """
    values = (
        volume_ratio, imbalance, spread_bps, available_balance, equity,
        requested_cap, contract_cap, drawdown_pct, microprice_edge_bps, atr_pct, minimum_leverage,
        *timeframe_returns_pct,
    )
    if any(not value.is_finite() for value in values):
        raise ValueError("leverage inputs must be finite")
    if not 1 <= score <= 100 or volume_ratio <= ZERO or spread_bps < ZERO or atr_pct < ZERO:
        raise ValueError("invalid signal or market inputs")
    if available_balance <= ZERO or equity <= ZERO:
        raise ValueError("available balance and equity must be positive")
    if (requested_cap < ONE or contract_cap < ONE or drawdown_pct < ZERO or loss_streak < 0
            or minimum_leverage < ONE or minimum_leverage > MAX_LEVERAGE):
        raise ValueError("invalid leverage/risk limits")
    if not 0 <= timeframe_alignment <= 4 or not 0 <= chart_alignment <= 3:
        raise ValueError("invalid confluence counts")

    hard_cap = min(requested_cap, contract_cap, MAX_LEVERAGE)
    flow_strength = min(ONE, abs(imbalance)) if flow_aligned else ZERO
    signed_edge = abs(microprice_edge_bps) if flow_aligned else ZERO

    tier = "BASE"
    tier_cap = Decimal("50")
    if (
        score >= 95 and volume_ratio >= Decimal("3")
        and timeframe_alignment == 4 and chart_alignment == 3
        and flow_aligned and flow_strength >= Decimal("0.90")
        and signed_edge >= Decimal("4") and spread_bps <= Decimal("4")
        and atr_pct <= Decimal("0.06") and loss_streak == 0
        and drawdown_pct < Decimal("1")
    ):
        tier, tier_cap = "EXTREME_500", Decimal("500")
    elif (
        score >= 95 and volume_ratio >= Decimal("2.5")
        and timeframe_alignment == 4 and chart_alignment == 3
        and flow_aligned and flow_strength >= Decimal("0.65")
        and signed_edge >= Decimal("2") and spread_bps <= Decimal("8")
        and atr_pct <= Decimal("0.12") and loss_streak == 0
        and drawdown_pct < Decimal("1.5")
    ):
        tier, tier_cap = "HIGH_200", Decimal("200")
    elif (
        score >= 85 and volume_ratio >= Decimal("1.5")
        and timeframe_alignment >= 3 and chart_alignment >= 2
        and flow_aligned and flow_strength >= Decimal("0.25")
        and signed_edge >= Decimal("1") and spread_bps <= Decimal("15")
        and atr_pct <= Decimal("0.25") and loss_streak == 0
        and drawdown_pct < Decimal("1")
    ):
        tier, tier_cap = "ACTIVE_100", Decimal("100")

    # A losing streak never increases leverage. Recovery sizing is handled
    # separately with a small capped risk-budget multiplier.
    if loss_streak == 1:
        tier_cap = min(tier_cap, Decimal("50"))
    elif loss_streak == 2:
        tier_cap = min(tier_cap, Decimal("20"))
    elif loss_streak >= 3:
        tier_cap = min(tier_cap, Decimal("5"))
    if drawdown_pct >= Decimal("8"):
        tier_cap = min(tier_cap, Decimal("3"))
    elif drawdown_pct >= Decimal("5"):
        tier_cap = min(tier_cap, Decimal("10"))
    elif drawdown_pct >= Decimal("2"):
        tier_cap = min(tier_cap, Decimal("50"))

    quality = Decimal(score) / Decimal("100")
    volume_quality = min(ONE, volume_ratio / Decimal("3"))
    flow_quality = max(Decimal("0.20"), flow_strength)
    target = Decimal("3") + Decimal("497") * quality * volume_quality * flow_quality

    max_return = max((abs(item) for item in timeframe_returns_pct), default=ZERO)
    adverse_move = max(
        Decimal("0.0016"),
        max_return / Decimal("100") * Decimal("2"),
        spread_bps / Decimal("10000") * Decimal("4"),
        atr_pct / Decimal("100") * Decimal("1.5"),
    )
    volatility_cap = Decimal("0.80") / adverse_move
    effective_cap = min(hard_cap, tier_cap, volatility_cap)
    if effective_cap < minimum_leverage:
        leverage = effective_cap.quantize(Decimal("0.01"))
    else:
        leverage = max(minimum_leverage, min(effective_cap, target)).quantize(Decimal("0.01"))
    reason = (
        f"AUTO tier={tier} tier_cap={tier_cap}x score={score} "
        f"volume={volume_ratio} tf={timeframe_alignment}/4 chart={chart_alignment}/3 "
        f"flow_aligned={flow_aligned} imbalance={imbalance} "
        f"microprice_edge_bps={microprice_edge_bps} spread_bps={spread_bps} "
        f"atr_pct={atr_pct} volatility_cap={volatility_cap:.2f} "
        f"drawdown={drawdown_pct}% loss_streak={loss_streak} "
        f"contract_cap={hard_cap}x minimum_leverage={minimum_leverage}x"
    )
    return LeverageDecision(leverage, reason, volatility_cap, tier_cap, tier)
