import unittest
from contextlib import redirect_stdout
from io import StringIO
from decimal import Decimal as D
from types import SimpleNamespace

from mexc_beast.bybit_demo_runner import manage_owned_demo_positions


class FakePrivate:
    def __init__(self, protective=None):
        self.trailing_calls = []
        self.protective = protective if protective is not None else []

    def set_trailing_stop(self, **kwargs):
        self.trailing_calls.append(kwargs)
        return {"retCode": 0}

    def get_active_protective_orders(self, *, symbol=None):
        return [row for row in self.protective if row["symbol"] == symbol]


def protected_orders(symbol="BTCUSDT"):
    common = {
        "symbol": symbol, "side": "Sell", "positionIdx": 0,
        "orderStatus": "New", "triggerBy": "MarkPrice",
        "reduceOnly": True, "closeOnTrigger": True, "qty": "0.1",
    }
    return [
        {**common, "orderType": "StopLoss", "triggerPrice": "95"},
        {**common, "orderType": "TakeProfit", "triggerPrice": "110"},
    ]


class DemoPositionManagementTests(unittest.TestCase):
    def setUp(self):
        self.position = {
            "symbol": "BTCUSDT", "side": "Buy", "size": "0.1",
            "avgPrice": "100", "positionIdx": 0,
        }
        self.row = SimpleNamespace(
            symbol="BTCUSDT", last_price=D("102"), mark_price=D("102"), atr_pct=D("1.0"),
        )
        self.instrument = SimpleNamespace(tick_size=D("0.1"))

    def test_arms_trailing_after_favorable_0_75_atr_move(self):
        private = FakePrivate(protected_orders())
        owned = {"BTCUSDT": "LONG"}
        armed = set()
        output = StringIO()
        with redirect_stdout(output):
            faults = manage_owned_demo_positions(
                private, [self.position], [self.row],
                {"BTCUSDT": self.instrument}, owned, armed,
            )
        self.assertEqual(faults, [])
        self.assertEqual(len(private.trailing_calls), 1)
        call = private.trailing_calls[0]
        self.assertEqual(call["trailing_distance"], D("0.5"))
        self.assertEqual(call["active_price"], D("100.750"))
        self.assertIn("distance=0.50", output.getvalue())
        self.assertIn("BTCUSDT", armed)

    def test_does_not_arm_before_activation_price(self):
        private = FakePrivate(protected_orders())
        row = SimpleNamespace(symbol="BTCUSDT", last_price=D("101"), mark_price=D("100.5"), atr_pct=D("1"))
        manage_owned_demo_positions(
            private, [self.position], [row], {"BTCUSDT": self.instrument},
            {"BTCUSDT": "LONG"}, set(),
        )
        self.assertEqual(private.trailing_calls, [])

    def test_never_modifies_unowned_manual_positions(self):
        private = FakePrivate(protected_orders())
        manage_owned_demo_positions(
            private, [self.position], [self.row], {"BTCUSDT": self.instrument},
            {}, set(),
        )
        self.assertEqual(private.trailing_calls, [])

    def test_trailing_request_requires_original_exchange_stop_and_target(self):
        private = FakePrivate([])
        faults = manage_owned_demo_positions(
            private, [self.position], [self.row], {"BTCUSDT": self.instrument},
            {"BTCUSDT": "LONG"}, set(),
        )
        self.assertEqual(len(private.trailing_calls), 1)
        self.assertTrue(any("missing/invalid" in fault for fault in faults))

    def test_forgets_managed_position_after_exchange_reports_it_closed(self):
        private = FakePrivate([])
        owned = {"BTCUSDT": "LONG"}
        armed = {"BTCUSDT"}
        manage_owned_demo_positions(
            private, [], [], {"BTCUSDT": self.instrument}, owned, armed,
        )
        self.assertEqual(owned, {})
        self.assertEqual(armed, set())


if __name__ == "__main__":
    unittest.main()
