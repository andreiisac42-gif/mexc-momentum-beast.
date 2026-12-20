import unittest
from unittest.mock import Mock

from mexc_beast.exchange.mexc.public_client import MexcPublicClient


class PublicClientCacheTests(unittest.TestCase):
    def setUp(self):
        self.client = MexcPublicClient("https://example.invalid")
        self.payload = {
            "time": [100, 160],
            "open": ["1", "1"],
            "high": ["2", "2"],
            "low": ["0.5", "0.5"],
            "close": ["1.5", "1.5"],
            "vol": ["10", "12"],
        }
        self.client._get = Mock(return_value=self.payload)

    def test_live_klines_are_cached_per_symbol_and_interval(self):
        first = self.client.get_klines("BTC_USDT", "Min1")
        second = self.client.get_klines("BTC_USDT", "Min1")
        self.assertIs(first, second)
        self.client.get_klines("ETH_USDT", "Min1")
        self.client.get_klines("BTC_USDT", "Min5")
        self.assertEqual(self.client._get.call_count, 3)

    def test_explicit_historical_ranges_are_never_cached(self):
        self.client.get_klines("BTC_USDT", "Min1", start=60, end=120)
        self.client.get_klines("BTC_USDT", "Min1", start=60, end=120)
        self.assertEqual(self.client._get.call_count, 2)

    def test_tickers_are_cached_for_fifteen_seconds(self):
        with __import__("unittest").mock.patch(
            "mexc_beast.exchange.mexc.public_client.time.monotonic",
            side_effect=[100.0, 100.1, 116.0, 116.1],
        ):
            self.client._get = Mock(return_value=[])
            self.client.get_tickers()
            self.client.get_tickers()
            self.client.get_tickers()
        self.assertEqual(self.client._get.call_count, 2)

    def test_contracts_and_tickers_have_separate_cache_keys(self):
        self.client._get = Mock(side_effect=[[], []])
        self.client.get_contracts()
        self.client.get_contracts()
        self.client.get_tickers()
        self.client.get_tickers()
        self.assertEqual(self.client._get.call_count, 2)


if __name__ == "__main__":
    unittest.main()
