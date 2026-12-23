"""Context-aware strategy selector for the Bybit Demo decision pipeline.

The selector ranks distinct playbooks from already-validated closed-candle
features. It is deterministic and explainable; it does not claim probabilities.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
from pathlib import Path
from decimal import Decimal, InvalidOperation
from typing import Iterable

from mexc_beast.bybit_strategy_learning import (
    DEFAULT_SHADOW_STRATEGY_MODEL, DEFAULT_STRATEGY_MODEL,
    predict_strategy_probability,
)
from mexc_beast.bybit_autonomous_optimizer import strategy_profile_adjustment
from mexc_beast.bybit_strategy_discovery import evolved_strategy_adjustment

D = Decimal
ZERO = D("0")


@dataclass(frozen=True, slots=True)
class StrategyChoice:
    name: str
    direction: str
    score: int
    confidence: Decimal
    stop_atr_multiplier: Decimal
    target_r_multiple: Decimal
    rationale: tuple[str, ...]


def _diagnostics(items: Iterable[str]) -> tuple[dict[str, str], set[str]]:
    values: dict[str, str] = {}
    flags: set[str] = set()
    for raw in items:
        item = str(raw)
        if "=" in item:
            key, value = item.split("=", 1)
            values[key.strip().upper()] = value.strip().upper()
        else:
            flags.add(item.strip().upper())
    return values, flags


def _number(values: dict[str, str], key: str) -> Decimal | None:
    raw = values.get(key)
    if raw is None:
        return None
    try:
        value = D(raw)
    except (InvalidOperation, ValueError, TypeError):
        return None
    return value if value.is_finite() else None


def choose_strategy(row) -> StrategyChoice | None:
    """Choose the best supported playbook for a scanner row, or abstain.

    Candidate playbooks:
      * trend_following: multi-indicator and higher-timeframe trend agreement;
      * breakout: confirmed structure break with volume participation;
      * pullback_continuation: aligned higher timeframes with a weak Min1 pullback;
      * mean_reversion: exhausted oscillator plus Bollinger extension in a
        neutral/range regime.

    Scores rank setup evidence only; they are not win probabilities. A minimum
    score is required so the engine does not force a trade when no playbook fits.
    """
    signal = getattr(row, "signal", None)
    if signal is None:
        return None
    direction = str(getattr(signal, "direction", "")).upper()
    if direction not in {"LONG", "SHORT"}:
        return None
    values, flags = _diagnostics(getattr(signal, "chart_diagnostics", ()) or ())
    regime = values.get("REGIME_NAME", "UNKNOWN")
    regime_bias = values.get("REGIME_BIAS", "NEUTRAL")
    regime_conf = _number(values, "REGIME_CONFIDENCE")
    rsi = _number(values, "RSI14")
    stoch = _number(values, "STOCH14")
    volume = getattr(signal, "volume_ratio", ZERO)
    try:
        volume = D(str(volume))
    except (InvalidOperation, TypeError, ValueError):
        return None
    if not volume.is_finite() or volume < ZERO:
        return None
    spread = getattr(row, "spread_bps", ZERO)
    try:
        spread = D(str(spread))
    except (InvalidOperation, TypeError, ValueError):
        return None
    if not spread.is_finite() or spread < ZERO:
        return None

    long = direction == "LONG"
    expected = {
        "EMA9_ABOVE_EMA21" if long else "EMA9_BELOW_EMA21",
        "MACD_BULLISH" if long else "MACD_BEARISH",
        "PRICE_ABOVE_VWAP" if long else "PRICE_BELOW_VWAP",
        "DMI_BULLISH" if long else "DMI_BEARISH",
        "OBV_RISING" if long else "OBV_FALLING",
    }
    opposing = {
        "EMA9_BELOW_EMA21" if long else "EMA9_ABOVE_EMA21",
        "MACD_BEARISH" if long else "MACD_BULLISH",
        "PRICE_BELOW_VWAP" if long else "PRICE_ABOVE_VWAP",
    }
    alignment = sum(flag in flags for flag in expected)
    opposition = sum(flag in flags for flag in opposing)
    candidates: list[StrategyChoice] = []

    # Trend following requires multiple independent chart reads, not a single
    # regime label. A weak/unknown regime is allowed when chart evidence agrees.
    trend_ok = (
        alignment >= 3 and opposition <= 1
        and (regime_bias == direction or regime_conf is None
             or regime_conf < D("0.60") or regime_bias == "NEUTRAL")
    )
    if trend_ok:
        score = min(100, 64 + alignment * 6 + (6 if regime_bias == direction else 0))
        candidates.append(StrategyChoice(
            "TREND_FOLLOWING", direction, score, D(score) / D("100"),
            D("1.6"), D("2.2"),
            tuple(sorted(expected.intersection(flags))) +
            (("HIGHER_TF_TREND_ALIGNED",) if regime_bias == direction else ()),
        ))

    breakout_flag = "BREAKOUT_UP" if long else "BREAKOUT_DOWN"
    if (breakout_flag in flags and volume >= D("1.8")
            and spread <= D("10") and alignment >= 2
            and opposition <= 1):
        score = min(100, 72 + min(12, int((volume - D("1.8")) * 10))
                    + alignment * 3)
        candidates.append(StrategyChoice(
            "BREAKOUT", direction, score, D(score) / D("100"),
            D("1.8"), D("2.8"),
            (breakout_flag, "VOLUME_CONFIRMED", f"CHART_VOTES_{alignment}"),
        ))

    # A pullback is valid only when all slower frames agree and Min1 is the
    # sole, weak counter-move. The signal engine exposes the per-frame returns.
    returns = {
        str(getattr(item, "interval", "")): item
        for item in (getattr(signal, "timeframe_returns", ()) or ())
    }
    min1 = returns.get("Min1")
    higher = [returns.get(name) for name in ("Min5", "Min15", "Min60")]
    if min1 is not None and all(item is not None for item in higher):
        min1_dir = str(getattr(min1, "direction", "")).upper()
        higher_dirs = {str(getattr(item, "direction", "")).upper() for item in higher}
        weak_pullback = (
            min1_dir != direction and not bool(getattr(min1, "strong", True))
            and higher_dirs == {direction}
        )
        if weak_pullback and regime_bias == direction and alignment >= 2:
            score = min(100, 76 + alignment * 4
                        + (5 if regime_conf is not None and regime_conf >= D("0.60") else 0))
            candidates.append(StrategyChoice(
                "PULLBACK_CONTINUATION", direction, score, D(score) / D("100"),
                D("1.35"), D("2.0"),
                ("MIN1_WEAK_PULLBACK", "MIN5_MIN15_MIN60_ALIGNED"),
            ))

    # Mean reversion needs an actual volatility-band extension and exhausted
    # oscillators. It is disabled in a strong directional regime.
    range_regime = regime in {"RANGE", "SIDEWAYS", "LOW_VOLATILITY", "UNKNOWN"}
    if rsi is not None and stoch is not None and range_regime and (
        regime_conf is None or regime_conf < D("0.70")
    ):
        lower_extension = "BOLLINGER_LOWER_BREAK" in flags
        upper_extension = "BOLLINGER_UPPER_BREAK" in flags
        exhausted = (
            (long and rsi <= D("32") and stoch <= D("25") and lower_extension)
            or (not long and rsi >= D("68") and stoch >= D("75") and upper_extension)
        )
        if exhausted and spread <= D("10"):
            candidates.append(StrategyChoice(
                "MEAN_REVERSION", direction, 78, D("0.78"),
                D("1.25"), D("1.7"),
                ("OSCILLATOR_EXTREME", "BOLLINGER_EXTENSION", "NON_TREND_REGIME"),
            ))

    if not candidates:
        # Preserve a transparent baseline playbook when the validated four-timeframe
        # scanner has already produced a strong signal but richer diagnostics are
        # unavailable. This is not a fallback around stale/invalid market data:
        # the scanner itself must have emitted a qualified signal.
        base_score = int(getattr(signal, "score", 0) or 0)
        chart_alignment = int(getattr(row, "chart_alignment", 0) or 0)
        if base_score >= 70 and chart_alignment >= 2 and volume >= D("1.0"):
            candidates.append(StrategyChoice(
                "MULTITIMEFRAME_MOMENTUM", direction, min(80, base_score),
                D(min(80, base_score)) / D("100"), D("1.5"), D("1.8"),
                ("VALIDATED_MULTITIMEFRAME_SIGNAL", "BASELINE_PLAYBOOK"),
            ))
    if not candidates:
        return None

    # A small online model can adjust playbook ranking only after at least
    # three verified closes for that strategy. The adjustment is bounded to
    # +/-8 points and never bypasses the deterministic minimum evidence gate.
    features = {
        "regime_name": regime if regime in {"TREND_UP", "TREND_DOWN", "HIGH_VOLATILITY", "RANGE", "TRANSITION"} else "UNKNOWN",
        "direction": direction,
        "signal_score": max(0.0, min(100.0, float(getattr(signal, "score", 0) or 0))),
        "regime_confidence": max(0.0, min(1.0, float(regime_conf if regime_conf is not None else D("0.5")))),
        "volume_ratio": max(0.0, min(5.0, float(volume))),
        "spread_bps": max(0.0, min(50.0, float(spread))),
        "atr_pct": max(0.0, min(5.0, float(getattr(row, "atr_pct", ZERO) or ZERO))),
        "chart_alignment": max(0.0, min(3.0, float(getattr(row, "chart_alignment", 0) or 0))),
    }
    if rsi is not None:
        features["rsi_directional"] = max(0.0, min(100.0, float(rsi if direction == "LONG" else D("100") - rsi)))
    if stoch is not None:
        features["stoch_directional"] = max(0.0, min(100.0, float(stoch if direction == "LONG" else D("100") - stoch)))
    for item in getattr(signal, "chart_diagnostics", ()) or ():
        raw = str(item).upper()
        if raw.startswith("INDICATOR_ALIGNMENT_") and "_OF_" in raw:
            try:
                votes, total = raw.removeprefix("INDICATOR_ALIGNMENT_").split("_OF_", 1)
                ratio = float(votes) / float(total)
                if math.isfinite(ratio) and 0 <= ratio <= 1:
                    features["indicator_alignment"] = ratio
            except (ValueError, ZeroDivisionError):
                pass
            break
    breakout_flag = "BREAKOUT_UP" if direction == "LONG" else "BREAKOUT_DOWN"
    features["breakout_in_direction"] = float(breakout_flag in flags)
    features["regime_aligned"] = float(regime_bias == direction)
    for key, positive in (
        ("ema_aligned", "EMA9_ABOVE_EMA21" if direction == "LONG" else "EMA9_BELOW_EMA21"),
        ("macd_aligned", "MACD_BULLISH" if direction == "LONG" else "MACD_BEARISH"),
        ("vwap_aligned", "PRICE_ABOVE_VWAP" if direction == "LONG" else "PRICE_BELOW_VWAP"),
        ("dmi_aligned", "DMI_BULLISH" if direction == "LONG" else "DMI_BEARISH"),
        ("obv_aligned", "OBV_RISING" if direction == "LONG" else "OBV_FALLING"),
    ):
        features[key] = float(positive in flags)

    adjusted: list[StrategyChoice] = []
    try:
        for candidate in candidates:
            learned = predict_strategy_probability(
                DEFAULT_STRATEGY_MODEL,
                strategy_name=candidate.name,
                features=features,
            )
            # Shadow observations are a secondary signal only: require ten
            # resolved hypothetical outcomes and cap their contribution at
            # +/-2 ranking points. Verified fills retain the stronger weight.
            try:
                shadow = predict_strategy_probability(
                    DEFAULT_SHADOW_STRATEGY_MODEL,
                    strategy_name=candidate.name,
                    features=features,
                )
                shadow_adjustment = (
                    max(-2, min(2, int(round(float(shadow["adjustment"]) * 0.25))))
                    if int(shadow["samples"]) >= 10 else 0
                )
            except (OSError, ValueError, TypeError, ArithmeticError):
                shadow = {"samples": 0, "probability": 0.5}
                shadow_adjustment = 0
            autonomous_adjustment = strategy_profile_adjustment(candidate.name)
            evolved_adjustment, evolved_variant = evolved_strategy_adjustment(
                candidate.name, features,
            )
            reward_adjustment = int(learned.get("reward_adjustment", 0))
            # Verified net reward is the strongest learning signal for ranking:
            # a strategy with persistent negative expectancy must be able to lose
            # to a slightly lower-scoring playbook with better realized economics.
            # Keep the multiplier bounded and leave all execution/risk controls
            # entirely outside the strategy-ranking feedback loop.
            reward_ranking_adjustment = max(-12, min(12, int(round(reward_adjustment * 1.5))))
            combined_adjustment = (
                int(learned["adjustment"]) + reward_ranking_adjustment
                + shadow_adjustment + autonomous_adjustment + evolved_adjustment
            )
            score = max(0, min(100, candidate.score + combined_adjustment))
            rationale = candidate.rationale + (
                # Keep the established diagnostic keys for existing reports.
                f"ONLINE_MODEL_P={float(learned['probability']):.3f}",
                f"ONLINE_MODEL_N={int(learned['samples'])}",
                f"VERIFIED_MODEL_P={float(learned['probability']):.3f}",
                f"VERIFIED_MODEL_N={int(learned['samples'])}",
                f"VERIFIED_AVG_REWARD={float(learned.get('average_normalized_reward', 0.0)):.6f}",
                f"VERIFIED_REWARD_N={int(learned.get('reward_samples', 0))}",
                f"VERIFIED_REWARD_ADJUSTMENT={reward_adjustment}",
                f"VERIFIED_REWARD_RANKING_ADJUSTMENT={reward_ranking_adjustment}",
                f"SHADOW_MODEL_N={int(shadow['samples'])}",
                f"SHADOW_ADJUSTMENT={shadow_adjustment}",
                f"AUTONOMOUS_OOS_ADJUSTMENT={autonomous_adjustment}",
                f"EVOLVED_VARIANT={evolved_variant or 'NONE'}",
                f"EVOLVED_VARIANT_ADJUSTMENT={evolved_adjustment}",
            )
            adjusted.append(StrategyChoice(
                candidate.name, candidate.direction, score,
                D(score) / D("100"), candidate.stop_atr_multiplier,
                candidate.target_r_multiple, rationale,
            ))
    except (OSError, ValueError, TypeError, ArithmeticError):
        # A corrupt model must not silently turn into an unlearned trade.
        return None
    # Highest adjusted score wins. Stable tie-break keeps selection reproducible.
    selected = sorted(adjusted, key=lambda item: (-item.score, item.name))[0]
    # Learning is a ranking signal, not an extra entry veto. Every item in
    # candidates has already passed its deterministic playbook evidence gate;
    # let the learned model reorder those qualified choices without silently
    # suppressing all trades when a strategy has accumulated negative outcomes.
    return selected
