import json
import tempfile
import unittest
from pathlib import Path
from decimal import Decimal

from mexc_beast.bybit_directional_history import build_directional_history_report


class DirectionalHistoryAuditTests(unittest.TestCase):
    def _write(self, directory, rows):
        path = Path(directory) / "learning.json"
        path.write_text(json.dumps({"schema_version": 1, "trades": rows}), encoding="utf-8")
        return path

    def test_builds_direction_metrics_without_strategy_attribution(self):
        rows = [
            {"trade_id": "1", "direction": "LONG", "closed_pnl": "2"},
            {"trade_id": "2", "direction": "LONG", "closed_pnl": "-1"},
            {"trade_id": "3", "direction": "SHORT", "closed_pnl": "1"},
            {"trade_id": "4", "direction": "SHORT", "closed_pnl": "-4"},
            {"trade_id": "5", "direction": "SHORT", "closed_pnl": "0"},
        ]
        with tempfile.TemporaryDirectory() as directory:
            report = build_directional_history_report(self._write(directory, rows))

        self.assertEqual(report["source_sample_size"], 5)
        self.assertFalse(report["model_training"])
        self.assertEqual(
            report["strategy_attribution"],
            "UNAVAILABLE_NOT_PRESENT_IN_HISTORICAL_ROWS",
        )
        self.assertEqual(report["directions"]["LONG"]["net_closed_pnl_usdt"], "1")
        self.assertEqual(report["directions"]["LONG"]["profit_factor"], "2.0000")
        self.assertEqual(report["directions"]["SHORT"]["trades"], 3)
        self.assertEqual(report["directions"]["SHORT"]["breakeven"], 1)
        self.assertEqual(report["directions"]["SHORT"]["net_closed_pnl_usdt"], "-3")

    def test_empty_direction_is_reported_as_zero_samples(self):
        with tempfile.TemporaryDirectory() as directory:
            report = build_directional_history_report(
                self._write(directory, [
                    {"trade_id": "1", "direction": "LONG", "closed_pnl": "1"},
                ])
            )
        self.assertEqual(report["directions"]["SHORT"]["trades"], 0)
        self.assertEqual(report["directions"]["SHORT"]["profit_factor"], None)

    def test_duplicate_trade_ids_fail_closed(self):
        rows = [
            {"trade_id": "same", "direction": "LONG", "closed_pnl": "1"},
            {"trade_id": "same", "direction": "SHORT", "closed_pnl": "-1"},
        ]
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(ValueError, "invalid"):
                build_directional_history_report(self._write(directory, rows))

    def test_invalid_direction_or_non_finite_pnl_fail_closed(self):
        for row in (
            {"trade_id": "1", "direction": "BOTH", "closed_pnl": "1"},
            {"trade_id": "1", "direction": "LONG", "closed_pnl": "NaN"},
        ):
            with self.subTest(row=row), tempfile.TemporaryDirectory() as directory:
                with self.assertRaisesRegex(ValueError, "invalid"):
                    build_directional_history_report(self._write(directory, [row]))


if __name__ == "__main__":
    unittest.main()
