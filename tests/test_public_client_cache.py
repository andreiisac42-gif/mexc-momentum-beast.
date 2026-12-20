import unittest
from io import BytesIO
from urllib.error import HTTPError
from unittest.mock import Mock, patch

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
        with patch(
            "mexc_beast.exchange.mexc.public_client.time.monotonic",
            side_effect=[100.0, 100.1, 100.2, 146.0, 146.1],
        ):
            self.client._get = Mock(return_value=[])
            self.client.get_tickers()
            self.client.get_tickers()
            self.client.get_tickers()
        self.assertEqual(self.client._get.call_count, 2)

    def test_rate_limit_cooldown_fails_fast_without_more_http_requests(self):
        error = HTTPError(
            "https://example.invalid/api/v1/contract/ticker",
            429,
            "Too Many Requests",
            None,
            BytesIO(b'{"success": false, "code": 510, "message": "Requests are too frequent"}'),
        )
        with patch(
            "mexc_beast.exchange.mexc.public_client.urlopen",
            side_effect=error,
        ) as urlopen:
            with self.assertRaisesRegex(Exception, "code=510"):
                self.client._get("/api/v1/contract/ticker")
            with self.assertRaisesRegex(Exception, "cooldown active"):
                self.client._get("/api/v1/contract/kline/BTC_USDT?interval=Min1")
        self.assertEqual(urlopen.call_count, 1)

    def test_contracts_and_tickers_have_separate_cache_keys(self):
        self.client._get = Mock(side_effect=[[], []])
        self.client.get_contracts()
        self.client.get_contracts()
        self.client.get_tickers()
        self.client.get_tickers()
        self.assertEqual(self.client._get.call_count, 2)


if __name__ == "__main__":
    unittest.main()
