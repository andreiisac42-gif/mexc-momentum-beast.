import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from mexc_beast.paper.engine import PaperTradingEngine
from mexc_beast.paper.execution import ExecutionQuote
from mexc_beast.paper.live import run_paper_cycle
from mexc_beast.market.order_book import OrderBook
from mexc_beast.paper.portfolio import PaperPortfolio
from mexc_beast.exchange.mexc.public_client import MexcPublicAPIError
from mexc_beast.strategies.multitimeframe import MomentumSignal, TimeframeMomentum

NOW = 1_800_000_000_000


class FakeClient:
    def __init__(self, contract_override=None):
        contract = {
            "symbol": "BTC_USDT", "state": 0, "futureType": 1, "type": 1,
            "quoteCoin": "USDT", "settleCoin": "USDT",
            "contractSize": "0.0001", "minVol": "1", "volUnit": "1",
            "maxVol": "1000000",
        }
        if contract_override:
            contract.update(contract_override)
        self.contracts = [contract]

    def get_contracts(self):
        return self.contracts

    def get_tickers(self):
        return [{"symbol": "BTC_USDT", "lastPrice": "100.1", "bid1": "100",
                 "ask1": "100.2", "amount24": "1000000",
                 "fundingRate": "0", "holdVol": "1000",
                 "riseFallRate": "0.01"}]

    def get_klines(self, symbol, interval):
        raise AssertionError("K-lines are patched in this unit test")

    def get_order_book_depth(self, symbol, limit=1000):
        return {"data": {"version": 1, "timestamp": NOW,
                         "bids": [["100", "10000"]],
                         "asks": [["100.2", "5000"]]}}

    def get_funding_rate_history(self, symbol, page_num=1, page_size=1000):
        return {"totalCount": 1, "resultList": [
            {"symbol": symbol, "fundingRate": "0.001", "settleTime": NOW + 100}
        ]}


def fake_scan(with_signal=True, with_rejection=False):
    frames = tuple(TimeframeMomentum(x, Decimal("0.5"), "LONG", True)
                   for x in ("Min1", "Min5", "Min15", "Min60"))
    sig = MomentumSignal("BTC_USDT", "LONG", 95, frames, Decimal("2"),
                         ("ALL_TIMEFRAMES_ALIGNED",))
    item = SimpleNamespace(symbol="BTC_USDT", signal=sig, rejection_reasons=())
    rejected = SimpleNamespace(
        symbol="BTC_USDT", signal=None,
        rejection_reasons=("VOLUME_RATIO_BELOW_MINIMUM",),
    )
    items = (item,) if with_signal else ((rejected,) if with_rejection else ())
    return SimpleNamespace(signals=(item,) if with_signal else (), items=items)


class PaperLiveCycleTests(unittest.TestCase):
    def test_public_cycle_opens_position_when_all_gates_pass(self):
        client = FakeClient()
        engine = PaperTradingEngine(PaperPortfolio(Decimal("1000")))
        with patch("mexc_beast.paper.live.scan_momentum_candidates",
                   return_value=fake_scan()):
            result = run_paper_cycle(client, engine, now_ms=NOW)
        self.assertEqual(result.active_contracts, 1)
        self.assertEqual(result.momentum_signals, 1)
        self.assertTrue(result.decisions[0][1].accepted)

    def test_missing_contract_size_rejects_symbol(self):
        client = FakeClient({"contractSize": None})
        engine = PaperTradingEngine(PaperPortfolio(Decimal("1000")))
        with patch("mexc_beast.paper.live.scan_momentum_candidates",
                   return_value=fake_scan()):
            result = run_paper_cycle(client, engine, now_ms=NOW)
        self.assertFalse(result.decisions[0][1].accepted)
        self.assertIn("MARKET_INPUT_REJECTED", result.decisions[0][1].reason)

    def test_existing_position_is_managed_before_new_entries(self):
        portfolio = PaperPortfolio(Decimal("1000"))
        portfolio.open_position(ExecutionQuote("BTC_USDT", Decimal("100"), Decimal("100.2"), NOW,
            Decimal("100000"), Decimal("100000"), True), direction="LONG",
            quantity_base=Decimal("1"), leverage=Decimal("2"), now_ms=NOW)
        engine = PaperTradingEngine(portfolio)
        with patch("mexc_beast.paper.live.scan_momentum_candidates", return_value=fake_scan(False)):
            result = run_paper_cycle(FakeClient(), engine, now_ms=NOW + 14_400_001)
        self.assertEqual(result.exit_decisions, ())
        self.assertEqual(len(portfolio.positions), 1)
        self.assertEqual(len(portfolio.closed_trades), 0)
        position = next(iter(portfolio.positions.values()))
        self.assertLess(position.funding_total, Decimal("0"))

    def test_each_exit_quote_is_managed_before_the_next_rest_fetch(self):
        class MultiPositionClient(FakeClient):
            def get_contracts(self):
                rows = super().get_contracts()
                rows.append({
                    "symbol": "ETH_USDT", "state": 0, "futureType": 1, "type": 1,
                    "quoteCoin": "USDT", "settleCoin": "USDT",
                    "contractSize": "0.0001", "minVol": "1", "volUnit": "1",
                    "maxVol": "1000000",
                })
                return rows

        portfolio = PaperPortfolio(Decimal("1000"))
        for symbol in ("BTC_USDT", "ETH_USDT"):
            portfolio.open_position(
                ExecutionQuote(symbol, Decimal("100"), Decimal("100.2"), NOW,
                               Decimal("100000"), Decimal("100000"), True),
                direction="LONG", quantity_base=Decimal("1"),
                leverage=Decimal("2"), now_ms=NOW,
            )
        engine = PaperTradingEngine(portfolio)
        # The second REST depth request takes five seconds. The first quote
        # must already have been evaluated, rather than aging in a batch.
        clock = [
            (NOW + 14_400_001) / 1000, (NOW + 14_400_001) / 1000,
            (NOW + 14_405_001) / 1000, (NOW + 14_405_001) / 1000,
            (NOW + 14_405_001) / 1000, (NOW + 14_405_001) / 1000,
        ]
        with patch("mexc_beast.paper.live.time.time", side_effect=clock):
            with patch("mexc_beast.paper.live.scan_momentum_candidates",
                       return_value=fake_scan(False)):
                result = run_paper_cycle(
                    MultiPositionClient(), engine, now_ms=NOW + 14_400_001,
                )
        self.assertEqual(len(portfolio.positions), 2)
        self.assertEqual(len(portfolio.closed_trades), 0)
        self.assertTrue(all(p.mark_price == Decimal("100.1")
                            for p in portfolio.positions.values()))
        self.assertFalse(any("STALE_EXIT_QUOTE" in item.reason
                             for item in result.exit_decisions))

    def test_missing_funding_history_blocks_new_entries_but_keeps_position(self):
        class FundingUnavailableClient(FakeClient):
            def get_funding_rate_history(self, symbol, page_num=1, page_size=1000):
                raise MexcPublicAPIError("funding endpoint unavailable")
        portfolio = PaperPortfolio(Decimal("1000"))
        portfolio.open_position(ExecutionQuote("BTC_USDT", Decimal("100"), Decimal("100.2"), NOW,
            Decimal("100000"), Decimal("100000"), True), direction="LONG",
            quantity_base=Decimal("1"), leverage=Decimal("2"), now_ms=NOW)
        engine = PaperTradingEngine(portfolio)
        with patch("mexc_beast.paper.live.scan_momentum_candidates", return_value=fake_scan(True)) as scan:
            result = run_paper_cycle(FundingUnavailableClient(), engine, now_ms=NOW + 1000)
        self.assertEqual(result.decisions, ())
        self.assertTrue(any("FUNDING_DATA_UNAVAILABLE" in item.reason for item in result.exit_decisions))
        self.assertEqual(len(portfolio.positions), 1)
        scan.assert_not_called()

    def test_no_momentum_signal_does_not_fetch_orderbook_or_open(self):
        client = FakeClient()
        engine = PaperTradingEngine(PaperPortfolio(Decimal("1000")))
        with patch("mexc_beast.paper.live.scan_momentum_candidates",
                   return_value=fake_scan(False)):
            result = run_paper_cycle(client, engine, now_ms=NOW)
        self.assertEqual(result.decisions, ())
        self.assertEqual(len(engine.portfolio.positions), 0)

    def test_scan_rejections_are_returned_for_operator_diagnostics(self):
        client = FakeClient()
        engine = PaperTradingEngine(PaperPortfolio(Decimal("1000")))
        with patch("mexc_beast.paper.live.scan_momentum_candidates",
                   return_value=fake_scan(False, with_rejection=True)):
            result = run_paper_cycle(client, engine, now_ms=NOW)
        self.assertEqual(result.decisions, ())
        self.assertEqual(
            result.scan_rejections,
            (("BTC_USDT", ("VOLUME_RATIO_BELOW_MINIMUM",)),),
        )


    def test_continuous_monitor_mode_skips_duplicate_exit_depth_requests(self):
        class CountingClient(FakeClient):
            def __init__(self):
                super().__init__()
                self.depth_calls = 0
            def get_order_book_depth(self, symbol, limit=1000):
                self.depth_calls += 1
                return super().get_order_book_depth(symbol, limit)

        client = CountingClient()
        portfolio = PaperPortfolio(Decimal("1000"))
        portfolio.open_position(
            ExecutionQuote("BTC_USDT", Decimal("100"), Decimal("100.2"), NOW,
                           Decimal("100000"), Decimal("100000"), True),
            direction="LONG", quantity_base=Decimal("1"),
            leverage=Decimal("2"), now_ms=NOW,
        )
        engine = PaperTradingEngine(portfolio)
        with patch("mexc_beast.paper.live.scan_momentum_candidates",
                   return_value=fake_scan(False)):
            result = run_paper_cycle(
                client, engine, now_ms=NOW + 1000,
                manage_existing_positions=False,
                funding_poll_interval_seconds=0,
            )
        self.assertEqual(client.depth_calls, 0)
        self.assertEqual(len(portfolio.positions), 1)
        self.assertEqual(result.exit_decisions, ())


    def test_bounded_profile_caps_leverage_and_drawdown_and_scans_twenty_symbols(self):
        client = FakeClient()
        portfolio = PaperPortfolio(Decimal("1000"))
        engine = PaperTradingEngine(portfolio)
        with patch("mexc_beast.paper.live.scan_momentum_candidates",
                   return_value=fake_scan(False)) as scan:
            run_paper_cycle(
                client, engine, now_ms=NOW, aggressive_mode=True,
                max_symbols=20, minimum_volume_ratio=Decimal("1.2"),
            )
        self.assertLessEqual(portfolio.config.max_leverage, Decimal("100"))
        self.assertLessEqual(portfolio.config.max_drawdown_pct, Decimal("5"))
        self.assertGreaterEqual(portfolio.config.max_positions, 10)
        self.assertEqual(scan.call_args.kwargs["max_symbols"], 20)
        self.assertTrue(scan.call_args.kwargs["allow_three_timeframe_alignment"])

    def test_fresh_websocket_book_is_primary_for_entry_quote(self):
        class NoRestDepthClient(FakeClient):
            def get_order_book_depth(self, symbol, limit=1000):
                raise AssertionError('fresh WebSocket book should avoid REST depth fallback')
        book = OrderBook('BTC_USDT')
        book.load_snapshot({
            'symbol': 'BTC_USDT',
            'data': {
                'version': 1, 'timestamp': NOW,
                'bids': [['100', '10000']],
                'asks': [['100.2', '5000']],
            },
        }, received_at_ms=NOW)
        engine = PaperTradingEngine(PaperPortfolio(Decimal('1000')))
        with patch('mexc_beast.paper.live.time.time', return_value=NOW / 1000):
            with patch('mexc_beast.paper.live.scan_momentum_candidates', return_value=fake_scan()):
                result = run_paper_cycle(
                    NoRestDepthClient(), engine, now_ms=NOW,
                    book_provider=lambda symbol, now_ms: book,
                )
        self.assertTrue(result.decisions[0][1].accepted)

if __name__ == "__main__":
    unittest.main()
