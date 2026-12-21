import unittest
from decimal import Decimal as D

from mexc_beast.bybit_adaptive_leverage import select_adaptive_leverage
from mexc_beast.bybit_demo_risk import DemoRiskConfig, build_demo_order_plan


class AdaptiveLeverageTests(unittest.TestCase):
    def decide(self, **overrides):
        args = dict(score=99, spread_bps=D("0.5"), atr_pct=D("0.5"),
                    regime_confidence=D("0.99"), chart_alignment=3)
        args.update(overrides)
        return select_adaptive_leverage(**args)

    def test_zero_means_skip_on_wide_spread(self):
        self.assertEqual(self.decide(spread_bps=D("9")).leverage, 0)

    def test_zero_means_skip_on_extreme_volatility(self):
        self.assertEqual(self.decide(atr_pct=D("4")).leverage, 0)

    def test_zero_means_skip_without_chart_support(self):
        self.assertEqual(self.decide(chart_alignment=0).leverage, 0)

    def test_exceptional_context_allows_100x(self):
        self.assertEqual(self.decide().leverage, 100)

    def test_very_strong_context_allows_50x(self):
        self.assertEqual(self.decide(score=96, spread_bps=D("1.5"),
                                     atr_pct=D("1"), regime_confidence=D("0.95")).leverage, 50)

    def test_strong_context_allows_20x(self):
        self.assertEqual(self.decide(score=92, spread_bps=D("2"),
                                     atr_pct=D("1.5"), regime_confidence=D("0.85"),
                                     chart_alignment=2).leverage, 20)

    def test_elite_context_allows_80x(self):
        self.assertEqual(self.decide(score=97, spread_bps=D("1.2"),
                                     atr_pct=D("0.9"), regime_confidence=D("0.94")).leverage, 80)

    def test_high_quality_context_allows_30x(self):
        self.assertEqual(self.decide(score=94, spread_bps=D("2"),
                                     atr_pct=D("1.4"), regime_confidence=D("0.88")).leverage, 30)

    def test_good_context_allows_15x(self):
        self.assertEqual(self.decide(score=87, spread_bps=D("3.5"),
                                     atr_pct=D("2"), regime_confidence=D("0.75"),
                                     chart_alignment=2).leverage, 15)

    def test_uncertain_regime_uses_10x(self):
        self.assertEqual(self.decide(regime_confidence=D("0.4")).leverage, 10)

    def test_contract_cap_is_respected(self):
        self.assertEqual(self.decide(max_leverage=20).leverage, 20)

    def test_configured_cap_above_exchange_limit_is_rejected(self):
        self.assertEqual(self.decide(max_leverage=101).leverage, 0)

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

    def test_default_demo_cap_is_100x(self):
        self.assertEqual(DemoRiskConfig().max_leverage, 100)

    def test_recovery_mode_doubles_risk_budget_without_changing_leverage(self):
        args = dict(
            symbol="BTCUSDT", direction="LONG", score=99,
            entry_price=D("100"), stop_loss=D("99"), take_profit=D("102"),
            equity=D("1000"), available_balance=D("1000"),
            quantity_step=D("0.001"), minimum_quantity=D("0.001"),
            minimum_notional=D("5"), spread_bps=D("0.5"), atr_pct=D("0.5"),
            regime_confidence=D("0.99"), chart_alignment=3,
        )
        base = build_demo_order_plan(**args)
        recovery = build_demo_order_plan(
            **args, config=DemoRiskConfig(recovery_multiplier=D("2"))
        )
        self.assertTrue(base.accepted)
        self.assertTrue(recovery.accepted)
        self.assertEqual(recovery.risk_usdt, base.risk_usdt * D("2"))
        self.assertEqual(recovery.leverage, base.leverage)

    def test_recovery_multiplier_above_two_is_rejected(self):
        plan = build_demo_order_plan(
            symbol="BTCUSDT", direction="LONG", score=99,
            entry_price=D("100"), stop_loss=D("99"), take_profit=D("102"),
            equity=D("1000"), available_balance=D("1000"),
            quantity_step=D("0.001"), minimum_quantity=D("0.001"),
            minimum_notional=D("5"),
            config=DemoRiskConfig(recovery_multiplier=D("2.1")),
        )
        self.assertFalse(plan.accepted)
        self.assertEqual(plan.reason, "CONFIG_EXCEEDS_HARD_RISK_LIMITS")


if __name__ == "__main__":
    unittest.main()
