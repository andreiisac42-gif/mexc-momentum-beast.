import json
import tempfile
import unittest
from pathlib import Path

from mexc_beast.bybit_demo_shadow_learning import (
    MAX_AGE_MS, pending_shadow_symbols, record_shadow_candidate,
    resolve_shadow_candidates,
)


class ShadowLearningTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "shadow.json"

    def tearDown(self):
        self.temp.cleanup()

    def add(self, **overrides):
        values = {
            "symbol": "BTCUSDT", "direction": "LONG",
            "strategy_name": "TREND_FOLLOWING",
            "entry_price": "100", "stop_loss": "98",
            "take_profit": "104", "created_at_ms": 1_000_000,
            "rejection_reason": "PORTFOLIO_LIMIT",
            "features": {"signal_score": 88.0},
        }
        values.update(overrides)
        return record_shadow_candidate(self.path, **values)

    @staticmethod
    def candle(stamp, high, low, close):
        return {
            "timestamp_ms": stamp, "high": str(high),
            "low": str(low), "close": str(close),
        }

    def rows(self):
        return json.loads(self.path.read_text(encoding="utf-8"))["candidates"]

    def test_categorical_context_is_preserved_as_text(self):
        self.add(features={
            "signal_score": 88.0,
            "regime_confidence": 0.8,
            "regime_name": "TRANSITION",
            "direction": "LONG",
        })
        features = self.rows()[0]["features"]
        self.assertEqual(features["regime_name"], "TRANSITION")
        self.assertEqual(features["direction"], "LONG")
        self.assertEqual(features["signal_score"], 88.0)

    def test_invalid_categorical_context_is_rejected(self):
        with self.assertRaises(ValueError):
            self.add(features={"regime_name": "not-a-regime"})

    def test_candidate_is_durable_and_idempotent(self):
        first = self.add()
        second = self.add()
        self.assertTrue(first["recorded"])
        self.assertTrue(second["duplicate"])
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(self.rows()[0]["status"], "PENDING")

    def test_stop_wins_when_stop_and_target_touch_same_candle(self):
        self.add()
        result = resolve_shadow_candidates(
            self.path, symbol="BTCUSDT",
            candles=[self.candle(1_060_000, 105, 97, 101)],
            now_ms=1_120_000,
        )
        self.assertEqual(result["resolved"], 1)
        row = self.rows()[0]
        self.assertEqual(row["exit_reason"], "STOP_LOSS")
        self.assertLess(float(row["net_return_pct"]), 0)

    def test_target_outcome_is_net_of_two_sided_costs(self):
        self.add()
        result = resolve_shadow_candidates(
            self.path, symbol="BTCUSDT",
            candles=[self.candle(1_060_000, 105, 99, 104)],
            now_ms=1_120_000,
        )
        self.assertEqual(result["resolved"], 1)
        row = self.rows()[0]
        self.assertEqual(row["exit_reason"], "TAKE_PROFIT")
        self.assertGreater(float(row["net_return_pct"]), 0)

    def test_timeout_uses_last_close_after_expiry(self):
        self.add()
        result = resolve_shadow_candidates(
            self.path, symbol="BTCUSDT",
            candles=[self.candle(1_000_000 + MAX_AGE_MS, 102, 99, 101)],
            now_ms=1_000_000 + MAX_AGE_MS + 60_000,
        )
        self.assertEqual(result["resolved"], 1)
        self.assertEqual(self.rows()[0]["exit_reason"], "TIMEOUT")

    def test_candles_before_candidate_do_not_resolve_it(self):
        self.add()
        result = resolve_shadow_candidates(
            self.path, symbol="BTCUSDT",
            candles=[self.candle(999_000, 105, 97, 101)],
            now_ms=1_120_000,
        )
        self.assertEqual(result["resolved"], 0)
        self.assertEqual(self.rows()[0]["status"], "PENDING")

    def test_timeout_waits_for_a_closed_candle_at_or_after_expiry(self):
        self.add()
        expiry = 1_000_000 + MAX_AGE_MS
        result = resolve_shadow_candidates(
            self.path, symbol="BTCUSDT",
            candles=[self.candle(expiry - 60_000, 102, 99, 101)],
            now_ms=expiry + 60_000,
        )
        self.assertEqual(result["resolved"], 0)
        self.assertEqual(self.rows()[0]["status"], "PENDING")

    def test_pending_symbols_are_exposed_for_future_market_scans(self):
        self.add()
        self.assertEqual(pending_shadow_symbols(self.path), {"BTCUSDT"})
        resolve_shadow_candidates(
            self.path, symbol="BTCUSDT",
            candles=[self.candle(1_060_000, 105, 97, 101)],
            now_ms=1_120_000,
        )
        self.assertEqual(pending_shadow_symbols(self.path), set())

    def test_invalid_levels_are_rejected(self):
        with self.assertRaises(ValueError):
            self.add(stop_loss="101")

    def test_corrupt_state_fails_closed_without_overwrite(self):
        self.path.write_text("not-json", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.add()
        self.assertEqual(self.path.read_text(encoding="utf-8"), "not-json")

    def test_shadow_results_remain_separate_from_verified_journal(self):
        self.add()
        resolve_shadow_candidates(
            self.path, symbol="BTCUSDT",
            candles=[self.candle(1_060_000, 105, 99, 104)],
            now_ms=1_120_000,
        )
        self.assertEqual(set(json.loads(self.path.read_text()).keys()),
                         {"schema_version", "candidates"})
        self.assertFalse((Path(self.temp.name) / "verified.json").exists())


if __name__ == "__main__":
    unittest.main()
