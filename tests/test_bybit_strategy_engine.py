import unittest
from decimal import Decimal as D
from types import SimpleNamespace

from mexc_beast.bybit_strategy_engine import choose_strategy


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
