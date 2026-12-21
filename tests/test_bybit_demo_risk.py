import unittest
from decimal import Decimal as D

from mexc_beast.bybit_demo_risk import DemoRiskConfig, build_demo_order_plan
from mexc_beast.bybit_demo_runner import DEMO_RISK_CONFIG


class BybitDemoRiskPlannerTests(unittest.TestCase):
    def make(self, **overrides):
        args = dict(
            symbol="BTCUSDT", direction="LONG", score=90,
            entry_price=D("100"), stop_loss=D("99"),
            take_profit=D("102"), equity=D("1000"),
            available_balance=D("1000"), quantity_step=D("0.001"),
            minimum_quantity=D("0.001"), minimum_notional=D("5"),
        )
        args.update(overrides)
        return build_demo_order_plan(**args)

    def test_long_plan_is_bounded_and_not_submitted(self):
        plan = self.make()
        self.assertTrue(plan.accepted)
        self.assertEqual(plan.order_side, "Buy")
        self.assertEqual(plan.leverage, 20)
        self.assertLessEqual(plan.risk_usdt, D("2.5"))
        self.assertEqual(plan.reason, "PLAN_ONLY_NOT_SUBMITTED")

    def test_short_direction_maps_to_sell_and_valid_stop(self):
        plan = self.make(
            direction="SHORT", entry_price=D("100"),
            stop_loss=D("101"), take_profit=D("98"),
        )
        self.assertTrue(plan.accepted)
        self.assertEqual(plan.order_side, "Sell")

    def test_score_selects_adaptive_high_leverage_tier(self):
        plan = self.make(score=99)
        self.assertEqual(plan.leverage, 80)

    def test_low_score_rejected(self):
        self.assertEqual(self.make(score=74).reason, "SIGNAL_SCORE_TOO_LOW")

    def test_bad_long_stop_rejected(self):
        self.assertEqual(self.make(stop_loss=D("101")).reason, "INVALID_LONG_STOP_OR_TARGET")

    def test_bad_short_stop_rejected(self):
        plan = self.make(direction="SHORT", stop_loss=D("99"), take_profit=D("98"))
        self.assertEqual(plan.reason, "INVALID_SHORT_STOP_OR_TARGET")

    def test_reward_risk_gate(self):
        self.assertEqual(self.make(take_profit=D("101")).reason, "REWARD_RISK_BELOW_MINIMUM_AFTER_COSTS")

    def test_max_positions_gate(self):
        self.assertEqual(self.make(open_positions=10).reason, "MAX_OPEN_POSITIONS_REACHED")

    def test_aggregate_exposure_cap_blocks_additional_entries(self):
        self.assertEqual(
            self.make(total_open_notional=D("2000")).reason,
            "PORTFOLIO_NOTIONAL_LIMIT_REACHED",
        )

    def test_all_in_stop_risk_includes_both_taker_fees_and_exit_slippage(self):
        plan = self.make()
        self.assertTrue(plan.accepted)
        self.assertEqual(plan.price_risk_usdt + plan.cost_reserve_usdt, plan.risk_usdt)
        self.assertLessEqual(plan.risk_usdt, D("2.5"))
        self.assertGreater(plan.cost_reserve_usdt, D("0"))
        self.assertLess(plan.quantity, D("2.5"))

    def test_fee_and_slippage_costs_can_make_reward_risk_insufficient(self):
        plan = self.make(take_profit=D("101.6"))
        self.assertFalse(plan.accepted)
        self.assertEqual(plan.reason, "REWARD_RISK_BELOW_MINIMUM_AFTER_COSTS")

    def test_rejected_reward_risk_plan_exposes_full_cost_diagnostics(self):
        plan = self.make(take_profit=D("101"))
        self.assertFalse(plan.accepted)
        self.assertEqual(plan.reason, "REWARD_RISK_BELOW_MINIMUM_AFTER_COSTS")
        self.assertEqual(plan.gross_reward_per_unit, D("1"))
        self.assertEqual(plan.target_cost_per_unit, D("0.16080"))
        self.assertEqual(plan.net_reward_per_unit, D("0.83920"))
        self.assertEqual(plan.all_in_stop_risk_per_unit, D("1.15920"))
        self.assertEqual(plan.minimum_reward_risk, D("1.5"))
        self.assertEqual(plan.stop_fee_per_unit, D("0.11940"))
        self.assertEqual(plan.stop_slippage_per_unit, D("0.03980"))
        self.assertEqual(plan.target_fee_per_unit, D("0.12060"))
        self.assertEqual(plan.target_slippage_per_unit, D("0.04020"))
        self.assertEqual(plan.reward_risk, D("0.83920") / D("1.15920"))

    def test_accepted_plan_also_exposes_reward_risk_inputs(self):
        plan = self.make()
        self.assertTrue(plan.accepted)
        self.assertEqual(plan.gross_reward_per_unit, D("2"))
        self.assertGreater(plan.net_reward_per_unit, D("0"))
        self.assertGreater(plan.all_in_stop_risk_per_unit, D("1"))
        self.assertGreater(plan.target_cost_per_unit, D("0"))
        self.assertEqual(plan.minimum_reward_risk, D("1.5"))
        self.assertGreater(plan.stop_fee_per_unit, D("0"))
        self.assertGreater(plan.stop_slippage_per_unit, D("0"))
        self.assertGreater(plan.target_fee_per_unit, D("0"))
        self.assertGreater(plan.target_slippage_per_unit, D("0"))

    def test_unsafe_fee_or_slippage_rate_fails_closed(self):
        config = DemoRiskConfig(taker_fee_rate=D("0.02"))
        self.assertEqual(self.make(config=config).reason, "CONFIG_EXCEEDS_HARD_RISK_LIMITS")
        config = DemoRiskConfig(slippage_rate=D("0.02"))
        self.assertEqual(self.make(config=config).reason, "CONFIG_EXCEEDS_HARD_RISK_LIMITS")

    def test_daily_loss_never_gates_demo_entries(self):
        plan = self.make(daily_loss_pct=D("25"))
        self.assertTrue(plan.accepted)
        config = DemoRiskConfig()
        self.assertFalse(hasattr(config, "enforce_daily_loss_stop"))
        self.assertFalse(hasattr(config, "max_daily_loss_pct"))

    def test_drawdown_gate(self):
        self.assertEqual(self.make(drawdown_pct=D("5")).reason, "DRAWDOWN_LIMIT_REACHED")

    def test_contract_risk_tier_notional_cap_is_enforced(self):
        plan = self.make(max_notional_override=D("100"))
        self.assertTrue(plan.accepted)
        self.assertLessEqual(plan.notional, D("100"))

    def test_invalid_contract_risk_tier_notional_cap_fails_closed(self):
        plan = self.make(max_notional_override=D("0"))
        self.assertEqual(plan.reason, "INVALID_CONTRACT_NOTIONAL_CAP")

    def test_quantity_rounds_down_to_step(self):
        plan = self.make(quantity_step=D("0.01"))
        self.assertTrue(plan.accepted)
        self.assertEqual(plan.quantity % D("0.01"), D("0"))

    def test_low_available_balance_caps_margin(self):
        plan = self.make(available_balance=D("10"))
        self.assertTrue(plan.accepted)
        self.assertLessEqual(plan.margin_required, D("10"))

    def test_unsafe_config_cannot_raise_hard_risk_limits(self):
        config = DemoRiskConfig(risk_per_trade=D("0.01"))
        self.assertEqual(self.make(config=config).reason, "CONFIG_EXCEEDS_HARD_RISK_LIMITS")

    def test_leverage_above_one_hundred_is_rejected(self):
        config = DemoRiskConfig(max_leverage=101)
        self.assertEqual(self.make(config=config).reason, "LEVERAGE_CAP_MUST_BE_1_TO_100")

    def test_runner_pins_demo_limits_independently_of_paper_profile(self):
        config = DEMO_RISK_CONFIG
        self.assertEqual(config.risk_per_trade, D("0.0025"))
        self.assertEqual(config.max_leverage, 100)
        self.assertEqual(config.max_notional_equity_fraction, D("0.50"))
        self.assertEqual(config.max_margin_equity_fraction, D("0.20"))
        self.assertEqual(config.minimum_reward_risk, D("1.5"))
        self.assertEqual(config.minimum_score, 75)
        self.assertEqual(config.max_open_positions, 10)
        self.assertEqual(config.max_total_notional_equity_fraction, D("2.0"))
        self.assertFalse(hasattr(config, "enforce_daily_loss_stop"))
        self.assertEqual(config.max_drawdown_pct, D("5"))
        self.assertEqual(config.taker_fee_rate, D("0.0006"))
        self.assertEqual(config.slippage_rate, D("0.0002"))


if __name__ == "__main__":
    unittest.main()
