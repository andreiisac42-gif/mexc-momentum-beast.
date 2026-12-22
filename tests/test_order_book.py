import unittest
from decimal import Decimal

from mexc_beast.market.order_book import OrderBook, OrderBookError


class OrderBookTests(unittest.TestCase):
    def setUp(self):
        self.book = OrderBook("BTC_USDT", stale_after_ms=2_000)
        self.book.load_snapshot(
            {
                "symbol": "BTC_USDT",
                "data": {
                    "version": 100,
                    "timestamp": 1_700_000_000_000,
                    "bids": [[100, 5, 1], [99, 8, 1]],
                    "asks": [[101, 6, 1], [102, 9, 1]],
                },
            },
            received_at_ms=1_700_000_000_100,
        )

    def test_snapshot_sets_best_prices_and_mid(self):
        self.assertEqual(self.book.best_bid, (Decimal("100"), Decimal("1")))
        self.assertEqual(self.book.best_ask, (Decimal("101"), Decimal("1")))
        self.assertEqual(self.book.mid_price, Decimal("100.5"))
        self.assertTrue(self.book.is_fresh(1_700_000_001_000))

    def test_contiguous_delta_updates_and_deletes_levels(self):
        result = self.book.apply_delta(
            {
                "symbol": "BTC_USDT",
                "data": {
                    "begin": 101,
                    "end": 102,
                    "cts": 1_700_000_000_200,
                    "bids": [[100, 7, 1], [99, 0, 0]],
                    "asks": [[101, 4, 1]],
                },
            },
            received_at_ms=1_700_000_000_250,
        )
        self.assertTrue(result.applied)
        self.assertEqual(self.book.version, 102)
        self.assertEqual(self.book.bids[Decimal("100")], Decimal("1"))
        self.assertNotIn(Decimal("99"), self.book.bids)
        self.assertEqual(self.book.asks[Decimal("101")], Decimal("1"))

    def test_sequence_gap_invalidates_book_until_new_snapshot(self):
        result = self.book.apply_delta(
            {"data": {"begin": 103, "end": 103, "bids": [], "asks": []}},
            received_at_ms=1_700_000_000_300,
        )
        self.assertFalse(result.applied)
        self.assertIn("SEQUENCE_GAP", result.reason)
        self.assertFalse(self.book.synchronized)
        self.assertFalse(self.book.is_fresh(1_700_000_000_300))

    def test_duplicate_delta_is_ignored(self):
        result = self.book.apply_delta(
            {"data": {"begin": 100, "end": 100, "bids": [], "asks": []}},
            received_at_ms=1_700_000_000_300,
        )
        self.assertFalse(result.applied)
        self.assertEqual(result.reason, "DUPLICATE_OR_OLD")
        self.assertTrue(self.book.synchronized)

    def test_crossed_snapshot_is_rejected(self):
        with self.assertRaises(OrderBookError):
            self.book.load_snapshot(
                {
                    "symbol": "BTC_USDT",
                    "data": {
                        "version": 1,
                        "timestamp": 1_700_000_000_000,
                        "bids": [[102, 1]],
                        "asks": [[101, 1]],
                    },
                },
                received_at_ms=1_700_000_000_100,
            )

    def test_wrong_symbol_invalidates_delta(self):
        result = self.book.apply_delta(
            {
                "symbol": "ETH_USDT",
                "data": {"begin": 101, "end": 101, "bids": [], "asks": []},
            },
            received_at_ms=1_700_000_000_200,
        )
        self.assertFalse(result.applied)
        self.assertEqual(result.reason, "SYMBOL_MISMATCH")


    def test_overlapping_aggregated_delta_range_is_applied(self):
        result = self.book.apply_delta(
            {
                "symbol": "BTC_USDT",
                "data": {
                    "begin": 99,
                    "end": 102,
                    "cts": 1_700_000_000_200,
                    "bids": [[100, 9, 3]],
                    "asks": [],
                },
            },
            received_at_ms=1_700_000_000_250,
        )
        self.assertTrue(result.applied)
        self.assertEqual(self.book.version, 102)
        self.assertEqual(self.book.bids[Decimal("100")], Decimal("3"))

    def test_two_column_legacy_depth_level_uses_second_value(self):
        self.book.load_snapshot(
            {
                "data": {
                    "version": 200,
                    "timestamp": 1_700_000_000_000,
                    "bids": [[100, 5]],
                    "asks": [[101, 6]],
                }
            },
            received_at_ms=1_700_000_000_100,
        )
        self.assertEqual(self.book.best_bid, (Decimal("100"), Decimal("5")))

    def test_stale_book_fails_freshness_gate(self):
        self.assertFalse(self.book.is_fresh(1_700_000_003_000))


if __name__ == "__main__":
    unittest.main()
