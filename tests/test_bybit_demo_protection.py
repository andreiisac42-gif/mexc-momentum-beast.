import unittest

from mexc_beast.bybit_demo_runner import audit_position_protection


class BybitDemoProtectionAuditTests(unittest.TestCase):
    def setUp(self):
        self.position = {
            "symbol": "BTCUSDT", "side": "Buy", "size": "0.01",
            "avgPrice": "100000", "positionIdx": 0,
        }
        common = {
            "symbol": "BTCUSDT", "side": "Sell", "positionIdx": 0,
            "orderStatus": "Untriggered", "triggerBy": "MarkPrice",
            "reduceOnly": True, "closeOnTrigger": True, "qty": "0.01",
        }
        self.orders = [
            {**common, "stopOrderType": "StopLoss", "triggerPrice": "99000"},
            {**common, "stopOrderType": "TakeProfit", "triggerPrice": "102000"},
        ]

    def test_full_valid_mark_price_protection_passes(self):
        self.assertEqual(audit_position_protection([self.position], self.orders), [])

    def test_missing_stop_loss_fails_closed(self):
        faults = audit_position_protection([self.position], self.orders[1:])
        self.assertEqual(len(faults), 1)
        self.assertIn("StopLoss", faults[0])

    def test_wrong_side_is_not_counted_as_protection(self):
        orders = [{**row, "side": "Buy"} for row in self.orders]
        self.assertTrue(audit_position_protection([self.position], orders))

    def test_wrong_trigger_source_is_not_counted(self):
        orders = [{**row, "triggerBy": "LastPrice"} for row in self.orders]
        self.assertTrue(audit_position_protection([self.position], orders))

    def test_non_reduce_only_order_is_not_protection(self):
        orders = [{**row, "reduceOnly": False} for row in self.orders]
        self.assertTrue(audit_position_protection([self.position], orders))

    def test_undersized_protection_is_rejected(self):
        orders = [{**row, "qty": "0.005"} for row in self.orders]
        self.assertTrue(audit_position_protection([self.position], orders))

    def test_invalid_long_stop_or_target_levels_are_rejected(self):
        orders = [
            {**self.orders[0], "triggerPrice": "100100"},
            self.orders[1],
        ]
        self.assertTrue(audit_position_protection([self.position], orders))

    def test_short_position_requires_reversed_trigger_levels(self):
        position = {**self.position, "side": "Sell"}
        orders = [
            {**self.orders[0], "side": "Buy", "triggerPrice": "101000"},
            {**self.orders[1], "side": "Buy", "triggerPrice": "98000"},
        ]
        self.assertEqual(audit_position_protection([position], orders), [])

    def test_flat_account_has_no_protection_fault(self):
        self.assertEqual(audit_position_protection([], []), [])


if __name__ == "__main__":
    unittest.main()
