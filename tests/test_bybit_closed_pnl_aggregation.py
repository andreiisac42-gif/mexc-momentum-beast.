import unittest
from decimal import Decimal as D

from mexc_beast.bybit_demo_runner import _aggregate_closed_pnl_orders


class BybitClosedPnlAggregationTests(unittest.TestCase):
    def test_fragments_for_same_order_are_summed_and_weighted(self):
        rows = [
            {
                "orderId": "close-1", "closedSize": "0.4",
                "avgEntryPrice": "100", "avgExitPrice": "102",
                "closedPnl": "0.8", "updatedTime": "1000",
            },
            {
                "orderId": "close-1", "closedSize": "0.6",
                "avgEntryPrice": "100", "avgExitPrice": "104",
                "closedPnl": "2.4", "updatedTime": "1001",
            },
        ]

        result = _aggregate_closed_pnl_orders(rows)

        self.assertEqual(len(result), 1)
        trade = result[0]
        self.assertEqual(trade["order_id"], "close-1")
        self.assertEqual(trade["quantity"], D("1.0"))
        self.assertEqual(trade["entry_price"], D("100"))
        self.assertEqual(trade["exit_price"], D("103.2"))
        self.assertEqual(trade["closed_pnl"], D("3.2"))
        self.assertEqual(trade["updated_time"], 1001)

    def test_exact_duplicate_history_rows_are_not_double_counted(self):
        row = {
            "orderId": "close-2", "closedSize": "0.5",
            "avgEntryPrice": "200", "avgExitPrice": "201",
            "closedPnl": "0.5", "updatedTime": "2000",
        }

        result = _aggregate_closed_pnl_orders([row, dict(row)])

        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["quantity"], D("0.5"))
        self.assertEqual(result[0]["closed_pnl"], D("0.5"))

    def test_different_close_orders_remain_separate_learning_samples(self):
        rows = [
            {
                "orderId": "close-a", "closedSize": "0.25",
                "avgEntryPrice": "100", "avgExitPrice": "101",
                "closedPnl": "0.25", "updatedTime": "3000",
            },
            {
                "orderId": "close-b", "closedSize": "0.75",
                "avgEntryPrice": "100", "avgExitPrice": "99",
                "closedPnl": "-0.75", "updatedTime": "4000",
            },
        ]

        result = _aggregate_closed_pnl_orders(rows)

        self.assertEqual([item["order_id"] for item in result], ["close-a", "close-b"])
        self.assertEqual(sum(item["quantity"] for item in result), D("1.00"))
        self.assertEqual(sum(item["closed_pnl"] for item in result), D("-0.50"))

    def test_invalid_fragments_are_ignored(self):
        rows = [
            {
                "orderId": "bad", "closedSize": "NaN",
                "avgEntryPrice": "100", "avgExitPrice": "101",
                "closedPnl": "1", "updatedTime": "5000",
            },
            {
                "orderId": "good", "closedSize": "1",
                "avgEntryPrice": "100", "avgExitPrice": "101",
                "closedPnl": "1", "updatedTime": "5001",
            },
        ]

        result = _aggregate_closed_pnl_orders(rows)

        self.assertEqual([item["order_id"] for item in result], ["good"])


if __name__ == "__main__":
    unittest.main()
