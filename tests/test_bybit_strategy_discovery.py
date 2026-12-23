import json
import tempfile
import unittest
from pathlib import Path

from mexc_beast.bybit_strategy_discovery import (
    discover_strategies, evolved_strategy_adjustment, _genomes, _matches,
)


FEATURES = {
    "signal_score": 88, "regime_confidence": 0.72,
    "volume_ratio": 1.8, "spread_bps": 4.0,
    "atr_pct": 0.8, "chart_alignment": 3,
    "regime_name": "TREND_UP", "rsi_directional": 68,
    "stoch_directional": 72, "indicator_alignment": 0.8,
    "breakout_in_direction": 1, "regime_aligned": 1,
    "ema_aligned": 1, "macd_aligned": 1, "vwap_aligned": 1,
    "dmi_aligned": 1, "obv_aligned": 1,
}


class StrategyDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.shadow = root / "shadow.json"
        self.profile = root / "profile.json"

    def tearDown(self):
        self.temp.cleanup()

    def write_rows(self, *, count=60, outcome=0.2):
        rows = []
        for index in range(count):
            rows.append({
                "candidate_id": f"{index + 1:064x}",
                "strategy_name": "BREAKOUT",
                "features": dict(FEATURES),
                "closed_at_ms": 1_000_000 + index * 60_000,
                "status": "CLOSED",
                "net_return_pct": str(outcome),
            })
        self.shadow.write_text(
            json.dumps({"schema_version": 1, "candidates": rows}),
            encoding="utf-8",
        )

    def test_discovers_and_activates_positive_holdout_variant(self):
        self.write_rows()
        result = discover_strategies(
            self.shadow, self.profile, now_ms=10_000_000, force=True,
        )
        self.assertTrue(result["updated"])
        self.assertEqual(result["reason"], "HOLDOUT_VALIDATED_VARIANTS")
        self.assertTrue(result["families"])
        adjustment, variant = evolved_strategy_adjustment(
            "BREAKOUT", FEATURES, path=self.profile, now_ms=10_000_001,
        )
        self.assertEqual(adjustment, 5)
        self.assertEqual(variant, "BREAKOUT_BASE")

    def test_generator_includes_new_indicator_rule_families(self):
        families = {item["rule_family"] for item in _genomes()}
        self.assertIn("RSI_MOMENTUM_55", families)
        self.assertIn("STOCH_MOMENTUM_60", families)
        self.assertIn("BREAKOUT_AND_CONFLUENCE", families)
        self.assertIn("REGIME_AND_CONFLUENCE", families)

    def test_indicator_recipe_matches_only_when_its_conditions_hold(self):
        genome = {
            "min_signal_score": 70, "min_volume_ratio": 1.0,
            "max_spread_bps": 10, "min_chart_alignment": 2,
            "rule_family": "RSI_AND_CONFLUENCE",
            "min_rsi_directional": 60, "min_indicator_alignment": 0.6,
        }
        self.assertTrue(_matches(FEATURES, genome))
        weaker = dict(FEATURES, rsi_directional=52)
        self.assertFalse(_matches(weaker, genome))

    def test_insufficient_history_does_not_create_profile(self):
        self.write_rows(count=39)
        result = discover_strategies(
            self.shadow, self.profile, now_ms=10_000_000, force=True,
        )
        self.assertFalse(result["updated"])
        self.assertFalse(self.profile.exists())

    def test_non_profitable_variants_are_not_promoted(self):
        self.write_rows(outcome=-0.2)
        result = discover_strategies(
            self.shadow, self.profile, now_ms=10_000_000, force=True,
        )
        self.assertFalse(result["updated"])
        self.assertFalse(self.profile.exists())

    def test_pending_rows_are_not_used(self):
        self.write_rows(count=39)
        data = json.loads(self.shadow.read_text(encoding="utf-8"))
        row = dict(data["candidates"][0])
        row["candidate_id"] = "f" * 64
        row["status"] = "PENDING"
        row["closed_at_ms"] = 9_000_000
        data["candidates"].append(row)
        self.shadow.write_text(json.dumps(data), encoding="utf-8")
        result = discover_strategies(
            self.shadow, self.profile, now_ms=10_000_000, force=True,
        )
        self.assertFalse(result["updated"])

    def test_corrupt_journal_is_not_overwritten(self):
        self.shadow.write_text("{broken", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "corrupt shadow journal"):
            discover_strategies(
                self.shadow, self.profile, now_ms=10_000_000, force=True,
            )
        self.assertEqual(self.shadow.read_text(encoding="utf-8"), "{broken")

    def test_expired_profile_is_neutral(self):
        self.write_rows()
        discover_strategies(
            self.shadow, self.profile, now_ms=10_000_000, force=True,
        )
        adjustment, variant = evolved_strategy_adjustment(
            "BREAKOUT", FEATURES, path=self.profile,
            now_ms=10_000_000 + 8 * 24 * 60 * 60 * 1000,
        )
        self.assertEqual(adjustment, 0)
        self.assertIsNone(variant)


if __name__ == "__main__":
    unittest.main()
