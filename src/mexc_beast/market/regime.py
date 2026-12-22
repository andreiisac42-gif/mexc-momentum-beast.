from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from mexc_beast.market.candles import Candle

ZERO = Decimal("0")
ONE = Decimal("1")


@dataclass(frozen=True, slots=True)
class MarketRegime:
    name: str
    directional_bias: str
    confidence: int
    atr_pct: Decimal
    efficiency_ratio: Decimal
    ema_spread_pct: Decimal
    reason: str


def _ema(values: list[Decimal], period: int) -> Decimal:
    alpha = Decimal("2") / Decimal(period + 1)
    result = values[0]
    for value in values[1:]:
        result = alpha * value + (ONE - alpha) * result
    return result


def assess_market_regime(candles: list[Candle], *, now_seconds: int) -> MarketRegime:
    """Classify a closed-candle market regime using trend, path efficiency and ATR.

    Requires at least 50 valid, chronologically ordered closed candles. It does
    not predict price; it supplies a conservative context/risk ceiling.
    """
    if now_seconds <= 0:
        raise ValueError("now_seconds must be positive")
    if len(candles) < 50:
        raise ValueError("at least 50 candles are required")
    interval = candles[-1].interval
    symbol = candles[-1].symbol
    previous_ts = 0
    for candle in candles:
        if candle.symbol != symbol or candle.interval != interval:
            raise ValueError("mixed symbol or interval")
        if candle.timestamp <= previous_ts or candle.close_timestamp > now_seconds:
            raise ValueError("candles must be ordered and fully closed")
        if min(candle.open, candle.high, candle.low, candle.close) <= ZERO:
            raise ValueError("candle prices must be positive")
        if candle.high < max(candle.open, candle.close, candle.low):
            raise ValueError("invalid candle high")
        if candle.low > min(candle.open, candle.close, candle.high):
            raise ValueError("invalid candle low")
        previous_ts = candle.timestamp

    closes = [c.close for c in candles]
    last = closes[-1]
    if last <= ZERO:
        raise ValueError("last close must be positive")
    ema20, ema50 = _ema(closes[-50:], 20), _ema(closes[-50:], 50)
    spread_pct = (ema20 - ema50) / last * Decimal("100")
    net_move = abs(closes[-1] - closes[-21])
    path = sum((abs(closes[i] - closes[i - 1]) for i in range(len(closes) - 20, len(closes))), ZERO)
    efficiency = net_move / path if path > ZERO else ZERO

    ranges = []
    for i in range(len(candles) - 14, len(candles)):
        current, previous = candles[i], candles[i - 1]
        ranges.append(max(
            current.high - current.low,
            abs(current.high - previous.close),
            abs(current.low - previous.close),
        ))
    atr_pct = sum(ranges, ZERO) / Decimal(len(ranges)) / last * Decimal("100")

    direction = "LONG" if spread_pct > ZERO else "SHORT" if spread_pct < ZERO else "NEUTRAL"
    trend_strength = abs(spread_pct)
    if atr_pct >= Decimal("2.5"):
        name, reason = "HIGH_VOLATILITY", "ATR_ABOVE_2.5_PERCENT"
    elif trend_strength >= Decimal("0.12") and efficiency >= Decimal("0.25"):
        name, reason = ("TREND_UP" if direction == "LONG" else "TREND_DOWN"), "EMA_TREND_AND_PATH_EFFICIENCY"
    elif efficiency <= Decimal("0.18") and trend_strength < Decimal("0.15"):
        name, reason = "RANGE", "LOW_PATH_EFFICIENCY_AND_FLAT_EMA"
    else:
        name, reason = "TRANSITION", "MIXED_TREND_AND_VOLATILITY"

    confidence = min(100, max(0, int(
        min(Decimal("1"), trend_strength / Decimal("0.5")) * Decimal("50")
        + min(ONE, efficiency) * Decimal("50")
    )))
    return MarketRegime(name, direction, confidence, atr_pct, efficiency, spread_pct, reason)


def leverage_cap_for_regime(regime_name: str, signal_direction: str,
                            directional_bias: str, confidence: int = 100) -> Decimal:
    """Hard paper leverage ceiling from regime/confidence; never raises risk."""
    if not 0 <= confidence <= 100:
        raise ValueError("confidence must be between 0 and 100")
    if confidence < 35:
        return Decimal("3")
    if confidence < 55:
        return Decimal("5")
    if confidence < 70:
        return Decimal("10")
    if regime_name == "HIGH_VOLATILITY":
        return Decimal("5")
    if regime_name == "RANGE":
        return Decimal("3")
    if regime_name == "TRANSITION":
        return Decimal("10")
    if directional_bias not in {"LONG", "SHORT"}:
        return Decimal("5")
    if signal_direction != directional_bias:
        return Decimal("5")
    return Decimal("500")
