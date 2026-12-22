import unittest
from types import SimpleNamespace

from mexc_beast.bybit_strategy_exit_engine import confirmed_strategy_reversal


def reversal_row(opposite_count=3, qualified=True):
    directions = {
        "Min1": "SHORT", "Min5": "SHORT",
        "Min15": "SHORT" if opposite_count >= 3 else "LONG",
        "Min60": "SHORT" if opposite_count >= 4 else "LONG",
    }
    frames = tuple(
        SimpleNamespace(interval=interval, direction=direction, strong=True)
        for interval, direction in directions.items()
    )
    flags = (
        "EMA9_BELOW_EMA21", "MACD_BEARISH", "PRICE_BELOW_VWAP",
        "DMI_BEARISH", "OBV_FALLING",
    ) if qualified else ("EMA9_BELOW_EMA21",)
    signal = SimpleNamespace(
        direction="SHORT", score=85, volume_ratio=2,
        chart_diagnostics=flags + (
            "REGIME_NAME=TRENDING", "REGIME_BIAS=SHORT",
            "REGIME_CONFIDENCE=0.75",
        ),
        timeframe_returns=frames,
    )
    return SimpleNamespace(symbol="BTCUSDT", signal=signal, rejection=())


class StrategyExitEngineTests(unittest.TestCase):
    def test_qualified_opposite_strategy_and_three_of_four_frames_confirm_exit(self):
        confirmed, reason = confirmed_strategy_reversal(reversal_row(3), "LONG")
        self.assertTrue(confirmed)
        self.assertIn("CONFIRMED_STRATEGY_REVERSAL", reason)
        self.assertIn("TREND_FOLLOWING", reason)

    def test_two_opposing_frames_do_not_confirm_exit(self):
        confirmed, reason = confirmed_strategy_reversal(reversal_row(2), "LONG")
        self.assertFalse(confirmed)
        self.assertEqual(reason, "MULTI_TIMEFRAME_REVERSAL_NOT_CONFIRMED")

    def test_unqualified_opposite_signal_does_not_confirm_exit(self):
        confirmed, reason = confirmed_strategy_reversal(
            reversal_row(4, qualified=False), "LONG"
        )
        self.assertFalse(confirmed)
        self.assertEqual(reason, "NO_QUALIFIED_OPPOSITE_STRATEGY")


    def test_timeframe_rejection_without_opposite_signal_fails_closed(self):
        row = SimpleNamespace(
            symbol="BTCUSDT", signal=None,
            rejection=("TIMEFRAME_DIVERGENCE_DETAIL:Min1=SHORT;Min5=SHORT;Min15=SHORT;Min60=LONG",),
        )
        confirmed, reason = confirmed_strategy_reversal(row, "LONG")
        self.assertFalse(confirmed)
        self.assertEqual(reason, "NO_QUALIFIED_OPPOSITE_STRATEGY")

    def test_invalid_direction_fails_closed(self):
        confirmed, reason = confirmed_strategy_reversal(reversal_row(), "SIDEWAYS")
        self.assertFalse(confirmed)
        self.assertEqual(reason, "INVALID_POSITION_DIRECTION")


if __name__ == "__main__":
    unittest.main()
