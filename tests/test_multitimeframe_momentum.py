import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from mexc_beast.market.candles import Candle
from mexc_beast.strategies.multitimeframe import evaluate_chart_reversal, evaluate_momentum


NOW = 1_800_000_000
SYMBOL = "BTC_USDT"
STEPS = {"Min1": 60, "Min5": 300, "Min15": 900, "Min60": 3600}


def make_rows(interval, direction="up", count=30, volume_spike=False):
    step = STEPS[interval]
    end = (NOW // step) * step - step
    rows = []
    for index in range(count):
        timestamp = end - (count - index - 1) * step
        if direction == "up":
            close = Decimal("100") + Decimal(index) * Decimal("0.5")
        else:
            close = Decimal("115") - Decimal(index) * Decimal("0.5")
        volume = Decimal("100")
        if volume_spike and index == count - 1:
            volume = Decimal("250")
        rows.append(Candle(
            SYMBOL, interval, timestamp,
            close - Decimal("0.1"), close + Decimal("0.2"),
            close - Decimal("0.2"), close, volume,
        ))
    return rows


def dataset(direction="up", volume_spike=True):
    return {
        interval: make_rows(interval, direction, volume_spike=volume_spike)
        for interval in STEPS
    }


class MultiTimeframeMomentumTests(unittest.TestCase):
    def test_aligned_bullish_setup_produces_long(self):
        result = evaluate_momentum(
            SYMBOL, dataset(), now_seconds=NOW, minimum_score=75
        )
        self.assertIsNotNone(result.signal)
        self.assertEqual(result.signal.direction, "LONG")
        self.assertGreaterEqual(result.signal.score, 75)
        self.assertIn("ALL_TIMEFRAMES_ALIGNED", result.signal.reasons)
        self.assertIn("EMA9_ABOVE_EMA21", result.signal.chart_diagnostics)
        self.assertIn("MACD_BULLISH", result.signal.chart_diagnostics)
        self.assertIn("PRICE_ABOVE_VWAP", result.signal.chart_diagnostics)
        self.assertTrue(any(item.startswith("RSI14=") for item in result.signal.chart_diagnostics))
        self.assertTrue(any(item.startswith("ATR14_PCT=") for item in result.signal.chart_diagnostics))

    def test_chart_reversal_requires_full_opposing_indicator_confluence(self):
        bearish = make_rows("Min1", "down")
        self.assertTrue(evaluate_chart_reversal(
            SYMBOL, bearish, now_seconds=NOW, position_direction="LONG",
        ))
        self.assertFalse(evaluate_chart_reversal(
            SYMBOL, bearish, now_seconds=NOW, position_direction="SHORT",
        ))

    def test_aligned_bearish_setup_produces_short(self):
        result = evaluate_momentum(
            SYMBOL, dataset("down"), now_seconds=NOW, minimum_score=75
        )
        self.assertIsNotNone(result.signal)
        self.assertEqual(result.signal.direction, "SHORT")

    def test_quality_score_rewards_independent_chart_confirmation(self):
        rows = dataset()
        with patch(
            "mexc_beast.strategies.multitimeframe._chart_context",
            return_value=(("CHART_ALIGNMENT_2_OF_3",), 2),
        ):
            baseline = evaluate_momentum(SYMBOL, rows, now_seconds=NOW)
        with patch(
            "mexc_beast.strategies.multitimeframe._chart_context",
            return_value=(("CHART_ALIGNMENT_3_OF_3",
                           "INDICATOR_ALIGNMENT_5_OF_6"), 3),
        ):
            confirmed = evaluate_momentum(SYMBOL, rows, now_seconds=NOW)
        self.assertIsNotNone(baseline.signal)
        self.assertIsNotNone(confirmed.signal)
        self.assertEqual(confirmed.signal.score, baseline.signal.score + 10)
        self.assertIn("FULL_CHART_ALIGNMENT", confirmed.signal.reasons)
        self.assertIn("INDICATOR_MAJORITY_CONFIRMATION", confirmed.signal.reasons)

    def test_quality_score_does_not_reward_indicator_minority(self):
        rows = dataset()
        with patch(
            "mexc_beast.strategies.multitimeframe._chart_context",
            return_value=(("CHART_ALIGNMENT_3_OF_3",
                           "INDICATOR_ALIGNMENT_2_OF_6"), 3),
        ):
            result = evaluate_momentum(SYMBOL, rows, now_seconds=NOW)
        self.assertIsNotNone(result.signal)
        self.assertNotIn("INDICATOR_MAJORITY_CONFIRMATION", result.signal.reasons)

    def test_strong_opposing_higher_timeframe_regime_blocks_entry(self):
        rows = {
            interval: make_rows(interval, "up", count=60, volume_spike=True)
            for interval in STEPS
        }
        regime = SimpleNamespace(
            name="TREND_DOWN", directional_bias="SHORT", confidence=80,
            atr_pct=Decimal("0.5"),
        )
        with patch(
            "mexc_beast.strategies.multitimeframe.assess_market_regime",
            return_value=regime,
        ), patch(
            "mexc_beast.strategies.multitimeframe._chart_context",
            return_value=(("CHART_ALIGNMENT_3_OF_3",), 3),
        ):
            result = evaluate_momentum(SYMBOL, rows, now_seconds=NOW)
        self.assertIsNone(result.signal)
        self.assertEqual(
            result.rejection_reasons,
            ("STRONG_HIGHER_TIMEFRAME_TREND_OPPOSES_SIGNAL",),
        )

    def test_regime_confidence_is_normalized_to_zero_to_one(self):
        rows = {
            interval: make_rows(interval, "up", count=60, volume_spike=True)
            for interval in STEPS
        }
        regime = SimpleNamespace(
            name="TREND_UP", directional_bias="LONG", confidence=80,
            atr_pct=Decimal("0.5"),
        )
        with patch(
            "mexc_beast.strategies.multitimeframe.assess_market_regime",
            return_value=regime,
        ), patch(
            "mexc_beast.strategies.multitimeframe._chart_context",
            return_value=(("CHART_ALIGNMENT_3_OF_3",), 3),
        ):
            result = evaluate_momentum(SYMBOL, rows, now_seconds=NOW)
        self.assertIsNotNone(result.signal)
        self.assertIn("REGIME_CONFIDENCE=0.8", result.signal.chart_diagnostics)

    def test_timeframe_divergence_is_rejected(self):
        rows = dataset()
        rows["Min60"] = make_rows("Min60", "down")
        result = evaluate_momentum(SYMBOL, rows, now_seconds=NOW)
        self.assertIsNone(result.signal)
        self.assertEqual(result.rejection_reasons[0], "TIMEFRAME_DIVERGENCE")
        self.assertEqual(len(result.rejection_reasons), 2)
        self.assertTrue(result.rejection_reasons[1].startswith("TIMEFRAME_DIVERGENCE_DETAIL:"))
        self.assertIn("Min60=SHORT:", result.rejection_reasons[1])
        self.assertIn("Min1=LONG:", result.rejection_reasons[1])


    def test_weak_min1_pullback_is_allowed_when_5m_15m_60m_align(self):
        rows = dataset()
        base = rows["Min1"][-4].close
        for offset, index in enumerate(range(len(rows["Min1"]) - 3, len(rows["Min1"])) , 1):
            close = base * (Decimal("1") - Decimal(offset) * Decimal("0.0001"))
            old = rows["Min1"][index]
            rows["Min1"][index] = Candle(
                old.symbol, old.interval, old.timestamp,
                close, close + Decimal("0.02"), close - Decimal("0.02"),
                close, Decimal("250") if index == len(rows["Min1"]) - 1 else old.volume,
            )
        with patch(
            "mexc_beast.strategies.multitimeframe._chart_context",
            return_value=(("CHART_ALIGNMENT_2_OF_3", "INDICATOR_ALIGNMENT_5_OF_6"), 2),
        ):
            result = evaluate_momentum(
                SYMBOL, rows, now_seconds=NOW, minimum_score=75,
                allow_three_timeframe_alignment=True,
            )
        self.assertIsNotNone(result.signal)
        self.assertEqual(result.signal.direction, "LONG")
        self.assertIn("MIN1_PULLBACK_WITH_HIGHER_TIMEFRAME_ALIGNMENT", result.signal.reasons)

    def test_bybit_can_accept_chart_confirmed_strong_min1_pullback(self):
        rows = dataset()
        rows["Min1"] = make_rows("Min1", "down", volume_spike=True)
        with patch(
            "mexc_beast.strategies.multitimeframe._chart_context",
            return_value=(("CHART_ALIGNMENT_2_OF_3",
                           "INDICATOR_ALIGNMENT_5_OF_6"), 2),
        ):
            result = evaluate_momentum(
                SYMBOL, rows, now_seconds=NOW, minimum_score=75,
                allow_three_timeframe_alignment=True,
                allow_strong_min1_pullback=True,
            )
        self.assertIsNotNone(result.signal)
        self.assertEqual(result.signal.direction, "LONG")
        self.assertIn("STRONG_MIN1_COUNTER_MOVE_SCORE_PENALTY", result.signal.reasons)

    def test_strong_min1_countertrend_is_still_rejected(self):
        rows = dataset()
        rows["Min1"] = make_rows("Min1", "down")
        result = evaluate_momentum(
            SYMBOL, rows, now_seconds=NOW, minimum_score=75,
            allow_three_timeframe_alignment=True,
        )
        self.assertIsNone(result.signal)
        self.assertEqual(result.rejection_reasons[0], "TIMEFRAME_DIVERGENCE")

    def test_15m_60m_disagreement_is_never_overridden_by_min1(self):
        rows = dataset()
        rows["Min60"] = make_rows("Min60", "down")
        result = evaluate_momentum(
            SYMBOL, rows, now_seconds=NOW, minimum_score=75,
            allow_three_timeframe_alignment=True,
        )
        self.assertIsNone(result.signal)
        self.assertEqual(result.rejection_reasons[0], "TIMEFRAME_DIVERGENCE")

    def test_incomplete_current_candle_is_not_used(self):
        rows = dataset(volume_spike=False)
        last = rows["Min1"][-1]
        rows["Min1"].append(Candle(
            last.symbol, last.interval, NOW, last.open, last.high,
            last.low, last.close, Decimal("10000")
        ))
        result = evaluate_momentum(SYMBOL, rows, now_seconds=NOW)
        self.assertIsNone(result.signal)
        self.assertEqual(result.rejection_reasons, ("VOLUME_RATIO_BELOW_MINIMUM",))

    def test_missing_timeframe_fails_closed(self):
        rows = dataset()
        rows["Min15"] = []
        result = evaluate_momentum(SYMBOL, rows, now_seconds=NOW)
        self.assertIsNone(result.signal)
        self.assertTrue(any(reason.startswith("Min15_NO_CANDLES") for reason in result.rejection_reasons))

    def test_gap_in_timeframe_fails_closed(self):
        rows = dataset()
        rows["Min5"].pop(10)
        result = evaluate_momentum(SYMBOL, rows, now_seconds=NOW)
        self.assertIsNone(result.signal)
        self.assertTrue(any("CANDLE_GAPS" in reason for reason in result.rejection_reasons))

    def test_invalid_score_configuration_is_rejected(self):
        with self.assertRaises(ValueError):
            evaluate_momentum(SYMBOL, dataset(), now_seconds=NOW, minimum_score=0)


    def test_bybit_accepts_confirmed_three_lower_timeframe_majority(self):
        rows = dataset()
        rows["Min60"] = make_rows("Min60", "down", volume_spike=True)
        with patch(
            "mexc_beast.strategies.multitimeframe._chart_context",
            return_value=((
                "CHART_ALIGNMENT_3_OF_3", "INDICATOR_ALIGNMENT_5_OF_6",
                "BREAKOUT_UP",
            ), 3),
        ):
            result = evaluate_momentum(
                SYMBOL, rows, now_seconds=NOW, minimum_score=75,
                allow_three_timeframe_alignment=True,
                allow_strong_min1_pullback=True,
                allow_majority_countertrend=True,
            )
        self.assertIsNotNone(result.signal)
        self.assertEqual(result.signal.direction, "LONG")
        self.assertIn("THREE_LOWER_TIMEFRAMES_COUNTERTREND", result.signal.reasons)
        self.assertIn("MIN60_OPPOSITION_ACCEPTED_WITH_CONFIRMATION", result.signal.reasons)

    def test_bybit_majority_countertrend_requires_breakout(self):
        rows = dataset()
        rows["Min60"] = make_rows("Min60", "down", volume_spike=True)
        with patch(
            "mexc_beast.strategies.multitimeframe._chart_context",
            return_value=((
                "CHART_ALIGNMENT_3_OF_3", "INDICATOR_ALIGNMENT_5_OF_6",
            ), 3),
        ):
            result = evaluate_momentum(
                SYMBOL, rows, now_seconds=NOW, minimum_score=75,
                allow_three_timeframe_alignment=True,
                allow_strong_min1_pullback=True,
                allow_majority_countertrend=True,
            )
        self.assertIsNone(result.signal)
        self.assertEqual(
            result.rejection_reasons,
            ("COUNTERTREND_CONFIRMATION_REQUIRED",),
        )


    def test_demo_exploration_accepts_balanced_two_to_two_split_with_full_chart_and_volume(self):
        rows = dataset()
        rows["Min15"] = make_rows("Min15", "down", volume_spike=True)
        rows["Min60"] = make_rows("Min60", "down", volume_spike=True)
        with patch(
            "mexc_beast.strategies.multitimeframe._chart_context",
            return_value=((
                "CHART_ALIGNMENT_3_OF_3", "INDICATOR_ALIGNMENT_5_OF_6",
            ), 3),
        ):
            result = evaluate_momentum(
                SYMBOL, rows, now_seconds=NOW, minimum_score=70,
                allow_three_timeframe_alignment=True,
                allow_strong_min1_pullback=True,
                allow_majority_countertrend=True,
                allow_balanced_timeframe_exploration=True,
            )
        self.assertIsNotNone(result.signal)
        self.assertEqual(result.signal.direction, "LONG")
        self.assertIn("BALANCED_TIMEFRAME_EXPLORATION", result.signal.reasons)
        self.assertIn("MIN1_CHART_AND_VOLUME_CONFIRMATION", result.signal.reasons)

    def test_demo_balanced_exploration_requires_full_chart_alignment(self):
        rows = dataset()
        rows["Min15"] = make_rows("Min15", "down", volume_spike=True)
        rows["Min60"] = make_rows("Min60", "down", volume_spike=True)
        with patch(
            "mexc_beast.strategies.multitimeframe._chart_context",
            return_value=(("CHART_ALIGNMENT_2_OF_3",), 2),
        ):
            result = evaluate_momentum(
                SYMBOL, rows, now_seconds=NOW, minimum_score=70,
                allow_three_timeframe_alignment=True,
                allow_majority_countertrend=True,
                allow_balanced_timeframe_exploration=True,
            )
        self.assertIsNone(result.signal)
        self.assertEqual(
            result.rejection_reasons,
            ("BALANCED_EXPLORATION_CONFIRMATION_REQUIRED",),
        )


if __name__ == "__main__":
    unittest.main()
