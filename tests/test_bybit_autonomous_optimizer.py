import json
import tempfile
import unittest
from pathlib import Path

from mexc_beast.bybit_autonomous_optimizer import (
    optimize_shadow_strategies,
    strategy_profile_adjustment,
)


FEATURES = {
    "signal_score": 88,
    "regime_confidence": 0.75,
    "volume_ratio": 2.1,
    "spread_bps": 3.0,
    "atr_pct": 0.8,
    "chart_alignment": 3,
}


class AutonomousOptimizerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.shadow = root / "shadow.json"
        self.profile = root / "profile.json"

    def tearDown(self):
        self.temp.cleanup()

    def write_samples(self, returns, *, strategy="BREAKOUT"):
        rows = []
        for index, result in enumerate(returns):
            rows.append({
                "candidate_id": f"{index + 1:064x}",
                "strategy_name": strategy,
                "features": dict(FEATURES, signal_score=70 + (index % 25)),
                "created_at_ms": 1_000_000 + index * 60_000,
                "closed_at_ms": 1_060_000 + index * 60_000,
                "status": "CLOSED",
                "net_return_pct": str(result),
            })
        self.shadow.write_text(
            json.dumps({"schema_version": 1, "candidates": rows}),
            encoding="utf-8",
        )

    def test_positive_walk_forward_edge_promotes_strategy(self):
        self.write_samples([0.20] * 30)
        result = optimize_shadow_strategies(
            self.shadow, self.profile, now_ms=10_000_000, force=True,
        )
        self.assertTrue(result["updated"])
        metrics = result["strategies"][0]
        self.assertEqual(metrics["training_samples"], 20)
        self.assertEqual(metrics["holdout_samples"], 10)
        self.assertEqual(metrics["ranking_adjustment"], 3)
        self.assertEqual(strategy_profile_adjustment(
            "BREAKOUT", path=self.profile, now_ms=10_000_001,
        ), 3)

    def test_negative_walk_forward_edge_penalizes_strategy(self):
        self.write_samples([-0.20] * 30)
        result = optimize_shadow_strategies(
            self.shadow, self.profile, now_ms=10_000_000, force=True,
        )
        self.assertTrue(result["updated"])
        self.assertEqual(result["strategies"][0]["ranking_adjustment"], -3)
        self.assertEqual(strategy_profile_adjustment(
            "BREAKOUT", path=self.profile, now_ms=10_000_001,
        ), -3)

    def test_insufficient_samples_never_promote(self):
        self.write_samples([0.5] * 29)
        result = optimize_shadow_strategies(
            self.shadow, self.profile, now_ms=10_000_000, force=True,
        )
        self.assertFalse(result["updated"])
        self.assertEqual(result["reason"], "INSUFFICIENT_WALK_FORWARD_HISTORY")
        self.assertFalse(self.profile.exists())

    def test_only_closed_shadow_rows_are_used(self):
        self.write_samples([0.2] * 29)
        data = json.loads(self.shadow.read_text(encoding="utf-8"))
        data["candidates"].append({
            "candidate_id": "f" * 64, "strategy_name": "BREAKOUT",
            "features": FEATURES, "closed_at_ms": 9_000_000,
            "net_return_pct": "0.5", "status": "PENDING",
        })
        self.shadow.write_text(json.dumps(data), encoding="utf-8")
        result = optimize_shadow_strategies(
            self.shadow, self.profile, now_ms=10_000_000, force=True,
        )
        self.assertFalse(result["updated"])

    def test_holdout_is_chronological_and_not_used_for_training(self):
        self.write_samples([0.2] * 20 + [-0.2] * 10)
        result = optimize_shadow_strategies(
            self.shadow, self.profile, now_ms=10_000_000, force=True,
        )
        self.assertTrue(result["updated"])
        metrics = result["strategies"][0]
        self.assertEqual(metrics["training_samples"], 20)
        self.assertEqual(metrics["holdout_samples"], 10)
        self.assertEqual(metrics["ranking_adjustment"], -3)

    def test_expired_profile_is_neutral(self):
        self.write_samples([0.2] * 30)
        optimize_shadow_strategies(
            self.shadow, self.profile, now_ms=10_000_000, force=True,
        )
        self.assertEqual(strategy_profile_adjustment(
            "BREAKOUT", path=self.profile,
            now_ms=10_000_000 + 7 * 24 * 60 * 60 * 1000 + 1,
        ), 0)

    def test_corrupt_shadow_journal_is_not_overwritten(self):
        self.shadow.write_text("{broken", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "corrupt shadow journal"):
            optimize_shadow_strategies(
                self.shadow, self.profile, now_ms=10_000_000, force=True,
            )
        self.assertEqual(self.shadow.read_text(encoding="utf-8"), "{broken")

    def test_corrupt_profile_is_neutral(self):
        self.profile.write_text("{broken", encoding="utf-8")
        self.assertEqual(strategy_profile_adjustment(
            "BREAKOUT", path=self.profile, now_ms=10_000_000,
        ), 0)


if __name__ == "__main__":
    unittest.main()
