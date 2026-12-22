from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Mapping

from mexc_beast.market.candles import (
    Candle,
    INTERVAL_SECONDS,
    assess_candle_quality,
)
from mexc_beast.market.regime import assess_market_regime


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

    # Additional, less-correlated chart reads. They supplement rather than
    # replace the four-timeframe trend and order-flow gates.
    extra_votes = []
    if len(closes) >= 50:
        ema20, ema50 = _ema(closes, 20), _ema(closes, 50)
        extra_votes.append(ema20 > ema50 if direction == "LONG" else ema20 < ema50)
        diagnostics.append("EMA20_ABOVE_EMA50" if ema20 > ema50 else "EMA20_BELOW_EMA50")
    if len(closes) >= 20:
        sample = closes[-20:]
        mean = sum(sample, ZERO) / Decimal(20)
        variance = sum(((value - mean) ** 2 for value in sample), ZERO) / Decimal(20)
        deviation = variance.sqrt()
        upper, lower = mean + Decimal("2") * deviation, mean - Decimal("2") * deviation
        bb_vote = closes[-1] >= mean if direction == "LONG" else closes[-1] <= mean
        extra_votes.append(bb_vote)
        diagnostics.append("BOLLINGER_ABOVE_MID" if closes[-1] >= mean else "BOLLINGER_BELOW_MID")
        typical = (rows[-1].high + rows[-1].low + rows[-1].close) / Decimal(3)
        diagnostics.append("BOLLINGER_UPPER_BREAK" if closes[-1] > upper else
                           "BOLLINGER_LOWER_BREAK" if closes[-1] < lower else "BOLLINGER_INSIDE_BANDS")
        del typical
        highs = [row.high for row in rows[-14:]]
        lows = [row.low for row in rows[-14:]]
        ranges = [max(rows[i].high - rows[i].low,
                      abs(rows[i].high - rows[i-1].close),
                      abs(rows[i].low - rows[i-1].close))
                  for i in range(len(rows)-13, len(rows))]
        up_moves = [max(ZERO, rows[i].high - rows[i-1].high)
                    if rows[i].high - rows[i-1].high > rows[i-1].low - rows[i].low else ZERO
                    for i in range(len(rows)-13, len(rows))]
        down_moves = [max(ZERO, rows[i-1].low - rows[i].low)
                      if rows[i-1].low - rows[i].low > rows[i].high - rows[i-1].high else ZERO
                      for i in range(len(rows)-13, len(rows))]
        tr_sum = sum(ranges, ZERO)
        plus_di = sum(up_moves, ZERO) / tr_sum if tr_sum > ZERO else ZERO
        minus_di = sum(down_moves, ZERO) / tr_sum if tr_sum > ZERO else ZERO
        dmi_vote = plus_di > minus_di if direction == "LONG" else minus_di > plus_di
        extra_votes.append(dmi_vote)
        diagnostics.append("DMI_BULLISH" if plus_di > minus_di else "DMI_BEARISH")
    if len(closes) >= 14:
        low14 = min(row.low for row in rows[-14:])
        high14 = max(row.high for row in rows[-14:])
        stochastic = ((closes[-1] - low14) / (high14 - low14) * Decimal(100)
                      if high14 > low14 else Decimal(50))
        stoch_vote = stochastic >= Decimal(50) if direction == "LONG" else stochastic <= Decimal(50)
        extra_votes.append(stoch_vote)
        diagnostics.append(f"STOCH14={stochastic:.1f}")
    if len(closes) >= 20:
        typical_prices = [(row.high + row.low + row.close) / Decimal(3) for row in rows[-20:]]
        typical_mean = sum(typical_prices, ZERO) / Decimal(20)
        mean_dev = sum((abs(value - typical_mean) for value in typical_prices), ZERO) / Decimal(20)
        cci = ((typical_prices[-1] - typical_mean) / (Decimal("0.015") * mean_dev)
               if mean_dev > ZERO else ZERO)
        cci_vote = cci >= ZERO if direction == "LONG" else cci <= ZERO
        extra_votes.append(cci_vote)
        diagnostics.append(f"CCI20={cci:.1f}")
    if len(rows) >= 11:
        obv = ZERO
        obv_values = []
        for index in range(len(rows)-10, len(rows)):
            if rows[index].close > rows[index-1].close:
                obv += rows[index].volume
            elif rows[index].close < rows[index-1].close:
                obv -= rows[index].volume
            obv_values.append(obv)
        obv_vote = obv_values[-1] > obv_values[0] if direction == "LONG" else obv_values[-1] < obv_values[0]
        extra_votes.append(obv_vote)
        diagnostics.append("OBV_RISING" if obv_values[-1] > obv_values[0] else "OBV_FALLING")
    extra_count = sum(1 for vote in extra_votes if vote)
    diagnostics.append(f"INDICATOR_ALIGNMENT_{extra_count}_OF_{len(extra_votes)}")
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
    allow_strong_min1_pullback: bool = False,
    allow_majority_countertrend: bool = False,
    allow_balanced_timeframe_exploration: bool = False,
) -> MomentumEvaluation:
    """Score a closed-candle-only LONG/SHORT setup across four timeframes.

    By default all four intervals must agree. The Bybit Demo entry profile may
    accept a weak Min1 pullback only when Min5, Min15 and Min60 all agree.
    The Bybit Demo exploration profile may also test a balanced 2:2 split,
    but only with full Min1 chart alignment, sufficient volume, and no strong
    opposing regime unless a directional breakout is present.
    Incomplete current candles are never used.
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
        if (allow_balanced_timeframe_exploration
                and counts.get("LONG", 0) == 2 and counts.get("SHORT", 0) == 2):
            # In the Demo exploration profile, use the fastest closed timeframe
            # as the provisional side for a 2:2 split; independent Min1 chart
            # alignment and relative volume must confirm it below.
            selected_direction = measurements[0].direction
        dissenting = [item for item in measurements if item.direction != selected_direction]
        # Standard profile accepts only the established Min1 pullback path.
        # The Bybit Demo profile may additionally test a dedicated countertrend
        # path when Min1/Min5/Min15 agree against Min60. This is NOT a blanket
        # removal of timeframe validation: it requires a later 3/3 chart,
        # elevated relative volume, and a structure break before qualification.
        min1_pullback = len(dissenting) == 1 and dissenting[0].interval == "Min1"
        acceptable_min1_pullback = (
            min1_pullback
            and (not dissenting[0].strong or allow_strong_min1_pullback)
        )
        lower_timeframe_majority = (
            allow_majority_countertrend
            and counts[selected_direction] == 3
            and len(dissenting) == 1
            and dissenting[0].interval == "Min60"
        )
        balanced_exploration = (
            allow_balanced_timeframe_exploration
            and counts.get("LONG", 0) == 2
            and counts.get("SHORT", 0) == 2
        )
        if not (
            (allow_three_timeframe_alignment
             and counts[selected_direction] == 3
             and len(dissenting) == 1
             and (acceptable_min1_pullback or lower_timeframe_majority))
            or balanced_exploration
        ):
            divergence_detail = ";".join(
                f"{item.interval}={item.direction}:{item.percent_return:+.4f}%"
                f"({'strong' if item.strong else 'weak'})"
                for item in measurements
            )
            return MomentumEvaluation(
                None,
                (
                    "TIMEFRAME_DIVERGENCE",
                    f"TIMEFRAME_DIVERGENCE_DETAIL:{divergence_detail}",
                ),
            )
        aligned_count = 3

    minute_rows = closed_by_interval["Min1"]
    baseline_rows = minute_rows[-21:-1]
    baseline = sum((row.volume for row in baseline_rows), ZERO) / Decimal(len(baseline_rows))
    volume_ratio = (
        minute_rows[-1].volume / baseline if baseline > ZERO else ZERO
    )
    if volume_ratio < minimum_volume_ratio:
        return MomentumEvaluation(None, ("VOLUME_RATIO_BELOW_MINIMUM",))

    chart_diagnostics, chart_alignment = _chart_context(
        closed_by_interval["Min1"], selected_direction
    )
    # Higher-timeframe regime is retained as context for adaptive risk sizing.
    regime_rows = (
        closed_by_interval["Min60"]
        if len(closed_by_interval["Min60"]) >= 50
        else closed_by_interval["Min15"]
    )
    if len(regime_rows) >= 50:
        regime = assess_market_regime(regime_rows, now_seconds=now_seconds)
        chart_diagnostics = chart_diagnostics + (
            f"REGIME_NAME={regime.name}",
            f"REGIME_BIAS={regime.directional_bias}",
            f"REGIME_CONFIDENCE={Decimal(regime.confidence) / Decimal('100')}",
            f"REGIME_ATR_PCT={regime.atr_pct:.3f}",
        )
    else:
        chart_diagnostics = chart_diagnostics + ("REGIME_NAME=UNKNOWN", "REGIME_BIAS=NEUTRAL")

    # Do not take a short-term signal straight into a strong, established
    # higher-timeframe trend unless price has actually broken structure in
    # the proposed direction. This is a direction filter, not a probability.
    regime_bias = next(
        (item.split("=", 1)[1] for item in chart_diagnostics
         if item.startswith("REGIME_BIAS=")),
        "NEUTRAL",
    )
    regime_confidence = next(
        (Decimal(item.split("=", 1)[1]) for item in chart_diagnostics
         if item.startswith("REGIME_CONFIDENCE=")),
        ZERO,
    )
    breakout_in_direction = (
        "BREAKOUT_UP" in chart_diagnostics if selected_direction == "LONG"
        else "BREAKOUT_DOWN" in chart_diagnostics
    )
    majority_countertrend = (
        len(directions) > 1
        and allow_majority_countertrend
        and measurements[0].direction == selected_direction
        and measurements[1].direction == selected_direction
        and measurements[2].direction == selected_direction
        and measurements[3].direction != selected_direction
    )
    balanced_timeframe_exploration = (
        allow_balanced_timeframe_exploration
        and len(directions) > 1
        and sum(1 for item in measurements if item.direction == "LONG") == 2
        and sum(1 for item in measurements if item.direction == "SHORT") == 2
    )
    balanced_exploration_confirmed = (
        balanced_timeframe_exploration
        and chart_alignment == 3
        and volume_ratio >= Decimal("1.0")
        and (regime_confidence < Decimal("0.70") or breakout_in_direction)
    )
    # Countertrend entries are a separate, deliberately narrow Demo playbook:
    # all three lower frames must agree, the Min1 chart must fully align,
    # volume must expand, and price must break local structure.
    countertrend_confirmed = (
        majority_countertrend
        and chart_alignment == 3
        and volume_ratio >= Decimal("1.20")
        and breakout_in_direction
    )
    if (
        regime_bias in {"LONG", "SHORT"}
        and regime_bias != selected_direction
        and regime_confidence >= Decimal("0.70")
        and not breakout_in_direction
        and not countertrend_confirmed
        and not balanced_exploration_confirmed
    ):
        return MomentumEvaluation(None, ("STRONG_HIGHER_TIMEFRAME_TREND_OPPOSES_SIGNAL",))

    # A strong one-minute counter-move is treated as a possible pullback only
    # when the three slower frames agree AND the independent chart vote confirms
    # the selected direction. It never overrides disagreement on Min5/15/60.
    strong_min1_pullback = (
        aligned_count == 3
        and measurements[0].interval == "Min1"
        and measurements[0].direction != selected_direction
        and measurements[0].strong
    )
    minimum_chart_alignment = (
        3 if (majority_countertrend or balanced_timeframe_exploration) else
        2 if strong_min1_pullback else
        1 if allow_three_timeframe_alignment else 2
    )
    if chart_alignment < minimum_chart_alignment:
        return MomentumEvaluation(None, ("CHART_CONTEXT_CONFLICT",))
    if majority_countertrend and not countertrend_confirmed:
        return MomentumEvaluation(None, ("COUNTERTREND_CONFIRMATION_REQUIRED",))
    if balanced_timeframe_exploration and not balanced_exploration_confirmed:
        return MomentumEvaluation(None, ("BALANCED_EXPLORATION_CONFIRMATION_REQUIRED",))

    # Quality points combine independent evidence. The old 60+20+15 formula
    # could award 95 while chart confirmation contributed nothing; that was
    # deterministic scoring, not a calibrated win probability.
    score = 50
    reasons = (["ALL_TIMEFRAMES_ALIGNED"] if aligned_count == 4
               else ["TWO_OF_FOUR_TIMEFRAMES_ALIGNED"] if balanced_timeframe_exploration
               else ["THREE_OF_FOUR_TIMEFRAMES_ALIGNED"])
    if majority_countertrend:
        reasons.append("THREE_LOWER_TIMEFRAMES_COUNTERTREND")
        reasons.append("MIN60_OPPOSITION_ACCEPTED_WITH_CONFIRMATION")
    if balanced_timeframe_exploration:
        reasons.append("BALANCED_TIMEFRAME_EXPLORATION")
        reasons.append("MIN1_CHART_AND_VOLUME_CONFIRMATION")
    if aligned_count == 4:
        score += 15
    elif measurements[0].direction != selected_direction:
        score += 5
        reasons.append("MIN1_PULLBACK_WITH_HIGHER_TIMEFRAME_ALIGNMENT")
        if strong_min1_pullback:
            score -= 5
            reasons.append("STRONG_MIN1_COUNTER_MOVE_SCORE_PENALTY")
    # Only momentum supporting the selected direction contributes to the
    # strength bonus. A strong counter-trend H1 candle must not inflate score.
    strong_count = sum(
        1 for item in measurements
        if item.strong and item.direction == selected_direction
    )
    if strong_count >= 2:
        score += 10
        reasons.append("MULTI_TIMEFRAME_MOMENTUM_STRONG")
    if volume_ratio >= minimum_volume_ratio:
        score += 10
        reasons.append("VOLUME_EXPANSION")

    alignment = next(
        (int(item.split("_")[2]) for item in chart_diagnostics
         if item.startswith("CHART_ALIGNMENT_") and "_OF_" in item),
        0,
    )
    if alignment == 3:
        score += 5
        reasons.append("FULL_CHART_ALIGNMENT")

    indicator_alignment = next(
        (item for item in chart_diagnostics if item.startswith("INDICATOR_ALIGNMENT_")),
        "",
    )
    if indicator_alignment:
        try:
            votes, total = indicator_alignment.split("INDICATOR_ALIGNMENT_", 1)[1].split("_OF_")
            if int(total) > 0 and int(votes) * 2 >= int(total) + 1:
                score += 5
                reasons.append("INDICATOR_MAJORITY_CONFIRMATION")
        except (ValueError, IndexError):
            pass

    if regime_bias == selected_direction and regime_confidence >= Decimal("0.70"):
        score += 5
        reasons.append("HIGHER_TIMEFRAME_REGIME_CONFIRMS")
    if breakout_in_direction:
        score += 5
        reasons.append("DIRECTIONAL_STRUCTURE_BREAKOUT")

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
