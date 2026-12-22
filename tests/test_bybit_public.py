import unittest
from decimal import Decimal as D
from unittest.mock import patch

from mexc_beast.exchange.bybit_public import (
    BybitPublicAPIError, BybitPublicClient,
)


class BybitPublicClientTests(unittest.TestCase):
    def setUp(self):
        self.client = BybitPublicClient()

    def test_only_official_hosts_are_allowed(self):
        with self.assertRaises(ValueError):
            BybitPublicClient("https://example.com")

    def test_instruments_keep_only_trading_usdt_perpetuals(self):
        payload = {"list": [
            {"symbol": "BTCUSDT", "baseCoin": "BTC", "quoteCoin": "USDT",
             "status": "Trading", "contractType": "LinearPerpetual",
             "lotSizeFilter": {"qtyStep": "0.001", "minOrderQty": "0.001",
                               "minNotionalValue": "5"},
             "priceFilter": {"tickSize": "0.1"}},
            {"symbol": "ETHUSDC", "baseCoin": "ETH", "quoteCoin": "USDC",
             "status": "Trading", "contractType": "LinearPerpetual",
             "lotSizeFilter": {"qtyStep": "0.01", "minOrderQty": "0.01"},
             "priceFilter": {"tickSize": "0.01"}},
        ]}
        with patch.object(self.client, "_get", return_value=payload):
            rows = self.client.get_instruments()
        self.assertEqual([row.symbol for row in rows], ["BTCUSDT"])
        self.assertEqual(rows[0].min_notional, D("5"))

    def test_risk_limits_are_sorted_and_parsed_for_symbol(self):
        payload = {"list": [
            {"id": 2, "symbol": "BTCUSDT", "riskLimitValue": "200000",
             "maxLeverage": "8"},
            {"id": 1, "symbol": "BTCUSDT", "riskLimitValue": "100000",
             "maxLeverage": "10"},
        ]}
        with patch.object(self.client, "_get", return_value=payload) as request:
            tiers = self.client.get_risk_limits("BTCUSDT")
        self.assertEqual(request.call_args.args[0], "/v5/market/risk-limit")
        self.assertEqual(request.call_args.args[1], {"category": "linear", "symbol": "BTCUSDT"})
        self.assertEqual([tier["risk_limit_value"] for tier in tiers],
                         [D("100000"), D("200000")])
        self.assertEqual(tiers[1]["max_leverage"], D("8"))

    def test_risk_limits_cap_exchange_leverage_at_hard_100x_limit(self):
        payload = {"list": [
            {"id": 1, "symbol": "BTCUSDT", "riskLimitValue": "50000",
             "maxLeverage": "200"},
            {"id": 2, "symbol": "BTCUSDT", "riskLimitValue": "100000",
             "maxLeverage": "125"},
            {"id": 3, "symbol": "BTCUSDT", "riskLimitValue": "200000",
             "maxLeverage": "80"},
        ]}
        with patch.object(self.client, "_get", return_value=payload):
            tiers = self.client.get_risk_limits("BTCUSDT")
        self.assertEqual([tier["max_leverage"] for tier in tiers],
                         [D("100"), D("100"), D("80")])
        self.assertEqual([tier["exchange_max_leverage"] for tier in tiers],
                         [D("200"), D("125"), D("80")])

    def test_risk_limits_reject_mismatched_symbol_rows(self):
        payload = {"list": [
            {"id": 1, "symbol": "ETHUSDT", "riskLimitValue": "100000",
             "maxLeverage": "10"},
        ]}
        with patch.object(self.client, "_get", return_value=payload):
            with self.assertRaises(BybitPublicAPIError):
                self.client.get_risk_limits("BTCUSDT")

    def test_klines_are_sorted_and_open_candle_is_excluded(self):
        # 1-minute candles; the second row is still forming at now_ms.
        payload = {"list": [
            ["1700000060000", "101", "103", "100", "102", "4", "408"],
            ["1700000000000", "99", "102", "98", "101", "3", "300"],
        ]}
        with patch.object(self.client, "_get", return_value=payload):
            rows = self.client.get_klines("BTCUSDT", "1", now_ms=1700000120000)
        self.assertEqual([row.timestamp_ms for row in rows],
                         [1700000000000, 1700000060000])

    def test_klines_reject_duplicate_timestamps(self):
        row = ["1700000000000", "99", "102", "98", "101", "3", "300"]
        with patch.object(self.client, "_get", return_value={"list": [row, row]}):
            with self.assertRaises(BybitPublicAPIError):
                self.client.get_klines("BTCUSDT", now_ms=1700001000000)

    def test_invalid_ohlc_is_rejected(self):
        row = ["1700000000000", "99", "98", "97", "101", "3", "300"]
        with patch.object(self.client, "_get", return_value={"list": [row]}):
            with self.assertRaises(BybitPublicAPIError):
                self.client.get_klines("BTCUSDT", now_ms=1700001000000)

    def test_order_book_rejects_crossed_market(self):
        payload = {"ts": 1700000000000,
                   "b": [["101", "2"]], "a": [["100", "3"]]}
        with patch.object(self.client, "_get", return_value=payload):
            with self.assertRaises(BybitPublicAPIError):
                self.client.get_order_book("BTCUSDT")

    def test_order_book_returns_decimal_levels(self):
        payload = {"ts": 1700000000000,
                   "b": [["99", "2"]], "a": [["101", "3"]]}
        with patch.object(self.client, "_get", return_value=payload):
            book = self.client.get_order_book("BTCUSDT")
        self.assertEqual(book.bids[0], (D("99"), D("2")))
        self.assertEqual(book.asks[0], (D("101"), D("3")))

    def test_bad_api_response_is_rejected(self):
        with patch.object(self.client, "_get",
                          side_effect=BybitPublicAPIError("Bybit rejected")):
            with self.assertRaises(BybitPublicAPIError):
                self.client.get_tickers()


if __name__ == "__main__":
    unittest.main()
