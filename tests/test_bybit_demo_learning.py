import tempfile
import unittest
from pathlib import Path

from mexc_beast.bybit_demo_learning import adaptive_risk_profile, record_verified_outcome


class BybitDemoLearningJournalTests(unittest.TestCase):
    def outcome(self, path, *, pnl="0.20", updated="1000", symbol="HYPEUSDT",
                direction="LONG"):
        return record_verified_outcome(
            path, symbol=symbol, direction=direction, quantity="1.5",
            entry_price="65.0", exit_price="65.2", closed_pnl=pnl,
            updated_time=updated, exit_reason="FIXED_NET_PROFIT_TARGET",
        )

    def test_records_exchange_verified_close_and_summary(self):
        with tempfile.TemporaryDirectory() as directory:
            result = self.outcome(Path(directory) / "learning.json")
            self.assertEqual(result["sample_size"], 1)
            self.assertEqual(result["wins"], 1)
            self.assertEqual(result["losses"], 0)
            self.assertEqual(result["net_closed_pnl"], "0.20")

    def test_duplicate_exchange_record_is_not_counted_twice(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "learning.json"
            first = self.outcome(path)
            second = self.outcome(path)
            self.assertEqual(first["sample_size"], 1)
            self.assertTrue(first["recorded"])
            self.assertFalse(first["duplicate"])
            self.assertEqual(second["sample_size"], 1)
            self.assertFalse(second["recorded"])
            self.assertTrue(second["duplicate"])

    def test_tracks_consecutive_losses_without_changing_risk(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "learning.json"
            self.outcome(path, pnl="-0.30", updated="1000")
            result = self.outcome(path, pnl="-0.10", updated="2000")
            self.assertEqual(result["losses"], 2)
            self.assertEqual(result["consecutive_losses"], 2)

    def test_separates_symbol_and_direction_statistics(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "learning.json"
            self.outcome(path, symbol="HYPEUSDT", direction="LONG")
            result = self.outcome(path, symbol="HYPEUSDT", direction="SHORT")
            self.assertEqual(result["sample_size"], 1)
            self.assertEqual(result["direction"], "SHORT")


    def test_adaptive_risk_only_reduces_after_losses_and_win_resets_streak(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "learning.json"
            profile = adaptive_risk_profile(path, symbol="HYPEUSDT", direction="LONG")
            self.assertEqual(profile["risk_multiplier"], "1")
            self.assertEqual(profile["max_leverage"], 100)

            self.outcome(path, pnl="-0.10", updated="1000")
            profile = adaptive_risk_profile(path, symbol="HYPEUSDT", direction="LONG")
            self.assertEqual(profile["risk_multiplier"], "0.75")
            self.assertEqual(profile["max_leverage"], 50)

            self.outcome(path, pnl="-0.10", updated="2000")
            profile = adaptive_risk_profile(path, symbol="HYPEUSDT", direction="LONG")
            self.assertEqual(profile["risk_multiplier"], "0.50")
            self.assertEqual(profile["max_leverage"], 30)

            self.outcome(path, pnl="-0.10", updated="3000")
            profile = adaptive_risk_profile(path, symbol="HYPEUSDT", direction="LONG")
            self.assertEqual(profile["risk_multiplier"], "0.25")
            self.assertEqual(profile["max_leverage"], 15)

            self.outcome(path, pnl="0.25", updated="4000")
            profile = adaptive_risk_profile(path, symbol="HYPEUSDT", direction="LONG")
            self.assertEqual(profile["risk_multiplier"], "1")
            self.assertEqual(profile["max_leverage"], 100)


    def test_three_recent_losses_trigger_thirty_minute_cooldown(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "learning.json"
            self.outcome(path, pnl="-0.10", updated="1000000")
            self.outcome(path, pnl="-0.10", updated="1100000")
            self.outcome(path, pnl="-0.10", updated="1200000")
            recent = adaptive_risk_profile(
                path, symbol="HYPEUSDT", direction="LONG",
                now_epoch_ms=1200000 + 5 * 60 * 1000,
            )
            self.assertTrue(recent["entry_blocked"])
            self.assertEqual(recent["reason"], "THREE_LOSSES_30_MINUTE_COOLDOWN")
            expired = adaptive_risk_profile(
                path, symbol="HYPEUSDT", direction="LONG",
                now_epoch_ms=1200000 + 31 * 60 * 1000,
            )
            self.assertFalse(expired["entry_blocked"])
            self.assertEqual(expired["risk_multiplier"], "0.25")

    def test_adaptive_profile_isolated_by_symbol_and_direction(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "learning.json"
            self.outcome(path, pnl="-0.10", updated="1000", symbol="HYPEUSDT", direction="LONG")
            profile = adaptive_risk_profile(path, symbol="HYPEUSDT", direction="SHORT")
            self.assertEqual(profile["risk_multiplier"], "1")
            profile = adaptive_risk_profile(path, symbol="BTCUSDT", direction="LONG")
            self.assertEqual(profile["risk_multiplier"], "1")

    def test_corrupt_learning_state_fails_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "learning.json"
            path.write_text("not-json", encoding="utf-8")
            with self.assertRaises(ValueError):
                self.outcome(path)


if __name__ == "__main__":
    unittest.main()
