import unittest
from decimal import Decimal

from mexc_beast.paper.leverage import choose_auto_leverage


class AutoLeverageTests(unittest.TestCase):
    def choose(self, **overrides):
        values = dict(
            score=95, volume_ratio=Decimal("3"), imbalance=Decimal("0.7"),
            spread_bps=Decimal("2"),
            timeframe_returns_pct=(Decimal("0.1"),) * 4,
            available_balance=Decimal("1000"), equity=Decimal("1000"),
            timeframe_alignment=4, chart_alignment=3, flow_aligned=True,
            microprice_edge_bps=Decimal("5"), atr_pct=Decimal("0.03"),
        )
        values.update(overrides)
        return choose_auto_leverage(**values)

    def test_high_quality_low_volatility_can_select_large_leverage(self):
        result = self.choose()
        self.assertGreater(result.leverage, Decimal("20"))
        self.assertLessEqual(result.leverage, Decimal("500"))

    def test_volatility_caps_leverage(self):
        result = self.choose(timeframe_returns_pct=(Decimal("4"),))
        self.assertLessEqual(result.leverage, Decimal("10"))

    def test_drawdown_and_loss_streak_reduce_leverage(self):
        normal = self.choose()
        stressed = self.choose(drawdown_pct=Decimal("6"), loss_streak=3)
        self.assertLess(stressed.leverage, normal.leverage)

    def test_requested_and_contract_caps_are_never_exceeded(self):
        result = self.choose(requested_cap=Decimal("25"), contract_cap=Decimal("12"))
        self.assertLessEqual(result.leverage, Decimal("12"))

    def test_invalid_non_finite_inputs_rejected(self):
        with self.assertRaises(ValueError):
            self.choose(spread_bps=Decimal("NaN"))


    def test_very_strong_low_volatility_signal_can_reach_500x_simulation_cap(self):
        result = self.choose(
            score=95, volume_ratio=Decimal("3"), imbalance=Decimal("1"),
            timeframe_returns_pct=(Decimal("0.01"), Decimal("0.01")),
        )
        self.assertEqual(result.tier, "EXTREME_500")\n        self.assertGreater(result.leverage, Decimal("400"))\n        self.assertLessEqual(result.leverage, Decimal("500"))

if __name__ == "__main__":
    unittest.main()
