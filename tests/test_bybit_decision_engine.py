import unittest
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
                timeframe_returns=(), reasons=(),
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

    def test_existing_symbol_exposure_at_or_above_maximum_tier_blocks_entry(self):
        decision = self.decide(existing_symbol_notional=D("1000"))
        self.assertEqual(decision.status, "NO_TRADE")
        self.assertEqual(decision.reason, "RISK_TIER_POSITION_VALUE_EXCEEDED")

    def test_missing_risk_tier_data_fails_closed(self):
        decision = self.decide(risk_limit_tiers=[])
        self.assertEqual(decision.status, "NO_TRADE")
        self.assertEqual(decision.reason, "RISK_TIER_DATA_UNAVAILABLE")


if __name__ == "__main__":
    unittest.main()
