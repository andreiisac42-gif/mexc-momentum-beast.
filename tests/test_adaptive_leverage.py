import unittest
from decimal import Decimal

from mexc_beast.paper.leverage import choose_auto_leverage


D = Decimal


class AdaptiveLeverageTests(unittest.TestCase):
    def choose(self, **overrides):
        values = dict(
            score=100,
            volume_ratio=D("3"),
            imbalance=D("1"),
            spread_bps=D("3"),
            timeframe_returns_pct=(D("0.02"),) * 4,
            available_balance=D("1000"),
            equity=D("1000"),
            requested_cap=D("500"),
            contract_cap=D("500"),
            drawdown_pct=D("0"),
            loss_streak=0,
            timeframe_alignment=4,
            chart_alignment=3,
            flow_aligned=True,
            microprice_edge_bps=D("5"),
            atr_pct=D("0.03"),
        )
        values.update(overrides)
        return choose_auto_leverage(**values)

    def test_500x_requires_exceptional_full_confluence(self):
        result = self.choose()
        self.assertEqual(result.tier, "EXTREME_500")
        self.assertEqual(result.leverage, D("500.00"))

    def test_200x_is_capped_even_when_raw_score_is_higher(self):
        result = self.choose(
            score=96, imbalance=D("0.8"), spread_bps=D("5"),
            timeframe_returns_pct=(D("0.03"),) * 4,
            microprice_edge_bps=D("3"), atr_pct=D("0.08"),
        )
        self.assertEqual(result.tier, "HIGH_200")
        self.assertLessEqual(result.leverage, D("200"))

    def test_100x_requires_clean_market_and_directional_flow(self):
        result = self.choose(
            score=90, volume_ratio=D("2"), imbalance=D("0.4"),
            spread_bps=D("10"), timeframe_returns_pct=(D("0.05"),) * 4,
            microprice_edge_bps=D("2"), atr_pct=D("0.15"),
        )
        self.assertEqual(result.tier, "ACTIVE_100")
        self.assertLessEqual(result.leverage, D("100"))

    def test_loss_streak_caps_leverage_instead_of_increasing_it(self):
        result = self.choose(loss_streak=3)
        self.assertLessEqual(result.leverage, D("5"))
        self.assertLessEqual(result.tier_cap, D("5"))

    def test_missing_chart_confluence_blocks_extreme_tiers(self):
        result = self.choose(chart_alignment=1)
        self.assertNotEqual(result.tier, "EXTREME_500")
        self.assertLessEqual(result.leverage, D("50"))

    def test_wide_spread_and_volatility_reduce_leverage(self):
        result = self.choose(
            spread_bps=D("100"), atr_pct=D("0.8"),
            timeframe_returns_pct=(D("0.5"),) * 4,
        )
        self.assertLess(result.leverage, D("50"))

    def test_minimum_leverage_is_not_allowed_to_override_hard_caps(self):
        result = self.choose(
            contract_cap=D("20"), minimum_leverage=D("50"),
            timeframe_returns_pct=(D("0.01"),) * 4,
        )
        self.assertLess(result.leverage, D("50"))
        self.assertLessEqual(result.leverage, D("20"))

    def test_contract_cap_is_never_exceeded(self):
        result = self.choose(contract_cap=D("20"))
        self.assertLessEqual(result.leverage, D("20"))


if __name__ == "__main__":
    unittest.main()
