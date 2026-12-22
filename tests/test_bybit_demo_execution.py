import unittest
from decimal import Decimal as D
from unittest.mock import patch

from mexc_beast.bybit_demo_execution import BybitDemoExecutionClient, BybitDemoExecutionError


class BybitDemoExecutionClientTests(unittest.TestCase):
    def setUp(self):
        self.client = BybitDemoExecutionClient("demo-key", "demo-secret")

    def test_client_rejects_mainnet_host(self):
        with self.assertRaises(ValueError):
            BybitDemoExecutionClient("key", "secret", base_url="https://api.bybit.com")

    def test_taker_fee_rate_reads_account_specific_rate_from_bybit(self):
        with patch.object(self.client, "_request", return_value={
            "list": [{"symbol": "BTCUSDT", "takerFeeRate": "0.00042"}],
        }) as request:
            self.assertEqual(self.client.get_taker_fee_rate("BTCUSDT"), D("0.00042"))
        self.assertEqual(request.call_args.args[1], "/v5/account/fee-rate")
        self.assertEqual(request.call_args.args[2], {
            "category": "linear", "symbol": "BTCUSDT",
        })
        self.assertEqual(
            self.client.get_taker_fee_rate_source("BTCUSDT"),
            "Bybit account fee-rate endpoint",
        )

    def test_taker_fee_rate_falls_back_to_exchange_execution_fees_when_demo_endpoint_fails(self):
        with patch.object(
            self.client, "_request",
            side_effect=[
                BybitDemoExecutionError("Bybit retCode=10001"),
                {"list": [
                    {"execFee": "0.005", "execValue": "10"},
                    {"execFee": "0.010", "execValue": "20"},
                ]},
            ],
        ) as request:
            self.assertEqual(self.client.get_taker_fee_rate("ETHUSDT"), D("0.0005"))
        self.assertEqual(request.call_count, 2)
        self.assertEqual(request.call_args_list[1].args[1], "/v5/execution/list")
        self.assertEqual(
            self.client.get_taker_fee_rate_source("ETHUSDT"),
            "Bybit execution history weighted effective fee",
        )

    def test_taker_fee_rate_ignores_incomplete_execution_fee_rows(self):
        with patch.object(
            self.client, "_request",
            side_effect=[
                BybitDemoExecutionError("unsupported"),
                {"list": [
                    {"execValue": "100"},
                    {"execFee": "0.001"},
                ]},
            ],
        ):
            self.assertEqual(self.client.get_taker_fee_rate("SOLUSDT"), D("0.0006"))
        self.assertIn(
            "fallback",
            self.client.get_taker_fee_rate_source("SOLUSDT"),
        )

    def test_taker_fee_rate_uses_standard_fallback_only_when_exchange_data_unavailable(self):
        with patch.object(
            self.client, "_request",
            side_effect=[
                BybitDemoExecutionError("unsupported"),
                BybitDemoExecutionError("execution history unavailable"),
            ],
        ):
            self.assertEqual(self.client.get_taker_fee_rate("NEARUSDT"), D("0.0006"))
        self.assertIn(
            "fallback",
            self.client.get_taker_fee_rate_source("NEARUSDT"),
        )

    def test_taker_fee_rate_is_cached_for_position_management_ticks(self):
        with patch.object(self.client, "_request", return_value={
            "list": [{"symbol": "BTCUSDT", "takerFeeRate": "0.0004"}],
        }) as request:
            self.assertEqual(self.client.get_taker_fee_rate("BTCUSDT"), D("0.0004"))
            self.assertEqual(self.client.get_taker_fee_rate("BTCUSDT"), D("0.0004"))
        request.assert_called_once()

    def test_set_leverage_obeys_contract_maximum(self):
        with patch.object(self.client, "_request", return_value={}) as request:
            self.client.set_leverage("BTCUSDT", 20, D("50"))
            self.assertEqual(request.call_args.args[1], "/v5/position/set-leverage")
            self.assertEqual(request.call_args.args[2]["buyLeverage"], "20")
        with self.assertRaises(ValueError):
            self.client.set_leverage("BTCUSDT", 100, D("50"))

    def test_market_entry_attaches_exchange_side_stop_and_target(self):
        with patch.object(self.client, "_request", return_value={"orderId": "demo-order"}) as request:
            result = self.client.place_market_entry(
                symbol="BTCUSDT", side="Buy", quantity=D("0.01"),
                stop_loss=D("99000"), take_profit=D("102000"),
                order_link_id="beast-test-001",
            )
        body = request.call_args.args[2]
        self.assertEqual(result["orderId"], "demo-order")
        self.assertEqual(body["stopLoss"], "99000")
        self.assertEqual(body["takeProfit"], "102000")
        self.assertEqual(body["tpslMode"], "Full")
        self.assertEqual(body["slTriggerBy"], "MarkPrice")

    def test_set_position_protection_repairs_full_mark_price_sl_tp(self):
        with patch.object(self.client, "_request", return_value={"retCode": 0}) as request:
            result = self.client.set_position_protection(
                symbol="BTCUSDT", side="Buy", position_idx=0,
                stop_loss=D("95"), take_profit=D("110"), entry_price=D("100"),
            )
        self.assertEqual(result["retCode"], 0)
        self.assertEqual(request.call_args.args[1], "/v5/position/trading-stop")
        self.assertEqual(request.call_args.args[2]["tpslMode"], "Full")
        self.assertEqual(request.call_args.args[2]["slTriggerBy"], "MarkPrice")
        self.assertEqual(request.call_args.args[2]["tpTriggerBy"], "MarkPrice")
        self.assertEqual(request.call_args.args[2]["stopLoss"], "95")
        self.assertEqual(request.call_args.args[2]["takeProfit"], "110")

    def test_set_position_protection_rejects_levels_on_wrong_side(self):
        with self.assertRaises(ValueError):
            self.client.set_position_protection(
                symbol="BTCUSDT", side="Buy", position_idx=0,
                stop_loss=D("101"), take_profit=D("110"), entry_price=D("100"),
            )
        with self.assertRaises(ValueError):
            self.client.set_position_protection(
                symbol="BTCUSDT", side="Sell", position_idx=0,
                stop_loss=D("90"), take_profit=D("95"), entry_price=D("100"),
            )

    def test_market_entry_rejects_invalid_link_id(self):
        with self.assertRaises(ValueError):
            self.client.place_market_entry(
                symbol="BTCUSDT", side="Buy", quantity=D("0.01"),
                stop_loss=D("90"), take_profit=D("110"),
                order_link_id="bad id with spaces",
            )


    def test_open_orders_only_returns_active_entry_orders(self):
        with patch.object(self.client, "_request", return_value={"list": []}) as request:
            self.client.get_open_orders()
        self.assertEqual(request.call_args.args[1], "/v5/order/realtime")
        self.assertEqual(request.call_args.args[2]["orderFilter"], "Order")
        self.assertEqual(request.call_args.args[2]["openOnly"], "0")

    def test_get_order_status_queries_exact_order(self):
        expected = {"orderId": "demo-order", "orderStatus": "Filled",
                    "cumExecQty": "0.01", "avgPrice": "100"}
        with patch.object(self.client, "_request", return_value={"list": [expected]}) as request:
            result = self.client.get_order_status("BTCUSDT", "demo-order")
        self.assertEqual(result, expected)
        self.assertEqual(request.call_args.args[2]["orderId"], "demo-order")

    def test_get_order_status_falls_back_to_exact_history_order_id(self):
        expected = {"orderId": "close-order", "symbol": "BTCUSDT",
                    "orderStatus": "Filled", "cumExecQty": "0.01"}
        with patch.object(self.client, "_request",
                          side_effect=[{"list": []}, {"list": [expected]}]) as request:
            result = self.client.get_order_status("BTCUSDT", "close-order")
        self.assertEqual(result, expected)
        self.assertEqual(request.call_count, 2)
        self.assertEqual(request.call_args_list[1].args[1], "/v5/order/history")
        self.assertEqual(request.call_args_list[1].args[2]["orderId"], "close-order")

    def test_order_link_reconciliation_checks_realtime_then_history(self):
        expected = {"orderLinkId": "beast-restart-1", "orderStatus": "Filled",
                    "cumExecQty": "0.01"}
        with patch.object(self.client, "_request",
                          side_effect=[{"list": []}, {"list": [expected]}]) as request:
            result = self.client.get_order_status_by_link_id("BTCUSDT", "beast-restart-1")
        self.assertEqual(result, expected)
        self.assertEqual(request.call_count, 2)
        self.assertEqual(request.call_args_list[0].args[2]["orderLinkId"], "beast-restart-1")
        self.assertEqual(request.call_args_list[1].args[1], "/v5/order/history")

    def test_order_link_reconciliation_returns_realtime_match(self):
        expected = {"orderLinkId": "beast-restart-2", "orderStatus": "New"}
        with patch.object(self.client, "_request", return_value={"list": [expected]}) as request:
            result = self.client.get_order_status_by_link_id("ETHUSDT", "beast-restart-2")
        self.assertEqual(result, expected)
        request.assert_called_once()

    def test_order_link_reconciliation_fails_closed_when_not_visible(self):
        with patch.object(self.client, "_request", side_effect=[{"list": []}, {"list": []}]):
            with self.assertRaisesRegex(RuntimeError, "not yet visible"):
                self.client.get_order_status_by_link_id("BTCUSDT", "beast-restart-3")

    def test_order_link_reconciliation_rejects_invalid_identifiers(self):
        with self.assertRaises(ValueError):
            self.client.get_order_status_by_link_id("BTCUSD", "beast-1")
        with self.assertRaises(ValueError):
            self.client.get_order_status_by_link_id("BTCUSDT", "bad link")

    def test_wallet_balance_separates_account_usd_from_usdt_coin_values(self):
        response = {"list": [{
            "totalEquity": "146698.30",
            "totalWalletBalance": "146500.00",
            "totalAvailableBalance": "50221.71",
            "coin": [{
                "coin": "USDT", "equity": "50019.43",
                "walletBalance": "50010.00", "unrealisedPnl": "9.43",
            }],
        }]}
        with patch.object(self.client, "_request", return_value=response):
            result = self.client.get_wallet_balance()
        self.assertEqual(result["equity"], D("146698.30"))
        self.assertEqual(result["available_balance"], D("50221.71"))
        self.assertEqual(result["usdt_equity"], D("50019.43"))
        self.assertEqual(result["usdt_wallet_balance"], D("50010.00"))
        self.assertEqual(result["account_equity_usd"], D("146698.30"))

    def test_wallet_balance_rejects_missing_account_wide_fields(self):
        response = {"list": [{
            "coin": [{"coin": "USDT", "equity": "50000", "walletBalance": "50000"}],
        }]}
        with patch.object(self.client, "_request", return_value=response):
            with self.assertRaises(RuntimeError):
                self.client.get_wallet_balance()

    def test_wallet_balance_rejects_inconsistent_available_usd(self):
        response = {"list": [{
            "totalEquity": "100", "totalWalletBalance": "100",
            "totalAvailableBalance": "200",
            "coin": [{"coin": "USDT", "equity": "100", "walletBalance": "100"}],
        }]}
        with patch.object(self.client, "_request", return_value=response):
            with self.assertRaises(RuntimeError):
                self.client.get_wallet_balance()

    def test_order_history_is_read_only_and_scoped_to_linear_usdt(self):
        expected = [{"symbol": "BTCUSDT", "orderStatus": "Filled"}]
        with patch.object(self.client, "_request", return_value={"list": expected}) as request:
            result = self.client.get_order_history(symbol="BTCUSDT", limit=10)
        self.assertEqual(result, expected)
        self.assertEqual(request.call_args.args[1], "/v5/order/history")
        self.assertEqual(request.call_args.args[2]["category"], "linear")
        self.assertEqual(request.call_args.args[2]["settleCoin"], "USDT")
        self.assertEqual(request.call_args.args[2]["limit"], "10")

    def test_execution_history_returns_exchange_fee_records(self):
        expected = [{"symbol": "BTCUSDT", "execFee": "0.01"}]
        with patch.object(self.client, "_request", return_value={"list": expected}) as request:
            result = self.client.get_execution_history(limit=25)
        self.assertEqual(result, expected)
        self.assertEqual(request.call_args.args[1], "/v5/execution/list")
        self.assertEqual(request.call_args.args[2]["limit"], "25")

    def test_history_rejects_invalid_limit_and_non_usdt_symbol(self):
        with self.assertRaises(ValueError):
            self.client.get_order_history(limit=51)
        with self.assertRaises(ValueError):
            self.client.get_execution_history(symbol="BTCUSD")

    def test_closed_pnl_history_uses_exchange_endpoint_and_is_read_only(self):
        expected = [{"symbol": "BTCUSDT", "closedPnl": "12.34"}]
        with patch.object(self.client, "_request", return_value={"list": expected}) as request:
            result = self.client.get_closed_pnl_history(symbol="BTCUSDT", limit=20)
        self.assertEqual(result, expected)
        self.assertEqual(request.call_args.args[1], "/v5/position/closed-pnl")
        self.assertEqual(request.call_args.args[2],
                         {"category": "linear", "limit": "20", "symbol": "BTCUSDT"})

    def test_funding_transaction_history_reads_unified_linear_settlements(self):
        expected = [{
            "type": "SETTLEMENT", "symbol": "BTCUSDT",
            "funding": "-0.0123", "fee": "0", "cashFlow": "-0.0123",
        }]
        with patch.object(self.client, "_request", return_value={"list": expected}) as request:
            result = self.client.get_funding_transaction_history(limit=25)
        self.assertEqual(result, expected)
        self.assertEqual(request.call_args.args[1], "/v5/account/transaction-log")
        self.assertEqual(request.call_args.args[2], {
            "accountType": "UNIFIED", "category": "linear",
            "type": "SETTLEMENT", "limit": "25",
        })

    def test_funding_transaction_history_rejects_invalid_limit(self):
        with self.assertRaises(ValueError):
            self.client.get_funding_transaction_history(limit=0)

    def test_funding_transaction_history_rejects_malformed_response(self):
        with patch.object(self.client, "_request", return_value={"list": "bad"}):
            with self.assertRaisesRegex(RuntimeError, "Invalid funding transaction-log"):
                self.client.get_funding_transaction_history()

    def test_protective_history_queries_both_bybit_filters_and_deduplicates(self):
        tpsl = {"orderId": "tp-1", "orderStatus": "Deactivated", "createdTime": "2"}
        stop = {"orderId": "sl-1", "orderStatus": "Filled", "createdTime": "1"}
        with patch.object(self.client, "_request",
                          side_effect=[{"list": [tpsl]}, {"list": [stop]}]) as request:
            result = self.client.get_protective_order_history(limit=10)
        self.assertEqual({row["orderId"] for row in result}, {"tp-1", "sl-1"})
        self.assertEqual(request.call_count, 2)
        self.assertEqual(request.call_args_list[0].args[2]["orderFilter"], "tpslOrder")
        self.assertEqual(request.call_args_list[1].args[2]["orderFilter"], "StopOrder")

    def test_active_protective_orders_query_both_filters(self):
        tp = {"orderId": "tp-1", "triggerPrice": "105"}
        sl = {"orderId": "sl-1", "triggerPrice": "95"}
        with patch.object(self.client, "_request",
                          side_effect=[{"list": [tp]}, {"list": [sl]}]) as request:
            result = self.client.get_active_protective_orders(symbol="BTCUSDT")
        self.assertEqual({row["orderId"] for row in result}, {"tp-1", "sl-1"})
        self.assertEqual(request.call_count, 2)
        self.assertEqual(request.call_args_list[0].args[2]["symbol"], "BTCUSDT")

    def test_close_is_reduce_only_and_uses_opposite_side(self):
        position = {"symbol": "BTCUSDT", "side": "Buy", "size": "0.01", "positionIdx": 0}
        with patch.object(self.client, "_request", return_value={}) as request:
            self.client.close_position_market(position)
        body = request.call_args.args[2]
        self.assertEqual(body["side"], "Sell")
        self.assertTrue(body["reduceOnly"])


if __name__ == "__main__":
    unittest.main()
