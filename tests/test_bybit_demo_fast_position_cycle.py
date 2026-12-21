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

    def get_active_protective_orders(self):
        return self.orders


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


if __name__ == "__main__":
    unittest.main()
