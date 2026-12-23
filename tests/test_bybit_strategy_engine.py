import unittest
from unittest.mock import patch
from decimal import Decimal as D
from types import SimpleNamespace

from mexc_beast.bybit_strategy_engine import choose_strategy
from mexc_beast.bybit_strategy_learning import DEFAULT_SHADOW_STRATEGY_MODEL


def row(direction="LONG", flags=(), values=(), volume="2.2", spread="3",
        frames=None):
    signal = SimpleNamespace(
        direction=direction,
        volume_ratio=D(volume),
        chart_diagnostics=tuple(flags) + tuple(values),
        timeframe_returns=frames or (),
    )
    return SimpleNamespace(signal=signal, spread_bps=D(spread))


class StrategySelectorTests(unittest.TestCase):
    def test_selects_trend_following_from_multiple_independent_votes(self):
        result = choose_strategy(row(flags=(
            "EMA9_ABOVE_EMA21", "MACD_BULLISH", "PRICE_ABOVE_VWAP",
            "DMI_BULLISH", "OBV_RISING",
        ), values=("REGIME_BIAS=LONG", "REGIME_CONFIDENCE=0.72",
                   "REGIME_NAME=TRENDING")))
        self.assertIsNotNone(result)
        self.assertEqual(result.name, "TREND_FOLLOWING")
        self.assertEqual(result.direction, "LONG")

    def test_selects_breakout_only_with_volume_spread_and_chart_confirmation(self):
        result = choose_strategy(row(flags=(
            "BREAKOUT_UP", "EMA9_ABOVE_EMA21", "MACD_BULLISH",
        ), values=("REGIME_NAME=TRENDING", "REGIME_BIAS=LONG",
                   "REGIME_CONFIDENCE=0.65"), volume="2.5", spread="4"))
        self.assertIsNotNone(result)
        self.assertEqual(result.name, "BREAKOUT")

    def test_selects_weak_minute_pullback_with_three_higher_frames_aligned(self):
        frames = (
            SimpleNamespace(interval="Min1", direction="SHORT", strong=False),
            SimpleNamespace(interval="Min5", direction="LONG", strong=True),
            SimpleNamespace(interval="Min15", direction="LONG", strong=True),
            SimpleNamespace(interval="Min60", direction="LONG", strong=True),
        )
        result = choose_strategy(row(
            flags=("EMA9_ABOVE_EMA21", "MACD_BULLISH", "DMI_BULLISH"),
            values=("REGIME_NAME=TRENDING", "REGIME_BIAS=LONG",
                    "REGIME_CONFIDENCE=0.81"),
            frames=frames,
        ))
        self.assertIsNotNone(result)
        self.assertEqual(result.name, "PULLBACK_CONTINUATION")

    def test_mean_reversion_requires_extreme_oscillators_and_band_break(self):
        result = choose_strategy(row(
            flags=("BOLLINGER_LOWER_BREAK",),
            values=("RSI14=24", "STOCH14=12", "REGIME_NAME=RANGE",
                    "REGIME_BIAS=NEUTRAL", "REGIME_CONFIDENCE=0.30"),
        ))
        self.assertIsNotNone(result)
        self.assertEqual(result.name, "MEAN_REVERSION")

    def test_shadow_model_is_secondary_and_bounded_after_ten_samples(self):
        with patch(
            "mexc_beast.bybit_strategy_engine.predict_strategy_probability",
            side_effect=(
                {"probability": 0.5, "samples": 0, "adjustment": 0},
                {"probability": 0.1, "samples": 10, "adjustment": -8},
            ),
        ) as predict:
            result = choose_strategy(row(
                flags=("BREAKOUT_UP", "EMA9_ABOVE_EMA21", "MACD_BULLISH"),
                values=("REGIME_NAME=TRENDING", "REGIME_BIAS=LONG",
                        "REGIME_CONFIDENCE=0.65"),
                volume="2.0", spread="4",
            ))
        self.assertIsNotNone(result)
        self.assertEqual(result.name, "BREAKOUT")
        self.assertEqual(result.score, 78)
        self.assertIn("SHADOW_ADJUSTMENT=-2", result.rationale)
        self.assertEqual(predict.call_args_list[1].args[0],
                         DEFAULT_SHADOW_STRATEGY_MODEL)

    def test_verified_reward_can_switch_selection_to_better_economics(self):
        # Both playbooks qualify. The deterministic trend score is higher,
        # but verified reward evidence favours breakout enough to change the
        # winner. This proves learning affects the actual selected strategy.
        neutral = {
            "probability": 0.5, "samples": 12, "adjustment": 0,
            "average_normalized_reward": 0.0, "reward_samples": 12,
        }
        trend = dict(neutral, reward_adjustment=-5)
        breakout = dict(neutral, reward_adjustment=5)
        with (
            patch(
                "mexc_beast.bybit_strategy_engine.predict_strategy_probability",
                side_effect=(trend, {"probability": 0.5, "samples": 0, "adjustment": 0},
                             breakout, {"probability": 0.5, "samples": 0, "adjustment": 0}),
            ),
            patch("mexc_beast.bybit_strategy_engine.strategy_profile_adjustment",
                  return_value=0),
            patch("mexc_beast.bybit_strategy_engine.evolved_strategy_adjustment",
                  return_value=(0, None)),
        ):
            result = choose_strategy(row(flags=(
                "BREAKOUT_UP", "EMA9_ABOVE_EMA21", "MACD_BULLISH",
                "PRICE_ABOVE_VWAP", "DMI_BULLISH", "OBV_RISING",
            ), values=("REGIME_NAME=TREND_UP", "REGIME_BIAS=NEUTRAL",
                       "REGIME_CONFIDENCE=0.40"), volume="1.8", spread="3"))
        self.assertIsNotNone(result)
        self.assertEqual(result.name, "BREAKOUT")
        self.assertIn("VERIFIED_REWARD_RANKING_ADJUSTMENT=10", result.rationale)

    def test_no_strategy_is_selected_from_weak_or_conflicting_evidence(self):
        self.assertIsNone(choose_strategy(row(
            flags=("EMA9_ABOVE_EMA21",),
            values=("REGIME_NAME=TRENDING", "REGIME_BIAS=SHORT",
                    "REGIME_CONFIDENCE=0.90"),
            volume="1.1",
        )))

    def test_missing_signal_returns_no_strategy(self):
        self.assertIsNone(choose_strategy(SimpleNamespace(signal=None)))


if __name__ == "__main__":
    unittest.main()
