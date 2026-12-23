import tempfile
import unittest
from pathlib import Path

from mexc_beast.bybit_strategy_learning import (
    build_strategy_learning_report,
    record_verified_strategy_outcome,
)


class StrategyLearningReportTests(unittest.TestCase):
    def test_report_counts_only_verified_strategy_samples(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "model.json"
            features = {
                "signal_score": 90, "regime_confidence": 0.6,
                "volume_ratio": 2, "spread_bps": 3,
                "atr_pct": 1, "chart_alignment": 2,
            }
            record_verified_strategy_outcome(
                path, trade_id="win-1", strategy_name="BREAKOUT",
                features=features, closed_pnl="2", entry_notional="100",
            )
            record_verified_strategy_outcome(
                path, trade_id="loss-1", strategy_name="BREAKOUT",
                features=features, closed_pnl="-1", entry_notional="100",
            )

            report = build_strategy_learning_report(path)

        self.assertEqual(report["sample_size"], 2)
        self.assertEqual(len(report["strategies"]), 1)
        self.assertEqual(report["strategies"][0]["strategy"], "BREAKOUT")
        self.assertEqual(report["strategies"][0]["samples"], 2)
        self.assertEqual(report["strategies"][0]["wins"], 1)
        self.assertEqual(report["strategies"][0]["losses"], 1)
        self.assertEqual(report["strategies"][0]["breakeven"], 0)
        self.assertEqual(report["strategies"][0]["win_rate_pct"], 50.0)

    def test_missing_model_is_a_clean_empty_report(self):
        with tempfile.TemporaryDirectory() as directory:
            report = build_strategy_learning_report(Path(directory) / "missing.json")

        self.assertEqual(report, {
            "sample_size": 0, "strategies": [],
            "regime_sample_size": 0, "regimes": [],
            "direction_sample_size": 0, "directions": [],
            "direction_regime_sample_size": 0, "direction_regimes": [],
        })


    def test_report_separates_strategy_performance_by_market_regime(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "model.json"
            for index, (regime, pnl) in enumerate((
                ("TREND_UP", "2"), ("TREND_UP", "1"),
                ("TREND_UP", "-1"), ("RANGE", "-2"),
            )):
                features = {
                    "signal_score": 90, "regime_confidence": 0.7,
                    "volume_ratio": 2, "spread_bps": 3,
                    "atr_pct": 1, "chart_alignment": 2,
                    "regime_name": regime,
                }
                record_verified_strategy_outcome(
                    path, trade_id=f"regime-{index}", strategy_name="BREAKOUT",
                    features=features, closed_pnl=pnl, entry_notional="100",
                )
            report = build_strategy_learning_report(path)

        self.assertEqual(report["regime_sample_size"], 4)
        by_regime = {item["regime"]: item for item in report["regimes"]}
        self.assertEqual(by_regime["TREND_UP"]["samples"], 3)
        self.assertEqual(by_regime["TREND_UP"]["wins"], 2)
        self.assertEqual(by_regime["TREND_UP"]["losses"], 1)
        self.assertEqual(by_regime["TREND_UP"]["win_rate_pct"], 66.67)
        self.assertEqual(by_regime["RANGE"]["samples"], 1)
        self.assertEqual(by_regime["RANGE"]["losses"], 1)


if __name__ == "__main__":
    unittest.main()
