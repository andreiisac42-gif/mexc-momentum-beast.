import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mexc_beast.bybit_demo_runner import run_position_management_cycle


def protected_position():
    position = {
        "symbol": "BTCUSDT", "side": "Buy", "size": "0.01",
        "avgPrice": "100", "positionIdx": 0,
    }
    common = {
        "symbol": "BTCUSDT", "side": "Sell", "positionIdx": 0,
        "orderStatus": "New", "triggerBy": "MarkPrice",
        "reduceOnly": True, "closeOnTrigger": True, "qty": "0.01",
    }
    orders = [
        {**common, "orderType": "StopLoss", "triggerPrice": "95"},
        {**common, "orderType": "TakeProfit", "triggerPrice": "110"},
    ]
    return position, orders


class FakePrivate:
    def __init__(self, positions, orders):
        self.positions = positions
        self.orders = orders

    def get_positions(self):
        return self.positions

    def get_active_protective_orders(self, symbol=None):
        return self.orders

    def set_position_protection(self, **kwargs):
        self.orders = [
            {"symbol": kwargs["symbol"], "side": "Sell", "positionIdx": kwargs["position_idx"],
             "orderStatus": "New", "triggerBy": "MarkPrice", "reduceOnly": True,
             "closeOnTrigger": True, "qty": "0.01", "orderType": "StopLoss",
             "triggerPrice": str(kwargs["stop_loss"])},
            {"symbol": kwargs["symbol"], "side": "Sell", "positionIdx": kwargs["position_idx"],
             "orderStatus": "New", "triggerBy": "MarkPrice", "reduceOnly": True,
             "closeOnTrigger": True, "qty": "0.01", "orderType": "TakeProfit",
             "triggerPrice": str(kwargs["take_profit"])},
        ]


class FastPositionCycleTests(unittest.TestCase):
    def test_fetches_fresh_four_timeframe_rows_for_owned_symbols(self):
        position, orders = protected_position()
        public = object()
        private = FakePrivate([position], orders)
        owned = {"BTCUSDT": "LONG"}
        rows = (object(),)
        with patch("mexc_beast.bybit_demo_runner.scan_bybit", return_value=rows) as scan, \
             patch("mexc_beast.bybit_demo_runner.manage_fee_aware_profit_exits", return_value=[]) as manage:
            run_position_management_cycle(
                public, private, owned, set(), Path("position.json"), {},
                Path("profit.json"), enable_orders=False,
            )
        scan.assert_called_once_with(public, limit=1, watch_symbols={"BTCUSDT"})
        self.assertEqual(manage.call_args.kwargs["rows"], rows)
        self.assertTrue(manage.call_args.kwargs["dry_run"])

    def test_protection_audit_failure_blocks_signal_scan_and_managed_exit(self):
        position, _ = protected_position()
        private = FakePrivate([position], [])
        with patch("mexc_beast.bybit_demo_runner.scan_bybit") as scan, \
             patch("mexc_beast.bybit_demo_runner.manage_fee_aware_profit_exits") as manage:
            run_position_management_cycle(
                object(), private, {"BTCUSDT": "LONG"}, set(),
                Path("position.json"), {}, Path("profit.json"), enable_orders=True,
            )
        scan.assert_not_called()
        manage.assert_not_called()

    def test_unowned_manual_protection_fault_does_not_freeze_owned_position_management(self):
        owned_position, owned_orders = protected_position()
        manual_position = {
            "symbol": "ETHUSDT", "side": "Buy", "size": "0.1",
            "avgPrice": "2000", "positionIdx": 0,
        }
        private = FakePrivate([owned_position, manual_position], owned_orders)
        with patch("mexc_beast.bybit_demo_runner.scan_bybit", return_value=()) as scan, \
             patch("mexc_beast.bybit_demo_runner.manage_fee_aware_profit_exits", return_value=[]) as manage:
            run_position_management_cycle(
                object(), private, {"BTCUSDT": "LONG"}, set(),
                Path("position.json"), {}, Path("profit.json"), enable_orders=True,
            )
        scan.assert_called_once()
        manage.assert_called_once()
        self.assertEqual(manage.call_args.args[1], [owned_position, manual_position])

    def test_repairs_only_owned_position_from_persisted_protection_levels(self):
        position, _ = protected_position()
        private = FakePrivate([position], [])
        context = {"BTCUSDT": {
            "direction": "LONG", "stop_loss": "95", "take_profit": "110",
        }}
        with patch("mexc_beast.bybit_demo_runner.scan_bybit", return_value=()) as scan, \\
             patch("mexc_beast.bybit_demo_runner.manage_fee_aware_profit_exits", return_value=[]) as manage:
            run_position_management_cycle(
                object(), private, {"BTCUSDT": "LONG"}, set(),
                Path("position.json"), {}, Path("profit.json"), enable_orders=True,
                strategy_context=context,
            )
        scan.assert_called_once()
        manage.assert_called_once()

    def test_exchange_flat_position_clears_owned_and_profit_lock_state(self):
        private = FakePrivate([], [])
        owned = {"BTCUSDT": "LONG"}
        armed = {"BTCUSDT"}
        lock_state = {"BTCUSDT:LONG": {"peak_net_profit": "1", "armed": "true"}}
        with tempfile.TemporaryDirectory() as directory:
            run_position_management_cycle(
                object(), private, owned, armed,
                Path(directory) / "positions.json", lock_state,
                Path(directory) / "profit.json", enable_orders=True,
            )
        self.assertEqual(owned, {})
        self.assertEqual(armed, set())
        self.assertEqual(lock_state, {})


if __name__ == "__main__":
    unittest.main()
