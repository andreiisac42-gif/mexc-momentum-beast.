import unittest
from decimal import Decimal

from mexc_beast.market.order_book import OrderBook
from mexc_beast.market.order_flow import (
    OrderFlowError,
    calculate_order_flow,
    confirm_momentum_with_order_flow,
)


NOW_MS = 1_800_000_000_000


def make_book(bid_quantity="10", ask_quantity="2", stale_after_ms=3000):
    book = OrderBook("BTC_USDT", stale_after_ms=stale_after_ms)
    book.load_snapshot(
        {
            "symbol": "BTC_USDT",
            "data": {
                "version": 100,
                "timestamp": NOW_MS,
                "bids": [
                    ["100.4", "1", bid_quantity],
                    ["100.3", "1", bid_quantity],
                ],
                "asks": [
                    ["100.6", "1", ask_quantity],
                    ["100.7", "1", ask_quantity],
                ],
            },
        },
        received_at_ms=NOW_MS,
    )
    return book


class OrderFlowTests(unittest.TestCase):
    def test_calculates_positive_imbalance_and_microprice(self):
        metrics = calculate_order_flow(make_book(), now_ms=NOW_MS + 100)
        self.assertGreater(metrics.imbalance, Decimal("0"))
        self.assertGreater(metrics.microprice_edge_bps, Decimal("0"))
        self.assertEqual(metrics.levels_used, 2)
        self.assertLess(metrics.spread_bps, Decimal("30"))

    def test_calculates_negative_imbalance(self):
        metrics = calculate_order_flow(
            make_book(bid_quantity="2", ask_quantity="10"),
            now_ms=NOW_MS + 100,
        )
        self.assertLess(metrics.imbalance, Decimal("0"))

    def test_stale_book_is_rejected(self):
        with self.assertRaisesRegex(OrderFlowError, "STALE_OR_UNSYNCHRONIZED"):
            calculate_order_flow(make_book(), now_ms=NOW_MS + 4000)

    def test_unsynchronized_book_is_rejected(self):
        with self.assertRaises(OrderFlowError):
            calculate_order_flow(OrderBook("BTC_USDT"), now_ms=NOW_MS)

    def test_long_requires_positive_depth_pressure(self):
        metrics = calculate_order_flow(make_book(), now_ms=NOW_MS + 100)
        decision = confirm_momentum_with_order_flow("LONG", metrics)
        self.assertTrue(decision.confirmed)
        self.assertEqual(decision.reason, "ORDER_FLOW_CONFIRMED")

    def test_short_rejects_positive_depth_pressure(self):
        metrics = calculate_order_flow(make_book(), now_ms=NOW_MS + 100)
        decision = confirm_momentum_with_order_flow("SHORT", metrics)
        self.assertFalse(decision.confirmed)
        self.assertEqual(decision.reason, "ORDER_FLOW_NOT_ALIGNED")

    def test_balanced_book_does_not_confirm_direction(self):
        metrics = calculate_order_flow(
            make_book(bid_quantity="5", ask_quantity="5"),
            now_ms=NOW_MS + 100,
        )
        decision = confirm_momentum_with_order_flow("LONG", metrics)
        self.assertFalse(decision.confirmed)

    def test_spread_limit_blocks_confirmation(self):
        metrics = calculate_order_flow(make_book(), now_ms=NOW_MS + 100)
        decision = confirm_momentum_with_order_flow(
            "LONG", metrics, maximum_spread_bps=Decimal("1")
        )
        self.assertFalse(decision.confirmed)
        self.assertEqual(decision.reason, "SPREAD_ABOVE_LIMIT")

    def test_minimum_depth_blocks_confirmation(self):
        metrics = calculate_order_flow(make_book(), now_ms=NOW_MS + 100)
        decision = confirm_momentum_with_order_flow(
            "LONG", metrics, minimum_depth_quantity=Decimal("100")
        )
        self.assertFalse(decision.confirmed)
        self.assertEqual(decision.reason, "INSUFFICIENT_BOOK_DEPTH")

    def test_invalid_thresholds_are_rejected(self):
        metrics = calculate_order_flow(make_book(), now_ms=NOW_MS + 100)
        with self.assertRaises(OrderFlowError):
            confirm_momentum_with_order_flow(
                "LONG", metrics, minimum_abs_imbalance=Decimal("0")
            )


if __name__ == "__main__":
    unittest.main()
