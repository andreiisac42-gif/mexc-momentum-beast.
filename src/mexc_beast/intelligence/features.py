from decimal import Decimal

from mexc_beast.core.models import Candle


def percentage_change(start: Decimal, end: Decimal) -> Decimal:
    if start <= 0:
        raise ValueError("Start price must be positive")
    return (end - start) / start * Decimal("100")


def momentum_return(candles: list[Candle], periods: int) -> Decimal:
    if periods < 1 or len(candles) <= periods:
        raise ValueError("Not enough candles")
    return percentage_change(candles[-periods - 1].close, candles[-1].close)


def volume_ratio(candles: list[Candle], lookback: int = 20) -> Decimal:
    if lookback < 1 or len(candles) <= lookback:
        raise ValueError("Not enough candles")
    baseline = sum((c.volume for c in candles[-lookback - 1:-1]), Decimal("0")) / lookback
    return Decimal("0") if baseline <= 0 else candles[-1].volume / baseline
