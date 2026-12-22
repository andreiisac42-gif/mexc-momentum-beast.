import tempfile
import unittest
from pathlib import Path

from mexc_beast.bybit_demo_learning import load_pending_closes, queue_pending_close
from mexc_beast.bybit_demo_runner import (
    load_strategy_context, persist_strategy_context, reconcile_flat_strategy_context,
)


FEATURES = {
    "signal_score": 88.0,
    "regime_confidence": 0.75,
    "volume_ratio": 2.1,
    "spread_bps": 3.0,
    "atr_pct": 0.8,
    "chart_alignment": 3.0,
}
CONTEXT = {
    "BTCUSDT": {
        "strategy_name": "BREAKOUT",
        "direction": "LONG",
        "features": FEATURES,
        "entry_price": "100",
        "entry_quantity": "2",
        "opened_at_ms": 1000,
    }
}


class StrategyContextPersistenceTests(unittest.TestCase):
    def test_position_thesis_round_trips_across_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "strategy-context.json"
            persist_strategy_context(path, CONTEXT)
            self.assertEqual(load_strategy_context(path), CONTEXT)

    def test_corrupt_position_thesis_fails_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "strategy-context.json"
            path.write_text("not-json", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "corrupt"):
                load_strategy_context(path)

    def test_invalid_feature_range_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "strategy-context.json"
            invalid = {
                "BTCUSDT": {
                    "strategy_name": "BREAKOUT", "direction": "LONG",
                    "features": dict(FEATURES, spread_bps=1000),
                }
            }
            with self.assertRaises(ValueError):
                persist_strategy_context(path, invalid)

    def test_pending_close_keeps_strategy_context_for_delayed_exchange_history(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "pending.json"
            queue_pending_close(
                path, order_id="close-123", symbol="BTCUSDT", direction="LONG",
                exit_reason="POSITIVE_NET_PROFIT_EXIT",
                strategy_name="BREAKOUT", features=FEATURES,
            )
            rows = load_pending_closes(path)
            self.assertEqual(rows[0]["strategy_name"], "BREAKOUT")
            self.assertEqual(rows[0]["features"], FEATURES)

    def test_exchange_native_close_trains_model_only_after_full_size_is_verified(self):
        class Private:
            def get_closed_pnl_history(self, *, symbol, limit):
                self.query = (symbol, limit)
                return [{
                    "orderId": "close-123", "side": "Sell", "closedSize": "2",
                    "avgEntryPrice": "100", "avgExitPrice": "101",
                    "closedPnl": "1.5", "updatedTime": "2000",
                }]

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            contexts = {key: dict(value) for key, value in CONTEXT.items()}
            private = Private()
            learned = reconcile_flat_strategy_context(
                private, contexts, set(),
                learning_path=root / "outcomes.json",
                model_path=root / "model.json",
            )
            self.assertEqual(learned, 1)
            self.assertEqual(contexts, {})
            self.assertEqual(private.query, ("BTCUSDT", 50))

    def test_incomplete_exchange_close_history_keeps_context_for_retry(self):
        class Private:
            def get_closed_pnl_history(self, *, symbol, limit):
                return [{
                    "orderId": "partial-close", "side": "Sell", "closedSize": "1",
                    "avgEntryPrice": "100", "avgExitPrice": "101",
                    "closedPnl": "0.7", "updatedTime": "2000",
                }]

        with tempfile.TemporaryDirectory() as directory:
            contexts = {key: dict(value) for key, value in CONTEXT.items()}
            learned = reconcile_flat_strategy_context(
                Private(), contexts, set(),
                learning_path=Path(directory) / "outcomes.json",
                model_path=Path(directory) / "model.json",
            )
            self.assertEqual(learned, 0)
            self.assertIn("BTCUSDT", contexts)

    def test_pending_close_rejects_unknown_strategy_context(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "pending.json"
            with self.assertRaises(ValueError):
                queue_pending_close(
                    path, order_id="close-123", symbol="BTCUSDT", direction="LONG",
                    exit_reason="POSITIVE_NET_PROFIT_EXIT",
                    strategy_name="MADE_UP", features=FEATURES,
                )


if __name__ == "__main__":
    unittest.main()
