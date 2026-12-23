import json
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from mexc_beast.bybit_demo_runner import (
    manage_fee_aware_profit_exits, reconcile_pending_learning_outcomes,
    DEMO_RISK_CONFIG,
)
from mexc_beast.bybit_demo_learning import build_learning_report, queue_pending_close
from mexc_beast.bybit_strategy_learning import build_strategy_learning_report



class DemoRiskProfileTests(unittest.TestCase):
    def test_demo_defaults_use_aggressive_bounded_profile(self):
        self.assertEqual(DEMO_RISK_CONFIG.risk_per_trade, Decimal("0.0025"))
        self.assertEqual(DEMO_RISK_CONFIG.max_leverage, 100)
        self.assertEqual(DEMO_RISK_CONFIG.max_open_positions, 10)
        self.assertEqual(DEMO_RISK_CONFIG.max_total_notional_equity_fraction, Decimal("2.0"))
        self.assertEqual(DEMO_RISK_CONFIG.max_margin_equity_fraction, Decimal("0.20"))
        self.assertEqual(DEMO_RISK_CONFIG.minimum_reward_risk, Decimal("1.5"))
        self.assertEqual(DEMO_RISK_CONFIG.minimum_score, 75)


def exit_decision(*args, **kwargs):
    return (
        {"peak_net_profit": "1", "armed": "true"},
        SimpleNamespace(
            action="EXIT", reason="REVERSAL_EXIT",
            current_net_profit=0.8, peak_net_profit=0.8,
            exit_floor=0, armed=True,
        ),
    )


class FakePrivate:
    def __init__(self, fresh_positions, after_close=None, response=None):
        self.fresh_positions = fresh_positions
        self.after_close = after_close if after_close is not None else []
        self.response = response if response is not None else {"orderId": "close-1"}
        self.closed = []
        self.position_reads = 0
        self.closed_pnl_history = []

    def get_taker_fee_rate(self, symbol):
        return 0.0006

    def get_positions(self, symbol=None):
        self.position_reads += 1
        return self.fresh_positions if self.position_reads == 1 else self.after_close

    def close_position_market(self, position):
        self.closed.append(dict(position))
        return self.response

    def get_closed_pnl_history(self, *, symbol, limit):
        return self.closed_pnl_history


class CloseReconciliationTests(unittest.TestCase):
    def setUp(self):
        self.snapshot = {
            "symbol": "BTCUSDT", "side": "Buy", "size": "0.20",
            "markPrice": "101", "avgPrice": "100", "positionIdx": 0,
            "unrealisedPnl": "1.0",
        }

    def run_exit(self, private, owned, directory):
        path = Path(directory)
        with patch("mexc_beast.bybit_demo_runner.DEFAULT_PENDING_CLOSES", path / "pending-learning.json"), \
             patch("mexc_beast.bybit_demo_runner.estimate_net_profit", return_value=SimpleNamespace(
            estimated_net_pnl=0.8, gross_unrealised_pnl=1.0,
            estimated_entry_fee=0.05, estimated_exit_fee=0.05,
            slippage_reserve=0.10, close_threshold=0.20,
        )), patch("mexc_beast.bybit_demo_runner.evaluate_profit_lock", side_effect=exit_decision):
            return manage_fee_aware_profit_exits(
                private, [self.snapshot], owned, set(),
                path / "positions.json",
                profit_lock_state={}, profit_lock_state_path=path / "profit.json",
                rows=(),
            )

    def test_close_uses_fresh_exact_position_not_stale_scan_size(self):
        fresh = {**self.snapshot, "size": "0.07"}
        private = FakePrivate([fresh], [])
        owned = {"BTCUSDT": "LONG"}
        with tempfile.TemporaryDirectory() as directory:
            faults = self.run_exit(private, owned, directory)
        self.assertEqual(faults, [])
        self.assertEqual(private.closed[0]["size"], "0.07")
        self.assertEqual(owned, {})


    def test_delayed_closed_pnl_is_reconciled_once_on_later_check(self):
        fresh = {**self.snapshot, "size": "0.07"}
        private = FakePrivate([fresh], [])
        owned = {"BTCUSDT": "LONG"}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pending_path = root / "pending-learning.json"
            learning_path = root / "learning.json"
            with (patch("mexc_beast.bybit_demo_runner.DEFAULT_PENDING_CLOSES", pending_path),
                  patch("mexc_beast.bybit_demo_runner.DEFAULT_LEARNING_STATE", learning_path)):
                # First create a durable pending-close record while closed-PnL
                # history is unavailable; then expose the delayed exchange row.
                self.run_exit(private, owned, root)
                private.closed_pnl_history = [{
                    "orderId": "close-1", "closedSize": "0.07",
                    "avgEntryPrice": "100", "avgExitPrice": "101", 
                    "updatedTime": "123456", "closedPnl": "0.10", 
                }]
                self.assertEqual(reconcile_pending_learning_outcomes(private), 0)
                self.assertEqual(reconcile_pending_learning_outcomes(private), 0)
                report = build_learning_report(learning_path)
                self.assertEqual(report["sample_size"], 1)
                self.assertEqual(report["groups"][0]["wins"], 1)

    def test_pending_close_uses_authoritative_direction_when_features_are_legacy(self):
        private = FakePrivate([], [])
        private.closed_pnl_history = [{
            "orderId": "close-direction", "closedSize": "0.07",
            "avgEntryPrice": "100", "avgExitPrice": "99",
            "updatedTime": "123456", "closedPnl": "-0.20",
        }]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pending_path = root / "pending-learning.json"
            learning_path = root / "learning.json"
            model_path = root / "strategy-model.json"
            # Simulate a valid older pending row whose feature payload predates
            # directional features. Its separately persisted direction is exact.
            features = {
                "signal_score": 88, "regime_confidence": 0.75,
                "volume_ratio": 2.1, "spread_bps": 3.0,
                "atr_pct": 0.8, "chart_alignment": 3,
                "regime_name": "TREND_DOWN",
            }
            queue_pending_close(
                pending_path, order_id="close-direction", symbol="BTCUSDT",
                direction="SHORT", exit_reason="EXCHANGE_REPORTED_CLOSE",
                strategy_name="BREAKOUT", features=features,
            )
            with (patch("mexc_beast.bybit_demo_runner.DEFAULT_PENDING_CLOSES", pending_path),
                  patch("mexc_beast.bybit_demo_runner.DEFAULT_LEARNING_STATE", learning_path),
                  patch("mexc_beast.bybit_demo_runner.DEFAULT_STRATEGY_MODEL", model_path)):
                self.assertEqual(reconcile_pending_learning_outcomes(private), 0)
            report = build_strategy_learning_report(model_path)
            self.assertEqual(report["direction_sample_size"], 1)
            self.assertEqual(report["direction_regime_sample_size"], 1)
            self.assertEqual(report["directions"][0]["direction"], "SHORT")
            self.assertEqual(report["direction_regimes"][0]["regime"], "TREND_DOWN")

    def test_does_not_close_other_hedge_leg_when_owned_leg_is_already_flat(self):
        other_leg = {**self.snapshot, "side": "Sell", "positionIdx": 2, "size": "0.03"}
        private = FakePrivate([other_leg], [other_leg])
        owned = {"BTCUSDT": "LONG"}
        with tempfile.TemporaryDirectory() as directory:
            faults = self.run_exit(private, owned, directory)
        self.assertEqual(faults, [])
        self.assertEqual(private.closed, [])
        self.assertEqual(owned, {})

    def test_accepted_close_id_is_persisted_before_position_read_and_blocks_retry(self):
        fresh = {**self.snapshot, "size": "0.07"}

        class PositionReadFailsAfterSubmit(FakePrivate):
            def get_positions(self, symbol=None):
                self.position_reads += 1
                if self.position_reads > 1:
                    raise OSError("simulated position endpoint timeout")
                return self.fresh_positions

        private = PositionReadFailsAfterSubmit([fresh], [])
        owned = {"BTCUSDT": "LONG"}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pending_path = root / "pending-learning.json"
            with patch("mexc_beast.bybit_demo_runner.DEFAULT_PENDING_CLOSES", pending_path):
                faults = self.run_exit(private, owned, directory)
                self.assertTrue(any("simulated position endpoint timeout" in fault for fault in faults))
                self.assertEqual(private.closed, [fresh])
                self.assertEqual(
                    json.loads(pending_path.read_text(encoding="utf-8"))["pending"][0]["order_id"],
                    "close-1",
                )
                # A later cycle sees the durable order identity and does not POST again.
                second_faults = self.run_exit(private, owned, directory)
                self.assertEqual(second_faults, [])
                self.assertEqual(len(private.closed), 1)

    def test_missing_order_id_is_uncertain_and_never_retried(self):
        fresh = {**self.snapshot, "size": "0.07"}
        private = FakePrivate([fresh], [], response={})
        owned = {"BTCUSDT": "LONG"}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pending_path = root / "pending-learning.json"
            with patch("mexc_beast.bybit_demo_runner.DEFAULT_PENDING_CLOSES", pending_path):
                faults = self.run_exit(private, owned, directory)
                self.assertEqual(len(private.closed), 1)
                self.assertTrue(any("omitted orderId" in fault for fault in faults))
                self.assertEqual(owned, {"BTCUSDT": "LONG"})
                pending = json.loads(pending_path.read_text(encoding="utf-8"))["pending"]
                self.assertEqual(pending[0]["exit_reason"], "UNRESOLVED_CLOSE_SUBMISSION")
                # Ambiguous POST response is locked; no blind second submission.
                self.run_exit(private, owned, directory)
                self.assertEqual(len(private.closed), 1)


if __name__ == "__main__":
    unittest.main()
