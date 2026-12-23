import unittest
from unittest.mock import patch
from decimal import Decimal as D
from types import SimpleNamespace

from mexc_beast.bybit_decision_engine import build_bybit_decision
from mexc_beast.exchange.bybit_public import BybitInstrument


class BybitDecisionRiskTierTests(unittest.TestCase):
    def setUp(self):
        self.instrument = BybitInstrument(
            symbol="BTCUSDT", base_coin="BTC", quote_coin="USDT",
            tick_size=D("0.1"), qty_step=D("0.001"),
            min_qty=D("0.001"), min_notional=D("5"),
            max_leverage=D("100"),
        )
        self.row = SimpleNamespace(
            symbol="BTCUSDT", last_price=D("100"),
            spread_bps=D("2"), atr_pct=D("1"),
            regime_confidence=D("1"), chart_alignment=3,
            signal=SimpleNamespace(
                symbol="BTCUSDT", direction="LONG", score=99,
                timeframe_returns=(), reasons=(), volume_ratio=D("2.0"),
                chart_diagnostics=(),
            ),
            rejection=(),
        )

    def decide(self, **kwargs):
        args = dict(
            equity=D("1000"), available_balance=D("1000"),
            open_positions=0, risk_limit_tiers=[
                {"symbol": "BTCUSDT", "risk_limit_value": D("100"),
                 "max_leverage": D("20")},
                {"symbol": "BTCUSDT", "risk_limit_value": D("1000"),
                 "max_leverage": D("8")},
            ],
        )
        args.update(kwargs)
        return build_bybit_decision(self.row, self.instrument, **args)

    def test_selected_risk_tier_caps_adaptive_leverage(self):
        decision = self.decide()
        self.assertEqual(decision.status, "PLAN_READY")
        self.assertEqual(decision.plan.leverage, 8)
        self.assertLessEqual(decision.plan.notional, D("1000"))

    def test_existing_symbol_exposure_reduces_candidate_to_remaining_tier_capacity(self):
        decision = self.decide(existing_symbol_notional=D("950"))
        self.assertEqual(decision.status, "PLAN_READY")
        self.assertLessEqual(decision.plan.notional, D("50"))
        self.assertEqual(decision.plan.leverage, 8)

    def test_explicit_demo_notional_cap_is_enforced(self):
        decision = self.decide(max_notional_override=D("50"))
        self.assertEqual(decision.status, "PLAN_READY")
        self.assertLessEqual(decision.plan.notional, D("50"))

    def test_existing_symbol_exposure_at_or_above_maximum_tier_blocks_entry(self):
        decision = self.decide(existing_symbol_notional=D("1000"))
        self.assertEqual(decision.status, "NO_TRADE")
        self.assertEqual(decision.reason, "RISK_TIER_POSITION_VALUE_EXCEEDED")

    def test_high_volatility_regime_blocks_entry_even_when_minute_atr_is_low(self):
        self.row.signal.chart_diagnostics = (
            "REGIME_NAME=HIGH_VOLATILITY",
            "REGIME_BIAS=LONG",
            "REGIME_CONFIDENCE=0.60",
            "REGIME_ATR_PCT=14.174",
            "BREAKOUT_DOWN",
        )
        decision = self.decide()
        self.assertEqual(decision.status, "NO_TRADE")
        self.assertEqual(
            decision.reason, "HIGHER_TIMEFRAME_VOLATILITY_TOO_HIGH"
        )

    def test_high_regime_atr_blocks_entry_even_if_regime_name_is_transition(self):
        self.row.signal.chart_diagnostics = (
            "REGIME_NAME=TRANSITION",
            "REGIME_BIAS=SHORT",
            "REGIME_CONFIDENCE=0.80",
            "REGIME_ATR_PCT=2.500",
        )
        decision = self.decide()
        self.assertEqual(decision.status, "NO_TRADE")
        self.assertEqual(
            decision.reason, "HIGHER_TIMEFRAME_VOLATILITY_TOO_HIGH"
        )

    def test_opposing_regime_blocks_without_directional_breakout(self):
        self.row.signal.chart_diagnostics = (
            "REGIME_NAME=TREND_DOWN",
            "REGIME_BIAS=SHORT",
            "REGIME_CONFIDENCE=0.70",
        )
        decision = self.decide()
        self.assertEqual(decision.status, "NO_TRADE")
        self.assertEqual(
            decision.reason, "HIGHER_TIMEFRAME_REGIME_OPPOSES_SIGNAL"
        )

    def test_opposing_regime_allows_confirmed_directional_breakout(self):
        self.row.signal.chart_diagnostics = (
            "REGIME_NAME=TREND_DOWN",
            "REGIME_BIAS=SHORT",
            "REGIME_CONFIDENCE=0.60",
            "BREAKOUT_UP", "EMA9_ABOVE_EMA21", "MACD_BULLISH",
            "PRICE_ABOVE_VWAP",
        )
        decision = self.decide()
        self.assertEqual(decision.status, "PLAN_READY")

    def test_cost_adjusted_target_expands_to_clear_net_reward_risk(self):
        self.row.atr_pct = D("0.20")
        decision = self.decide()
        self.assertEqual(decision.status, "PLAN_READY")
        plan = decision.plan
        self.assertGreater(abs(plan.take_profit - plan.entry_price),
                           abs(plan.entry_price - plan.stop_loss) * D("1.8"))
        self.assertLessEqual(
            abs(plan.take_profit - plan.entry_price),
            abs(plan.entry_price - plan.stop_loss) * D("4.0"),
        )
        self.assertGreaterEqual(plan.reward_risk, D("1.5"))

    def test_cost_adjusted_target_is_capped_and_low_atr_signal_stays_rejected(self):
        self.row.atr_pct = D("0.05")
        decision = self.decide()
        self.assertEqual(decision.status, "NO_TRADE")
        self.assertEqual(
            decision.reason, "REWARD_RISK_BELOW_MINIMUM_AFTER_COSTS"
        )
        plan = decision.plan
        self.assertIsNotNone(plan)
        self.assertLessEqual(
            abs(plan.take_profit - plan.entry_price),
            abs(plan.entry_price - plan.stop_loss) * D("4.0") + self.instrument.tick_size,
        )
        self.assertLess(plan.reward_risk, D("1.5"))

    def test_cost_adjusted_target_handles_short_direction(self):
        self.row.signal.direction = "SHORT"
        self.row.atr_pct = D("0.20")
        decision = self.decide()
        self.assertEqual(decision.status, "PLAN_READY")
        self.assertLess(decision.plan.take_profit, decision.plan.entry_price)
        self.assertGreaterEqual(decision.plan.reward_risk, D("1.5"))

    def test_strategy_router_selects_breakout_and_uses_strategy_specific_distances(self):
        self.row.signal.chart_diagnostics = (
            "REGIME_NAME=TRANSITION", "REGIME_BIAS=NEUTRAL",
            "REGIME_CONFIDENCE=0.40", "BREAKOUT_UP",
            "EMA9_ABOVE_EMA21", "MACD_BULLISH",
        )
        self.row.signal.volume_ratio = D("2.5")
        # This test verifies deterministic breakout scoring and stop distance.
        # Keep persisted online/shadow/optimizer models out of the fixture: real
        # Demo learning state must not make a unit test depend on prior trading.
        neutral_model = {
            "probability": 0.5, "samples": 0, "adjustment": 0,
            "reward_adjustment": 0, "average_normalized_reward": 0.0,
            "reward_samples": 0,
        }
        with (
            patch("mexc_beast.bybit_strategy_engine.predict_strategy_probability",
                  return_value=neutral_model),
            patch("mexc_beast.bybit_strategy_engine.strategy_profile_adjustment",
                  return_value=0),
            patch("mexc_beast.bybit_strategy_engine.evolved_strategy_adjustment",
                  return_value=(0, None)),
        ):
            decision = self.decide()
        self.assertEqual(decision.status, "PLAN_READY")
        self.assertEqual(decision.strategy_name, "BREAKOUT")
        self.assertGreaterEqual(decision.strategy_score, 75)
        stop_distance_pct = (
            abs(decision.plan.entry_price - decision.plan.stop_loss)
            / decision.plan.entry_price * D("100")
        )
        self.assertEqual(stop_distance_pct, D("1.8"))

    def test_missing_risk_tier_data_fails_closed(self):
        decision = self.decide(risk_limit_tiers=[])
        self.assertEqual(decision.status, "NO_TRADE")
        self.assertEqual(decision.reason, "RISK_TIER_DATA_UNAVAILABLE")


    def test_overbought_context_is_not_a_universal_demo_entry_veto(self):
        self.row.signal.chart_diagnostics = (
            "REGIME_NAME=TRANSITION", "REGIME_BIAS=SHORT",
            "REGIME_CONFIDENCE=0.58", "BREAKOUT_UP",
            "RSI14=88.0", "STOCH14=93.6",
        )
        decision = self.decide()
        self.assertEqual(decision.status, "PLAN_READY")

    def test_oversold_context_is_not_a_universal_demo_entry_veto(self):
        self.row.signal.direction = "SHORT"
        self.row.signal.chart_diagnostics = (
            "REGIME_NAME=TRANSITION", "REGIME_BIAS=SHORT",
            "REGIME_CONFIDENCE=0.58",
            "RSI14=25.2", "STOCH14=22.1",
        )
        decision = self.decide()
        self.assertEqual(decision.status, "PLAN_READY")

    def test_normal_indicator_values_do_not_block_directional_entry(self):
        self.row.signal.chart_diagnostics = (
            "REGIME_NAME=TREND_UP", "REGIME_BIAS=LONG",
            "REGIME_CONFIDENCE=0.80",
            "RSI14=62.0", "STOCH14=68.0",
        )
        decision = self.decide()
        self.assertEqual(decision.status, "PLAN_READY")



if __name__ == "__main__":
    unittest.main()
