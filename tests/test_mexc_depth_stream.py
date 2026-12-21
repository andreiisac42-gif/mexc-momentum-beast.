import unittest
from unittest.mock import Mock

from mexc_beast.exchange.mexc.public_client import MexcPublicClient, MexcPublicAPIError
from mexc_beast.exchange.mexc.depth_stream import MexcDepthBookFeed, MexcDepthStream
from mexc_beast.market.order_book import OrderBook


class MexcDepthSnapshotTests(unittest.TestCase):
    def test_depth_snapshot_uses_public_futures_endpoint(self):
        client = MexcPublicClient("https://api.mexc.com")
        client._get = Mock(return_value={
            "version": 12,
            "timestamp": 1_700_000_000_000,
            "bids": [[100, 5, 2]],
            "asks": [[101, 6, 3]],
        })
        result = client.get_order_book_depth("BTC_USDT")
        client._get.assert_called_once_with(
            "/api/v1/contract/depth/BTC_USDT?limit=1000"
        )
        self.assertEqual(result["version"], 12)

    def test_invalid_symbol_is_rejected_before_request(self):
        client = MexcPublicClient("https://api.mexc.com")
        client._get = Mock()
        with self.assertRaises(ValueError):
            client.get_order_book_depth("../private/order")
        client._get.assert_not_called()

    def test_depth_limit_is_bounded(self):
        client = MexcPublicClient("https://api.mexc.com")
        client._get = Mock()
        with self.assertRaises(ValueError):
            client.get_order_book_depth("BTC_USDT", limit=5000)
        client._get.assert_not_called()


class MexcDepthStreamConfigTests(unittest.TestCase):
    def test_symbols_are_normalized_and_deduplicated(self):
        stream = MexcDepthStream(
            client=MexcPublicClient("https://api.mexc.com"),
            symbols=["btc_usdt", "BTC_USDT", "ETH_USDT"],
        )
        self.assertEqual(stream.symbols, ["BTC_USDT", "ETH_USDT"])

    def test_invalid_symbol_is_rejected(self):
        with self.assertRaises(ValueError):
            MexcDepthStream(
                client=MexcPublicClient("https://api.mexc.com"),
                symbols=["BTC/USDT"],
            )

    def test_more_than_twenty_symbols_is_rejected(self):
        symbols = [f"COIN{i}_USDT" for i in range(21)]
        with self.assertRaises(ValueError):
            MexcDepthStream(
                client=MexcPublicClient("https://api.mexc.com"),
                symbols=symbols,
            )


    def test_rate_limit_response_activates_shared_depth_cooldown(self):
        from unittest.mock import patch
        client = MexcPublicClient("https://api.mexc.com")
        client._get = Mock(side_effect=MexcPublicAPIError(
            "MEXC rejected depth: code=510, message=Endpoint rate limit exceeded"
        ))
        with patch("mexc_beast.exchange.mexc.public_client.time.monotonic",
                   side_effect=[100.0, 100.0, 100.0]):
            with self.assertRaises(MexcPublicAPIError):
                client.get_order_book_depth("BTC_USDT")
        self.assertEqual(client._depth_cooldown_until, 108.0)
        self.assertEqual(client._depth_next_request, 108.0)


class MexcDepthBookFeedTests(unittest.TestCase):
    def _book(self, received_ms=1_700_000_000_000):
        book = OrderBook('BTC_USDT', stale_after_ms=2_000)
        book.load_snapshot({
            'symbol': 'BTC_USDT',
            'data': {
                'version': 10, 'timestamp': received_ms,
                'bids': [[100, 2]], 'asks': [[101, 3]],
            },
        }, received_at_ms=received_ms)
        return book

    def test_returns_only_fresh_detached_book_copy(self):
        feed = MexcDepthBookFeed(MexcPublicClient('https://api.mexc.com'))
        feed._store_book(self._book())
        first = feed.get_book('BTC_USDT', now_ms=1_700_000_000_500)
        self.assertIsNotNone(first)
        first.bids.clear()
        second = feed.get_book('BTC_USDT', now_ms=1_700_000_000_500)
        self.assertIsNotNone(second)
        self.assertTrue(second.bids)
        self.assertIsNone(feed.get_book('BTC_USDT', now_ms=1_700_000_003_000))

    def test_missing_symbol_returns_none(self):
        feed = MexcDepthBookFeed(MexcPublicClient('https://api.mexc.com'))
        self.assertIsNone(feed.get_book('ETH_USDT', now_ms=1_700_000_000_500))

    def test_callback_failure_is_diagnostic_and_does_not_discard_book(self):
        def broken_callback(book):
            raise OSError('journal disk unavailable')
        feed = MexcDepthBookFeed(
            MexcPublicClient('https://api.mexc.com'), on_book_update=broken_callback
        )
        feed._store_book(self._book())
        self.assertIn('journal disk unavailable', feed.last_error)
        self.assertIsNotNone(feed.get_book('BTC_USDT', now_ms=1_700_000_000_500))

if __name__ == "__main__":
    unittest.main()
