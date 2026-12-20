from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Mapping

from mexc_beast.market.candles import (
    Candle,
    INTERVAL_SECONDS,
    assess_candle_quality,
)


ZERO = Decimal("0")
ONE = Decimal("1")
REQUIRED_INTERVALS = ("Min1", "Min5", "Min15", "Min60")
RETURN_PERIODS = {"Min1": 3, "Min5": 3, "Min15": 3, "Min60": 2}
STRENGTH_THRESHOLDS = {
    "Min1": Decimal("0.08"),
    "Min5": Decimal("0.20"),
    "Min15": Decimal("0.35"),
    "Min60": Decimal("0.60"),
}
MAX_CANDLE_AGE = {
    interval: max(INTERVAL_SECONDS[interval] * 2, 180)
    for interval in REQUIRED_INTERVALS
}


@dataclass(frozen=True, slots=True)
class TimeframeMomentum:
    interval: str
    percent_return: Decimal
    direction: str
    strong: bool


@dataclass(frozen=True, slots=True)
class MomentumSignal:
    symbol: str
    direction: str
    score: int
    timeframe_returns: tuple[TimeframeMomentum, ...]
    volume_ratio: Decimal
    reasons: tuple[str, ...]
    chart_diagnostics: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class MomentumEvaluation:
    signal: MomentumSignal | None
    rejection_reasons: tuple[str, ...]


def _closed_candles(
    interval: str, rows: list[Candle], now_seconds: int
) -> tuple[list[Candle], str | None]:
    if not rows:
        return [], f"{interval}_NO_CANDLES"
    quality = assess_candle_quality(
        rows,
        now_seconds=now_seconds,
        max_age_seconds=MAX_CANDLE_AGE[interval],
        require_closed=False,
    )
    if not quality.valid:
        return [], f"{interval}_INVALID_DATA:{','.join(quality.issues)}"
    closed = [row for row in rows if row.close_timestamp <= now_seconds]
    if len(closed) <= RETURN_PERIODS[interval]:
        return [], f"{interval}_INSUFFICIENT_CLOSED_CANDLES"
    return closed, None


def _ema(values: list[Decimal], period: int) -> Decimal:
    alpha = Decimal("2") / Decimal(period + 1)
    result = values[0]
    for value in values[1:]:
        result = alpha * value + (Decimal("1") - alpha) * result
    return result


def _chart_context(rows: list[Candle], direction: str) -> tuple[tuple[str, ...], int]:
    """Compact Min1 chart read: EMA, RSI, MACD, ATR, VWAP and recent breakout."""
    closes = [row.close for row in rows]
    if len(closes) < 26:
        return ("CHART_DATA_INSUFFICIENT",), 0
    ema9 = _ema(closes, 9)
    ema21 = _ema(closes, 21)
    ema_bull = ema9 > ema21
    macd_line = _ema(closes, 12) - _ema(closes, 26)
    macd_values = []
    for end in range(26, len(closes) + 1):
        sample = closes[max(0, end - 60):end]
        macd_values.append(_ema(sample, 12) - _ema(sample, 26))
    macd_signal = _ema(macd_values[-9:], min(9, len(macd_values)))
    macd_bull = macd_line > macd_signal
    changes = [closes[i] - closes[i - 1] for i in range(len(closes) - 14, len(closes))]
    gains = sum((max(value, ZERO) for value in changes), ZERO) / Decimal(len(changes))
    losses = sum((max(-value, ZERO) for value in changes), ZERO) / Decimal(len(changes))
    rsi = Decimal("100") if losses == ZERO else Decimal("100") - Decimal("100") / (ONE + gains / losses)
    true_ranges = []
    for index in range(max(1, len(rows) - 14), len(rows)):
        row, previous = rows[index], rows[index - 1]
        true_ranges.append(max(row.high - row.low, abs(row.high - previous.close),
                               abs(row.low - previous.close)))
    atr = sum(true_ranges, ZERO) / Decimal(max(1, len(true_ranges)))
    recent = rows[-20:]
    volume_sum = sum((row.volume for row in recent), ZERO)
    vwap = (
        sum((((row.high + row.low + row.close) / Decimal("3")) * row.volume
              for row in recent), ZERO) / volume_sum
        if volume_sum > ZERO else closes[-1]
    )
    above_vwap = closes[-1] > vwap
    aligned = (
        int(ema_bull == (direction == "LONG"))
        + int(macd_bull == (direction == "LONG"))
        + int(above_vwap == (direction == "LONG"))
    )
    diagnostics = [
        "EMA9_ABOVE_EMA21" if ema_bull else "EMA9_BELOW_EMA21",
        "MACD_BULLISH" if macd_bull else "MACD_BEARISH",
        "PRICE_ABOVE_VWAP" if above_vwap else "PRICE_BELOW_VWAP",
        f"RSI14={rsi:.1f}",
        f"ATR14_PCT={(atr / closes[-1] * Decimal('100')):.3f}",
    ]
    prior = rows[-21:-1]
    if prior:
        if closes[-1] > max(row.high for row in prior):
            diagnostics.append("BREAKOUT_UP")
        elif closes[-1] < min(row.low for row in prior):
            diagnostics.append("BREAKOUT_DOWN")
    diagnostics.append(f"CHART_ALIGNMENT_{aligned}_OF_3")
    return tuple(diagnostics), aligned



def evaluate_chart_reversal(
    symbol: str, candles: list[Candle], *, now_seconds: int,
    position_direction: str,
) -> bool:
    """Return True only when fresh Min1 chart indicators strongly oppose a position."""
    if position_direction not in {"LONG", "SHORT"}:
        raise ValueError("position_direction must be LONG or SHORT")
    closed, error = _closed_candles("Min1", candles, now_seconds)
    if error or any(row.symbol != symbol or row.interval != "Min1" for row in closed):
        return False
    opposite = "SHORT" if position_direction == "LONG" else "LONG"
    _, aligned = _chart_context(closed, opposite)
    return aligned >= 3


def evaluate_momentum(
    symbol: str,
    candles_by_interval: Mapping[str, list[Candle]],
    *,
    now_seconds: int,
    minimum_score: int = 75,
    minimum_volume_ratio: Decimal = Decimal("1.5"),
    allow_three_timeframe_alignment: bool = False,
) -> MomentumEvaluation:
    """Score a closed-candle-only LONG/SHORT setup across four timeframes.

    By default all four intervals must agree. Aggressive paper mode may accept
    a 3-of-4 majority only when Min1 and Min5 agree and the dissenting interval
    is weak. Incomplete current candles are never used.
    This is a research signal, not an order instruction or profitability claim.
    """
    if not symbol or any(ch not in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_" for ch in symbol):
        raise ValueError("Invalid MEXC contract symbol")
    if not 1 <= minimum_score <= 100:
        raise ValueError("minimum_score must be between 1 and 100")
    if not minimum_volume_ratio.is_finite() or minimum_volume_ratio <= ZERO:
        raise ValueError("minimum_volume_ratio must be positive and finite")

    rejections: list[str] = []
    closed_by_interval: dict[str, list[Candle]] = {}
    for interval in REQUIRED_INTERVALS:
        rows = candles_by_interval.get(interval, [])
        closed, error = _closed_candles(interval, rows, now_seconds)
        if error:
            rejections.append(error)
        else:
            if any(row.symbol != symbol or row.interval != interval for row in closed):
                rejections.append(f"{interval}_SYMBOL_OR_INTERVAL_MISMATCH")
            else:
                closed_by_interval[interval] = closed

    if rejections:
        return MomentumEvaluation(None, tuple(rejections))

    measurements: list[TimeframeMomentum] = []
    for interval in REQUIRED_INTERVALS:
        rows = closed_by_interval[interval]
        periods = RETURN_PERIODS[interval]
        start = rows[-periods - 1].close
        end = rows[-1].close
        if start <= ZERO or end <= ZERO:
            return MomentumEvaluation(None, (f"{interval}_INVALID_PRICE",))
        change = (end - start) / start * Decimal("100")
        if change == ZERO:
            return MomentumEvaluation(None, (f"{interval}_FLAT_MOMENTUM",))
        measurements.append(TimeframeMomentum(
            interval=interval,
            percent_return=change,
            direction="LONG" if change > ZERO else "SHORT",
            strong=abs(change) >= STRENGTH_THRESHOLDS[interval],
        ))

    directions = {item.direction for item in measurements}
    selected_direction = measurements[0].direction
    aligned_count = 4
    if len(directions) != 1:
        counts = {
            direction: sum(1 for item in measurements if item.direction == direction)
            for direction in directions
        }
        selected_direction = max(counts, key=counts.get)
        dissenting = [item for item in measurements if item.direction != selected_direction]
        short_term_aligned = (
            measurements[0].direction == selected_direction
            and measurements[1].direction == selected_direction
        )
        if not (
            allow_three_timeframe_alignment
            and counts[selected_direction] == 3
            and short_term_aligned
            and len(dissenting) == 1
            and not dissenting[0].strong
        ):
            return MomentumEvaluation(None, ("TIMEFRAME_DIVERGENCE",))
        aligned_count = 3

    minute_rows = closed_by_interval["Min1"]
    baseline_rows = minute_rows[-21:-1]
    baseline = sum((row.volume for row in baseline_rows), ZERO) / Decimal(len(baseline_rows))
    volume_ratio = (
        minute_rows[-1].volume / baseline if baseline > ZERO else ZERO
    )

    chart_diagnostics, chart_alignment = _chart_context(
        closed_by_interval["Min1"], selected_direction
    )
    if chart_alignment < 2:
        return MomentumEvaluation(None, ("CHART_CONTEXT_CONFLICT",))

    score = 60 if aligned_count == 4 else 55
    reasons = (["ALL_TIMEFRAMES_ALIGNED"] if aligned_count == 4
               else ["THREE_OF_FOUR_TIMEFRAMES_ALIGNED"])
    strong_count = sum(1 for item in measurements if item.strong)
    if strong_count >= 2:
        score += 20
        reasons.append("MULTI_TIMEFRAME_MOMENTUM_STRONG")
    if volume_ratio >= minimum_volume_ratio:
        score += 15
        reasons.append("VOLUME_EXPANSION")
    if score < minimum_score:
        return MomentumEvaluation(None, ("SCORE_BELOW_MINIMUM",))

    signal = MomentumSignal(
        symbol=symbol,
        direction=selected_direction,
        score=min(score, 100),
        timeframe_returns=tuple(measurements),
        volume_ratio=volume_ratio,
        reasons=tuple(reasons) + chart_diagnostics,
        chart_diagnostics=chart_diagnostics,
    )
    return MomentumEvaluation(signal, ())
