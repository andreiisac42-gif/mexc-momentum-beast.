import unittest
from types import SimpleNamespace
from decimal import Decimal

from mexc_beast.ai_research import research_market, validate_research_result
from mexc_beast.strategy_validation import evaluate_walk_forward, compare_candidate_to_baseline


class AIResearchTests(unittest.TestCase):
    def test_research_calls_model_and_returns_non_executable_proposal(self):
        def model(messages, json_mode=False):
            self.assertTrue(json_mode)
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
