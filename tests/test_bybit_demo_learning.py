import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from mexc_beast.bybit_demo_learning import (
    adaptive_risk_profile, build_learning_report, record_verified_outcome,
    queue_pending_close, load_pending_closes,
)


class BybitDemoLearningJournalTests(unittest.TestCase):
    def outcome(self, path, *, pnl="0.20", updated="1000", symbol="HYPEUSDT",
                direction="LONG"):
        return record_verified_outcome(
            path, symbol=symbol, direction=direction, quantity="1.5",
            entry_price="65.0", exit_price="65.2", closed_pnl=pnl,
            updated_time=updated, exit_reason="FIXED_NET_PROFIT_TARGET",
        )

    def test_pending_strategy_context_accepts_and_preserves_direction(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "pending.json"
            features = {
                "signal_score": 88.0, "regime_confidence": 0.75,
                "volume_ratio": 2.1, "spread_bps": 3.0,
                "atr_pct": 0.8, "chart_alignment": 3.0,
                "regime_name": "TREND_DOWN", "direction": "SHORT",
            }
            queue_pending_close(
                path, order_id="close-short", symbol="BTCUSDT",
                direction="SHORT", exit_reason="EXCHANGE_REPORTED_CLOSE",
                strategy_name="TREND_FOLLOWING", features=features,
            )
            rows = load_pending_closes(path)
            self.assertEqual(rows[0]["features"]["direction"], "SHORT")
            self.assertEqual(rows[0]["features"]["regime_name"], "TREND_DOWN")

    def test_records_exchange_verified_close_and_summary(self):
        with tempfile.TemporaryDirectory() as directory:
            result = self.outcome(Path(directory) / "learning.json")
            self.assertEqual(result["sample_size"], 1)
            self.assertEqual(result["wins"], 1)
            self.assertEqual(result["losses"], 0)
            self.assertEqual(result["net_closed_pnl"], "0.20")


    def test_distinct_close_order_ids_are_distinct_learning_outcomes(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "learning.json"
            first = record_verified_outcome(
                path, symbol="HYPEUSDT", direction="LONG", quantity="1.5",
                entry_price="65.0", exit_price="65.2", closed_pnl="0.20",
                updated_time="1000", exit_reason="FIXED_NET_PROFIT_TARGET",
                close_order_id="close-A",
            )
            second = record_verified_outcome(
                path, symbol="HYPEUSDT", direction="LONG", quantity="1.5",
                entry_price="65.0", exit_price="65.2", closed_pnl="0.20",
                updated_time="1000", exit_reason="FIXED_NET_PROFIT_TARGET",
                close_order_id="close-B",
            )
            self.assertTrue(first["recorded"])
            self.assertTrue(second["recorded"])
            self.assertEqual(second["sample_size"], 2)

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
            self.assertEqual(profile["risk_multiplier"], "0.50")
            self.assertEqual(profile["max_leverage"], 30)
            self.assertEqual(profile["reason"], "RECOVERY_AFTER_ONE_VERIFIED_WIN")

            self.outcome(path, pnl="0.25", updated="5000")
            profile = adaptive_risk_profile(path, symbol="HYPEUSDT", direction="LONG")
            self.assertEqual(profile["risk_multiplier"], "0.75")
            self.assertEqual(profile["max_leverage"], 50)

            self.outcome(path, pnl="0.25", updated="6000")
            profile = adaptive_risk_profile(path, symbol="HYPEUSDT", direction="LONG")
            self.assertEqual(profile["risk_multiplier"], "1")
            self.assertEqual(profile["max_leverage"], 100)


    def test_profitable_history_without_any_loss_keeps_baseline_risk(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "learning.json"
            self.outcome(path, pnl="0.20", updated="1000")
            self.outcome(path, pnl="0.15", updated="2000")
            profile = adaptive_risk_profile(
                path, symbol="HYPEUSDT", direction="LONG"
            )
            self.assertEqual(profile["risk_multiplier"], "1")
            self.assertEqual(profile["max_leverage"], 100)
            self.assertEqual(profile["reason"], "NO_LOSS_STREAK")

    def test_breakeven_close_breaks_consecutive_win_recovery(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "learning.json"
            self.outcome(path, pnl="-0.10", updated="1000")
            self.outcome(path, pnl="0.20", updated="2000")
            self.outcome(path, pnl="0", updated="3000")
            profile = adaptive_risk_profile(
                path, symbol="HYPEUSDT", direction="LONG"
            )
            self.assertEqual(profile["risk_multiplier"], "0.75")
            self.assertEqual(profile["max_leverage"], 50)
            self.assertEqual(profile["reason"], "LOSS_BRAKE_RETAINED_AFTER_NON_WIN")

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
            self.assertEqual(recent["cooldown_minutes"], 30)
            expired = adaptive_risk_profile(
                path, symbol="HYPEUSDT", direction="LONG",
                now_epoch_ms=1200000 + 31 * 60 * 1000,
            )
            self.assertFalse(expired["entry_blocked"])
            self.assertEqual(expired["risk_multiplier"], "0.25")

    def test_rolling_directional_losses_brake_other_symbols_and_cool_down(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "learning.json"
            for index in range(8):
                self.outcome(
                    path, pnl="-0.10", updated=str(1_000_000 + index * 10_000),
                    symbol=f"COIN{index}USDT", direction="LONG",
                )
            recent = adaptive_risk_profile(
                path, symbol="BTCUSDT", direction="LONG",
                now_epoch_ms=1_100_000,
            )
            self.assertEqual(recent["directional_sample_size"], 8)
            self.assertEqual(recent["risk_multiplier"], "0.25")
            self.assertEqual(recent["max_leverage"], 10)
            self.assertTrue(recent["entry_blocked"])
            self.assertEqual(recent["reason"], "DIRECTIONAL_EDGE_60_MINUTE_COOLDOWN")
            self.assertEqual(recent["cooldown_minutes"], 60)

            after_cooldown = adaptive_risk_profile(
                path, symbol="BTCUSDT", direction="LONG",
                now_epoch_ms=1_000_000 + 8 * 60 * 60 * 1000,
            )
            self.assertFalse(after_cooldown["entry_blocked"])
            self.assertEqual(after_cooldown["risk_multiplier"], "0.25")
            self.assertEqual(after_cooldown["max_leverage"], 10)

    def test_directional_brake_recovers_after_rolling_results_improve(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "learning.json"
            for index in range(8):
                self.outcome(
                    path, pnl="-0.10", updated=str(1_000_000 + index * 10_000),
                    symbol=f"LOSS{index}USDT", direction="SHORT",
                )
            for index in range(12):
                self.outcome(
                    path, pnl="0.20", updated=str(2_000_000 + index * 10_000),
                    symbol=f"WIN{index}USDT", direction="SHORT",
                )
            profile = adaptive_risk_profile(
                path, symbol="BTCUSDT", direction="SHORT",
                now_epoch_ms=3_000_000,
            )
            self.assertEqual(profile["directional_sample_size"], 12)
            self.assertGreater(Decimal(profile["directional_recent_net_pnl"]), 0)
            self.assertEqual(profile["risk_multiplier"], "1")
            self.assertFalse(profile["entry_blocked"])

    def test_adaptive_profile_isolated_by_symbol_and_direction(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "learning.json"
            self.outcome(path, pnl="-0.10", updated="1000", symbol="HYPEUSDT", direction="LONG")
            profile = adaptive_risk_profile(path, symbol="HYPEUSDT", direction="SHORT")
            self.assertEqual(profile["risk_multiplier"], "1")
            profile = adaptive_risk_profile(path, symbol="BTCUSDT", direction="LONG")
            self.assertEqual(profile["risk_multiplier"], "1")


    def test_learning_report_groups_by_symbol_direction_and_exit_reason(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "learning.json"
            self.outcome(path, pnl="-0.30", updated="1000", symbol="HYPEUSDT", direction="LONG")
            record_verified_outcome(
                path, symbol="HYPEUSDT", direction="LONG", quantity="1.5",
                entry_price="65.0", exit_price="65.4", closed_pnl="0.40",
                updated_time="2000", exit_reason="FIXED_NET_PROFIT_TARGET",
            )
            record_verified_outcome(
                path, symbol="BTCUSDT", direction="SHORT", quantity="0.01",
                entry_price="90000", exit_price="90100", closed_pnl="-1.00",
                updated_time="3000", exit_reason="CONFIRMED_REVERSAL",
            )
            report = build_learning_report(path)
            self.assertEqual(report["sample_size"], 3)
            hype = next(item for item in report["groups"] if item["symbol"] == "HYPEUSDT")
            self.assertEqual(hype["wins"], 1)
            self.assertEqual(hype["losses"], 1)
            self.assertEqual(hype["net_closed_pnl"], "0.10")
            self.assertEqual(hype["expectancy_per_trade"], "0.05")
            self.assertEqual(hype["profit_factor"], str(Decimal("0.40") / Decimal("0.30")))
            self.assertEqual(hype["max_consecutive_losses"], 1)
            self.assertEqual(hype["max_closed_pnl_drawdown"], "0.30")
            reversal = next(item for item in report["exit_reasons"]
                            if item["exit_reason"] == "CONFIRMED_REVERSAL")
            self.assertEqual(reversal["losses"], 1)
            self.assertEqual(reversal["net_closed_pnl"], "-1.00")

    def test_learning_report_empty_journal_is_read_only_empty_summary(self):
        with tempfile.TemporaryDirectory() as directory:
            report = build_learning_report(Path(directory) / "missing.json")
            self.assertEqual(report, {"sample_size": 0, "groups": [], "exit_reasons": []})


    def test_adaptive_risk_fails_closed_on_malformed_unrelated_row(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "learning.json"
            path.write_text(
                '{"schema_version": 1, "trades": [null]}', encoding="utf-8"
            )
            with self.assertRaises(ValueError):
                adaptive_risk_profile(
                    path, symbol="HYPEUSDT", direction="LONG", now_epoch_ms=5000
                )

    def test_learning_report_rejects_malformed_rows(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "learning.json"
            path.write_text('{"schema_version": 1, "trades": [null]}', encoding="utf-8")
            with self.assertRaises(ValueError):
                build_learning_report(path)


    def test_pending_close_is_durable_and_idempotent(self):
        from mexc_beast.bybit_demo_learning import queue_pending_close, remove_pending_close
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "pending.json"
            args = dict(order_id="close-123", symbol="HYPEUSDT", direction="LONG",
                        exit_reason="PROFIT_RETRACEMENT")
            self.assertEqual(queue_pending_close(path, **args), 1)
            self.assertEqual(queue_pending_close(path, **args), 1)
            self.assertEqual(remove_pending_close(path, "close-123"), 0)
            self.assertEqual(remove_pending_close(path, "close-123"), 0)

    def test_pending_close_state_corruption_fails_closed(self):
        from mexc_beast.bybit_demo_learning import queue_pending_close
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "pending.json"
            path.write_text("broken", encoding="utf-8")
            with self.assertRaises(ValueError):
                queue_pending_close(
                    path, order_id="close-123", symbol="HYPEUSDT",
                    direction="LONG", exit_reason="PROFIT_RETRACEMENT",
                )

    def test_corrupt_learning_state_fails_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "learning.json"
            path.write_text("not-json", encoding="utf-8")
            with self.assertRaises(ValueError):
                self.outcome(path)


if __name__ == "__main__":
    unittest.main()
