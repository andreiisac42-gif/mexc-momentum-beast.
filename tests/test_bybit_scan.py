import unittest
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import patch

from mexc_beast.bybit_scan import scan_bybit
from mexc_beast.strategies.multitimeframe import MomentumEvaluation, MomentumSignal


class FakeClient:
    def get_instruments(self):
        return [SimpleNamespace(symbol="BTCUSDT")]

    def get_tickers(self):
        return [{"symbol": "BTCUSDT", "lastPrice": "50000",
                 "bid1Price": "49999", "ask1Price": "50001",
                 "turnover24h": "90000000"}]


class BybitScanTests(unittest.TestCase):
    def test_filters_unlisted_and_illiquid_tickers(self):
        client = FakeClient()
        client.get_tickers = lambda: FakeClient.get_tickers(client) + [
            {"symbol": "UNKNOWNUSDT", "lastPrice": "1", "bid1Price": "1",
             "ask1Price": "1.01", "turnover24h": "999999999"},
            {"symbol": "BTCUSDT", "lastPrice": "1", "bid1Price": "1.1",
             "ask1Price": "1.0", "turnover24h": "999999999"},
        ]
        with patch("mexc_beast.bybit_scan.evaluate_momentum",
                   return_value=MomentumEvaluation(None, ("NO_SIGNAL",))):
            rows = scan_bybit(client, now_seconds=1_800_000_000,
                              fetch_klines=lambda *args: [])
        self.assertEqual([row.symbol for row in rows], ["BTCUSDT"])

    def test_invalid_limit_is_rejected(self):
        with self.assertRaises(ValueError):
            scan_bybit(FakeClient(), limit=0)

    def test_scanner_accepts_bounded_limit_of_40(self):
        client = FakeClient()
        symbols = [f"COIN{i}USDT" for i in range(21)]
        client.get_instruments = lambda: [
            SimpleNamespace(symbol=symbol) for symbol in symbols
        ]
        client.get_tickers = lambda: [
            {"symbol": symbol, "lastPrice": "10", "bid1Price": "9.999",
             "ask1Price": "10.001", "turnover24h": "90000000"}
            for symbol in symbols
        ]
        with patch("mexc_beast.bybit_scan.evaluate_momentum",
                   return_value=MomentumEvaluation(None, ("NO_SIGNAL",))):
            rows = scan_bybit(
                client, limit=40, now_seconds=1_800_000_000,
                fetch_klines=lambda *args: [],
            )
        self.assertEqual(len(rows), 21)

    def test_limit_above_40_is_rejected(self):
        with self.assertRaises(ValueError):
            scan_bybit(FakeClient(), limit=41)

    def test_watched_open_position_is_scanned_even_if_outside_entry_liquidity_filter(self):
        client = FakeClient()
        client.get_tickers = lambda: [{
            "symbol": "BTCUSDT", "lastPrice": "50000",
            "bid1Price": "49990", "ask1Price": "50010",
            "turnover24h": "1000",
        }]
        with patch("mexc_beast.bybit_scan.evaluate_momentum",
                   return_value=MomentumEvaluation(None, ("NO_SIGNAL",))):
            rows = scan_bybit(
                client, now_seconds=1_800_000_000,
                fetch_klines=lambda *args: [], watch_symbols={"BTCUSDT"},
            )
        self.assertEqual([row.symbol for row in rows], ["BTCUSDT"])

    def test_scanner_exposes_closed_minute_candles_for_shadow_learning(self):
        candle = type("CandleRow", (), {
            "timestamp_ms": 1_700_000_000_000,
            "open": D("50000"), "high": D("50100"),
            "low": D("49900"), "close": D("50050"),
            "volume": D("10"), "turnover": D("500000"),
        })()
        def fetch(symbol, interval, limit):
            return [candle] if interval == "1" else []
        with patch("mexc_beast.bybit_scan.evaluate_momentum",
                   return_value=MomentumEvaluation(None, ("NO_SIGNAL",))):
            rows = scan_bybit(
                FakeClient(), now_seconds=1_800_000_000,
                fetch_klines=fetch,
            )
        self.assertEqual(len(rows[0].candles_1m), 1)
        self.assertEqual(rows[0].candles_1m[0].timestamp, 1_700_000_000)

    def test_market_data_errors_are_reported_without_crashing_scan(self):
        def fail(*args, **kwargs):
            raise TimeoutError("network timeout")
        rows = scan_bybit(FakeClient(), now_seconds=1_800_000_000,
                          fetch_klines=fail)
        self.assertEqual(len(rows), 1)
        self.assertIsNone(rows[0].signal)
        self.assertTrue(rows[0].rejection[0].startswith("MARKET_DATA_ERROR:"))


if __name__ == "__main__":
    unittest.main()
