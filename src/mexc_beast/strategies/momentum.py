from datetime import datetime, timezone
from decimal import Decimal

from mexc_beast.core.models import Candle, Direction


def momentum_signal(symbol: str, candles: list[Candle], threshold: int = 75) -> dict | None:
    if len(candles) < 30:
        return None
    from mexc_beast.intelligence.features import momentum_return, volume_ratio

    fast = momentum_return(candles, 3)
    slow = momentum_return(candles, 12)
    volume = volume_ratio(candles, 20)
    if fast == 0 or slow == 0 or (fast > 0) != (slow > 0):
        return None
    score, reasons = 40, ["multi_horizon_momentum_aligned"]
    if abs(fast) >= Decimal("0.25"):
        score += 15
        reasons.append("short_term_impulse")
    if abs(slow) >= Decimal("0.50"):
        score += 15
        reasons.append("medium_term_trend")
    if volume >= Decimal("1.5"):
        score += 20
        reasons.append("volume_expansion")
    if score < threshold:
        return None
    return {
        "symbol": symbol,
        "direction": Direction.LONG.value if fast > 0 else Direction.SHORT.value,
        "score": min(score, 100),
        "reasons": reasons,
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }
