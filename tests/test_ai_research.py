import unittest
from types import SimpleNamespace
from decimal import Decimal

from mexc_beast.ai_research import research_market, validate_research_result, build_bybit_research_context
from mexc_beast.strategy_validation import evaluate_walk_forward, compare_candidate_to_baseline


class AIResearchTests(unittest.TestCase):
    def test_research_calls_model_and_returns_non_executable_proposal(self):
        def model(messages, json_mode=False):
            return {"summary": "Mixed trend evidence", "risks": ["Sparse volume"],
                    "proposals": [{"strategy": "BREAKOUT", "reason": "Test volume confirmation",
                                   "parameters": {"minimum_score": 82}}]}
        result = research_market({"symbol": "BTCUSDT"}, model_request=model)
        self.assertFalse(result["execution_authorized"])
        self.assertEqual(result["proposals"][0]["status"], "RESEARCH_ONLY")

    def test_research_rejects_leverage_or_order_parameters(self):
        with self.assertRaisesRegex(ValueError, "unsupported"):
            validate_research_result({"summary": "x", "risks": [],
                "proposals": [{"strategy": "BREAKOUT", "reason": "x",
                               "parameters": {"leverage": 20}}]})

    def test_live_bybit_context_contains_only_public_market_evidence(self):
        signal = SimpleNamespace(direction="LONG", score=88, volume_ratio=Decimal("2.1"),
                                 chart_diagnostics=("REGIME_NAME=TREND_UP",))
        row = SimpleNamespace(
            symbol="BTCUSDT", last_price=Decimal("100"), turnover_24h=Decimal("1000000"),
            spread_bps=Decimal("2"), mark_price=Decimal("100.1"), signal=signal,
            rejection=(), atr_pct=Decimal("1"), regime_confidence=Decimal("0.8"),
            chart_alignment=3,
        )
        context = build_bybit_research_context(
            limit=1, client=object(), scanner=lambda client, limit: (row,),
        )
        self.assertFalse(context["execution_enabled"])
        self.assertEqual(context["source"], "Bybit Demo public market data")
        self.assertEqual(context["markets"][0]["signal"]["score"], 88)

    def test_research_can_propose_a_novel_non_executable_idea(self):
        result = validate_research_result({
            "summary": "Potential new microstructure hypothesis",
            "risks": ["Needs historical order-book replay"],
            "proposals": [{
                "strategy": "RESEARCH_IDEA",
                "idea": "Test volatility compression followed by order-flow expansion",
                "reason": "The supplied market snapshot shows a possible setup",
                "parameters": {},
            }],
        })
        self.assertEqual(result["proposals"][0]["strategy"], "RESEARCH_IDEA")
        self.assertEqual(result["proposals"][0]["status"], "RESEARCH_ONLY")
        self.assertFalse(result["execution_authorized"])

    def test_research_rejects_unknown_strategy(self):
        with self.assertRaises(ValueError):
            validate_research_result({"summary": "x", "risks": [],
                "proposals": [{"strategy": "MARTINGALE", "reason": "x",
                               "parameters": {}}]})


class StrategyValidationTests(unittest.TestCase):
    def report(self, pnl_values, trades=5, dd="2"):
        folds = tuple(SimpleNamespace(net_pnl=Decimal(str(pnl)),
                                      max_drawdown_pct=Decimal(dd),
                                      trades=tuple(range(trades)))
                      for pnl in pnl_values)
        return SimpleNamespace(folds=folds,
                               aggregate_net_pnl=sum((x.net_pnl for x in folds), Decimal("0")))

    def test_walk_forward_requires_minimum_samples_and_consistency(self):
        weak = evaluate_walk_forward(self.report([1, 1, -1], trades=2), minimum_trades=20)
        self.assertFalse(weak["eligible_for_review"])
        strong = evaluate_walk_forward(self.report([1, 1, 1, -0.1], trades=6), minimum_trades=20)
        self.assertTrue(strong["eligible_for_review"])

    def test_candidate_must_beat_baseline_without_worse_drawdown(self):
        baseline = self.report([1, 1, -1, -1], trades=6, dd="4")
        candidate = self.report([2, 2, 1, -0.2], trades=6, dd="3")
        result = compare_candidate_to_baseline(candidate, baseline, minimum_trades=20)
        self.assertTrue(result["eligible_for_review"])
        self.assertFalse(result["automatic_promotion"])


if __name__ == "__main__":
    unittest.main()
