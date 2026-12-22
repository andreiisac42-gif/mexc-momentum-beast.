import unittest
from datetime import datetime, timezone
from email.utils import format_datetime
from unittest.mock import MagicMock, Mock, patch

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

    def test_tickers_are_cached_for_forty_five_seconds(self):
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
        # Use a real client here: setUp replaces _get with a market-data stub.
        client = MexcPublicClient("https://example.invalid")
        response = MagicMock()
        response.__enter__.return_value = response
        response.read.return_value = (
            b'{"success": false, "code": 510, "message": "Requests are too frequent"}'
        )
        with patch(
            "mexc_beast.exchange.mexc.public_client.urlopen",
            return_value=response,
        ) as urlopen:
            with self.assertRaisesRegex(Exception, "code=510"):
                client._get("/api/v1/contract/ticker")
            with self.assertRaisesRegex(Exception, "cooldown active"):
                client._get("/api/v1/contract/kline/BTC_USDT?interval=Min1")
        self.assertEqual(urlopen.call_count, 1)

    def test_server_clock_uses_http_date_instead_of_device_clock(self):
        response = MagicMock()
        server_time = datetime(2026, 12, 21, 12, 0, 0, tzinfo=timezone.utc)
        response.headers.get.return_value = format_datetime(server_time, usegmt=True)
        with patch("mexc_beast.exchange.mexc.public_client.time.time", return_value=server_time.timestamp() - 180):
            self.client._observe_server_date(response)
        with patch("mexc_beast.exchange.mexc.public_client.time.time", return_value=server_time.timestamp() - 179):
            self.assertEqual(self.client.server_now_seconds(), int(server_time.timestamp()) + 1)

    def test_server_clock_falls_back_to_local_time_without_date_header(self):
        with patch("mexc_beast.exchange.mexc.public_client.time.time", return_value=1_800_000_000):
            self.assertEqual(self.client.server_now_seconds(), 1_800_000_000)

    def test_contracts_and_tickers_have_separate_cache_keys(self):
        self.client._get = Mock(side_effect=[[], []])
        self.client.get_contracts()
        self.client.get_contracts()
        self.client.get_tickers()
        self.client.get_tickers()
        self.assertEqual(self.client._get.call_count, 2)


if __name__ == "__main__":
    unittest.main()
