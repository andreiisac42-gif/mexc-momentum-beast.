import unittest
from decimal import Decimal as D

from mexc_beast.bybit_adaptive_leverage import select_adaptive_leverage
from mexc_beast.bybit_demo_risk import build_demo_order_plan


class AdaptiveLeverageTests(unittest.TestCase):
    def decide(self, **overrides):
        args = dict(score=95, spread_bps=D("1"), atr_pct=D("1"),
                    regime_confidence=D("0.9"), chart_alignment=3)
        args.update(overrides)
        return select_adaptive_leverage(**args)

    def test_zero_means_skip_on_wide_spread(self):
        self.assertEqual(self.decide(spread_bps=D("9")).leverage, 0)

    def test_zero_means_skip_on_extreme_volatility(self):
        self.assertEqual(self.decide(atr_pct=D("4")).leverage, 0)

    def test_uncertain_regime_caps_at_one_x(self):
        self.assertEqual(self.decide(regime_confidence=D("0.4")).leverage, 1)

    def test_strong_context_allows_three_x(self):
        self.assertEqual(self.decide().leverage, 3)

    def test_good_but_not_perfect_context_caps_at_two_x(self):
        self.assertEqual(self.decide(score=88, spread_bps=D("4"),
                                     atr_pct=D("2"), chart_alignment=2).leverage, 2)

    def test_configured_cap_is_respected(self):
        self.assertEqual(self.decide(max_leverage=2).leverage, 2)

    def test_risk_planner_rejects_unsafe_context(self):
        plan = build_demo_order_plan(
            symbol="BTCUSDT", direction="LONG", score=95,
            entry_price=D("100"), stop_loss=D("99"), take_profit=D("102"),
            equity=D("1000"), available_balance=D("1000"),
            quantity_step=D("0.001"), minimum_quantity=D("0.001"),
            minimum_notional=D("5"), spread_bps=D("9"),
        )
        self.assertFalse(plan.accepted)
        self.assertEqual(plan.reason, "NO_TRADE:SPREAD_TOO_WIDE")


if __name__ == "__main__":
    unittest.main()
