import unittest
from decimal import Decimal

from mexc_beast.market.scanner import (
    build_scan_rows,
    filter_scan_rows,
    is_active_usdt_perpetual,
)


class MexcPublicScannerTests(unittest.TestCase):
    def setUp(self):
        self.contracts = [
            {
                "symbol": "BTC_USDT", "state": 0, "futureType": 1,
                "type": 1, "quoteCoin": "USDT", "settleCoin": "USDT",
                "isHot": True,
            },
            {
                "symbol": "PAUSED_USDT", "state": 4, "futureType": 1,
                "type": 1, "quoteCoin": "USDT", "settleCoin": "USDT",
            },
            {
                "symbol": "ETH_USDC", "state": 0, "futureType": 1,
                "type": 1, "quoteCoin": "USDC", "settleCoin": "USDC",
            },
            {
                "symbol": "DELIVERY_USDT", "state": 0, "futureType": 2,
                "type": 1, "quoteCoin": "USDT", "settleCoin": "USDT",
            },
        ]
        self.tickers = [
            {
                "symbol": "BTC_USDT", "lastPrice": "100",
                "bid1": "99.9", "ask1": "100.1",
                "amount24": "2500000", "fundingRate": "0.0001",
                "holdVol": "50000", "riseFallRate": "0.025",
            },
            {
                "symbol": "PAUSED_USDT", "lastPrice": "1",
                "bid1": "0.99", "ask1": "1.01", "amount24": "9000000",
            },
        ]

    def test_only_enabled_usdt_perpetuals_are_eligible(self):
        self.assertTrue(is_active_usdt_perpetual(self.contracts[0]))
        self.assertFalse(is_active_usdt_perpetual(self.contracts[1]))
        self.assertFalse(is_active_usdt_perpetual(self.contracts[2]))
        self.assertFalse(is_active_usdt_perpetual(self.contracts[3]))

    def test_builds_rows_and_calculates_spread(self):
        rows = build_scan_rows(self.contracts, self.tickers)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].symbol, "BTC_USDT")
        self.assertAlmostEqual(float(rows[0].spread_bps), 20.0, places=5)
        self.assertEqual(rows[0].turnover_24h, Decimal("2500000"))

    def test_liquidity_and_spread_filters_are_applied(self):
        rows = build_scan_rows(self.contracts, self.tickers)
        kept = filter_scan_rows(rows, Decimal("1000000"), Decimal("25"))
        rejected = filter_scan_rows(rows, Decimal("3000000"), Decimal("25"))
        self.assertEqual(len(kept), 1)
        self.assertEqual(rejected, [])


if __name__ == "__main__":
    unittest.main()
