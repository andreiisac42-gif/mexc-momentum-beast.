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
) -> LeverageDecision:
    """Choose a dynamic paper leverage from signal strength and observed risk.

    500x is a simulation ceiling only; this is not MEXC's maintenance-margin
    schedule or a claim that every contract supports that leverage.
    """
    values = (volume_ratio, imbalance, spread_bps, available_balance, equity,
              requested_cap, contract_cap, drawdown_pct, *timeframe_returns_pct)
    if any(not value.is_finite() for value in values):
        raise ValueError("leverage inputs must be finite")
    if not 1 <= score <= 100 or volume_ratio <= ZERO or spread_bps < ZERO:
        raise ValueError("invalid signal or market inputs")
    if available_balance <= ZERO or equity <= ZERO:
        raise ValueError("available balance and equity must be positive")
    if requested_cap < ONE or contract_cap < ONE or drawdown_pct < ZERO or loss_streak < 0:
        raise ValueError("invalid leverage/risk limits")

    hard_cap = min(requested_cap, contract_cap, MAX_LEVERAGE)
    quality = Decimal(score) / Decimal("100")
    volume_quality = min(ONE, volume_ratio / Decimal("3"))
    flow_quality = min(ONE, abs(imbalance))
    # Neutral order flow is not treated as a zero-quality signal in aggressive mode.
    flow_quality = max(Decimal("0.35"), flow_quality)
    target = Decimal("3") + Decimal("497") * quality * volume_quality * flow_quality

    max_return = max((abs(item) for item in timeframe_returns_pct), default=Decimal("0"))
    adverse_move = max(
        Decimal("0.0016"),
        max_return / Decimal("100") * Decimal("2"),
        spread_bps / Decimal("10000") * Decimal("4"),
    )
    volatility_cap = Decimal("0.80") / adverse_move
    target = min(target, volatility_cap, hard_cap)

    if drawdown_pct >= Decimal("5"):
        target *= Decimal("0.50")
    elif drawdown_pct >= Decimal("2"):
        target *= Decimal("0.75")
    if loss_streak >= 3:
        target *= Decimal("0.25")
    elif loss_streak == 2:
        target *= Decimal("0.50")
    elif loss_streak == 1:
        target *= Decimal("0.75")

    leverage = max(ONE, min(hard_cap, target)).quantize(Decimal("0.01"))
    reason = (
        f"AUTO score={score} volume={volume_ratio} flow={imbalance} "
        f"spread_bps={spread_bps} volatility_cap={volatility_cap:.2f} "
        f"drawdown={drawdown_pct}% loss_streak={loss_streak} hard_cap={hard_cap}x"
    )
    return LeverageDecision(leverage, reason, volatility_cap)
