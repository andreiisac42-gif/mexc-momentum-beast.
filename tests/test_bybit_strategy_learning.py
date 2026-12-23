import tempfile
import unittest
from pathlib import Path

from mexc_beast.bybit_strategy_learning import (
    build_strategy_learning_report,
    predict_strategy_probability,
    record_shadow_strategy_outcome,
    record_verified_strategy_outcome,
    verified_trade_id,
)


FEATURES = {
    "signal_score": 88,
    "regime_confidence": 0.75,
    "volume_ratio": 2.1,
    "spread_bps": 3.0,
    "atr_pct": 0.8,
    "chart_alignment": 3,
}


class OnlineStrategyLearningTests(unittest.TestCase):
    def test_untrained_model_is_neutral(self):
        with tempfile.TemporaryDirectory() as directory:
            result = predict_strategy_probability(
                Path(directory) / "model.json",
                strategy_name="BREAKOUT", features=FEATURES,
            )
            self.assertEqual(result["probability"], 0.5)
            self.assertEqual(result["samples"], 0)
            self.assertEqual(result["adjustment"], 0)
            self.assertEqual(result["reward_adjustment"], 0)

    def test_verified_outcomes_update_strategy_model_and_bound_adjustment(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "model.json"
            for index, pnl in enumerate(("0.8", "0.4", "0.3", "-0.1", "0.5")):
                record_verified_strategy_outcome(
                    path, trade_id=f"trade-{index}", strategy_name="BREAKOUT",
                    features=FEATURES, closed_pnl=pnl, entry_notional="100",
                )
            result = predict_strategy_probability(
                path, strategy_name="BREAKOUT", features=FEATURES,
            )
            self.assertEqual(result["samples"], 5)
            self.assertGreaterEqual(result["adjustment"], -8)
            self.assertLessEqual(result["adjustment"], 8)
            self.assertGreater(result["probability"], 0.5)

    def test_reward_adjustment_penalizes_large_losses_despite_positive_win_rate(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "model.json"
            outcomes = (("1.0",) * 8) + (("-5.0",) * 2)
            for index, pnl in enumerate(outcomes):
                record_verified_strategy_outcome(
                    path, trade_id=f"payoff-{index}", strategy_name="TREND_FOLLOWING",
                    features=FEATURES, closed_pnl=pnl, entry_notional="100",
                )
            result = predict_strategy_probability(
                path, strategy_name="TREND_FOLLOWING", features=FEATURES,
            )
            self.assertGreater(result["probability"], 0.5)
            self.assertLess(result["average_normalized_reward"], 0.0)
            self.assertLess(result["reward_adjustment"], 0)
            self.assertEqual(result["reward_samples"], 10)

    def test_reward_adjustment_requires_ten_verified_samples(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "model.json"
            for index in range(9):
                record_verified_strategy_outcome(
                    path, trade_id=f"small-{index}", strategy_name="BREAKOUT",
                    features=FEATURES, closed_pnl="-2", entry_notional="100",
                )
            result = predict_strategy_probability(
                path, strategy_name="BREAKOUT", features=FEATURES,
            )
            self.assertEqual(result["reward_adjustment"], 0)
            self.assertEqual(result["reward_samples"], 9)

    def test_long_and_short_models_are_independent(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "model.json"
            for index in range(12):
                record_verified_strategy_outcome(
                    path, trade_id=f"long-{index}", strategy_name="TREND_FOLLOWING",
                    features=dict(FEATURES, direction="LONG"),
                    closed_pnl="-2", entry_notional="100",
                )
                record_verified_strategy_outcome(
                    path, trade_id=f"short-{index}", strategy_name="TREND_FOLLOWING",
                    features=dict(FEATURES, direction="SHORT"),
                    closed_pnl="1", entry_notional="100",
                )
            long = predict_strategy_probability(
                path, strategy_name="TREND_FOLLOWING",
                features=dict(FEATURES, direction="LONG"),
            )
            short = predict_strategy_probability(
                path, strategy_name="TREND_FOLLOWING",
                features=dict(FEATURES, direction="SHORT"),
            )
            self.assertEqual(long["direction"], "LONG")
            self.assertEqual(short["direction"], "SHORT")
            self.assertLess(long["reward_adjustment"], 0)
            self.assertGreater(short["reward_adjustment"], 0)
            self.assertLess(long["probability"], 0.5)
            self.assertGreater(short["probability"], 0.5)

    def test_directional_model_keys_survive_reload_and_prediction(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "model.json"
            for index in range(12):
                record_verified_strategy_outcome(
                    path, trade_id=f"directional-{index}",
                    strategy_name="TREND_FOLLOWING",
                    features=dict(FEATURES, direction="LONG", regime_name="TRANSITION"),
                    closed_pnl="-1", entry_notional="100",
                )
            # A second write and prediction both reload persisted directional keys.
            record_verified_strategy_outcome(
                path, trade_id="directional-next",
                strategy_name="TREND_FOLLOWING",
                features=dict(FEATURES, direction="SHORT", regime_name="RANGE"),
                closed_pnl="1", entry_notional="100",
            )
            long = predict_strategy_probability(
                path, strategy_name="TREND_FOLLOWING",
                features=dict(FEATURES, direction="LONG", regime_name="TRANSITION"),
            )
            short = predict_strategy_probability(
                path, strategy_name="TREND_FOLLOWING",
                features=dict(FEATURES, direction="SHORT", regime_name="RANGE"),
            )
            self.assertEqual(long["scope"], "DIRECTION_REGIME")
            self.assertEqual(long["samples"], 12)
            self.assertEqual(short["scope"], "GLOBAL")
            self.assertEqual(short["samples"], 13)

    def test_report_separates_aggregate_direction_and_direction_regime(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "model.json"
            for index in range(4):
                record_verified_strategy_outcome(
                    path, trade_id=f"report-{index}",
                    strategy_name="BREAKOUT",
                    features=dict(FEATURES, direction="SHORT", regime_name="TREND_DOWN"),
                    closed_pnl="-1", entry_notional="100",
                )
            report = build_strategy_learning_report(path)
            self.assertEqual(report["sample_size"], 4)
            self.assertEqual(report["direction_sample_size"], 4)
            self.assertEqual(report["direction_regime_sample_size"], 4)
            self.assertEqual(report["directions"][0]["direction"], "SHORT")
            self.assertEqual(report["direction_regimes"][0]["regime"], "TREND_DOWN")
            self.assertEqual(report["direction_regimes"][0]["strategy"], "BREAKOUT")

    def test_shadow_outcomes_train_an_independent_model(self):
        with tempfile.TemporaryDirectory() as directory:
            verified_path = Path(directory) / "verified.json"
            shadow_path = Path(directory) / "shadow.json"
            for index, result in enumerate((1.2, -0.8, 0.7, 1.0, 0.4, -0.2,
                                            0.8, 0.6, 0.3, 0.5)):
                record_shadow_strategy_outcome(
                    shadow_path, candidate_id=f"{index:064x}",
                    strategy_name="BREAKOUT", features=FEATURES,
                    net_return_pct=result,
                )
            shadow = predict_strategy_probability(
                shadow_path, strategy_name="BREAKOUT", features=FEATURES,
            )
            verified = predict_strategy_probability(
                verified_path, strategy_name="BREAKOUT", features=FEATURES,
            )
            self.assertEqual(shadow["samples"], 10)
            self.assertEqual(verified["samples"], 0)
            self.assertEqual(verified["adjustment"], 0)

    def test_breakeven_is_counted_but_does_not_train_as_a_loss(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "model.json"
            record_verified_strategy_outcome(
                path, trade_id="win", strategy_name="BREAKOUT",
                features=FEATURES, closed_pnl="1", entry_notional="100",
            )
            before = __import__("json").loads(path.read_text(encoding="utf-8"))
            result = record_verified_strategy_outcome(
                path, trade_id="flat", strategy_name="BREAKOUT",
                features=FEATURES, closed_pnl="0", entry_notional="100",
            )
            after = __import__("json").loads(path.read_text(encoding="utf-8"))
            self.assertTrue(result["recorded"])
            self.assertEqual(after["models"]["BREAKOUT"]["weights"],
                             before["models"]["BREAKOUT"]["weights"])
            self.assertEqual(after["models"]["BREAKOUT"]["samples"], 2)
            self.assertEqual(after["models"]["BREAKOUT"]["wins"], 1)
            self.assertEqual(after["models"]["BREAKOUT"]["breakeven"], 1)

    def test_regime_models_are_trained_and_used_after_three_verified_samples(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "model.json"
            features = dict(FEATURES, regime_name="TREND_UP")
            for index, pnl in enumerate(("-1", "-1", "-1")):
                record_verified_strategy_outcome(
                    path, trade_id=f"trend-loss-{index}", strategy_name="BREAKOUT",
                    features=features, closed_pnl=pnl, entry_notional="100",
                )
            trained = predict_strategy_probability(
                path, strategy_name="BREAKOUT", features=features,
            )
            other_regime = predict_strategy_probability(
                path, strategy_name="BREAKOUT",
                features=dict(FEATURES, regime_name="RANGE"),
            )
            self.assertEqual(trained["scope"], "REGIME")
            self.assertEqual(trained["samples"], 3)
            self.assertEqual(other_regime["scope"], "GLOBAL")
            self.assertEqual(other_regime["samples"], 3)
            self.assertLess(trained["probability"], 0.5)

    def test_duplicate_verified_close_is_not_trained_twice(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "model.json"
            args = dict(
                trade_id="close-1", strategy_name="TREND_FOLLOWING",
                features=FEATURES, closed_pnl="-1", entry_notional="100",
            )
            first = record_verified_strategy_outcome(path, **args)
            second = record_verified_strategy_outcome(path, **args)
            self.assertTrue(first["recorded"])
            self.assertTrue(second["duplicate"])
            self.assertEqual(second["samples"], 1)

    def test_invalid_features_and_unknown_strategy_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "model.json"
            with self.assertRaises(ValueError):
                record_verified_strategy_outcome(
                    path, trade_id="x", strategy_name="UNKNOWN",
                    features=FEATURES, closed_pnl="1", entry_notional="100",
                )
            invalid = dict(FEATURES, spread_bps=float("nan"))
            with self.assertRaises(ValueError):
                predict_strategy_probability(
                    path, strategy_name="BREAKOUT", features=invalid,
                )

    def test_corrupt_model_fails_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "model.json"
            path.write_text("{broken", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "corrupt"):
                predict_strategy_probability(
                    path, strategy_name="BREAKOUT", features=FEATURES,
                )

    def test_invalid_performance_counters_fail_closed_during_prediction(self):
        malformed_models = (
            {"samples": 3, "wins": -1, "net_reward": 0.0},
            {"samples": 2, "wins": 3, "net_reward": 0.0},
            {"samples": True, "wins": 1, "net_reward": 0.0},
            {"samples": 3, "wins": 1, "net_reward": float("nan")},
            {"samples": 3, "wins": 1, "net_reward": "0.5"},
        )
        for counters in malformed_models:
            with self.subTest(counters=counters), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "model.json"
                model = {
                    "weights": [0.0] * 7,
                    **counters,
                }
                path.write_text(
                    __import__("json").dumps({
                        "schema_version": 1,
                        "models": {"BREAKOUT": model},
                        "seen_trade_ids": [],
                    }),
                    encoding="utf-8",
                )
                with self.assertRaisesRegex(ValueError, "corrupt"):
                    predict_strategy_probability(
                        path, strategy_name="BREAKOUT", features=FEATURES,
                    )

    def test_duplicate_or_oversized_seen_trade_ids_fail_closed(self):
        for seen in (["same", "same"], ["x" * 201]):
            with self.subTest(seen=seen), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "model.json"
                path.write_text(
                    __import__("json").dumps({
                        "schema_version": 1, "models": {}, "seen_trade_ids": seen,
                    }),
                    encoding="utf-8",
                )
                with self.assertRaisesRegex(ValueError, "corrupt"):
                    predict_strategy_probability(
                        path, strategy_name="BREAKOUT", features=FEATURES,
                    )

    def test_close_id_is_stable_and_symbol_scoped(self):
        self.assertEqual(verified_trade_id("order-1", "BTCUSDT"),
                         verified_trade_id("order-1", "BTCUSDT"))
        self.assertNotEqual(verified_trade_id("order-1", "BTCUSDT"),
                            verified_trade_id("order-1", "ETHUSDT"))


if __name__ == "__main__":
    unittest.main()
