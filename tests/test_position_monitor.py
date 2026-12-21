import threading
import time
import unittest
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

from mexc_beast.exchange.mexc.contract_specs import MexcContractSpec
from mexc_beast.market.order_book import OrderBook
from mexc_beast.paper.engine import PaperTradingEngine
from mexc_beast.paper.exits import ExitPolicy
from mexc_beast.paper.execution import ExecutionQuote
from mexc_beast.paper.portfolio import PaperPortfolio
from mexc_beast.paper.position_monitor import MexcPositionMonitor


class FakeClient:
    def __init__(self, now_ms):
        self.now_ms = now_ms

    def get_klines(self, symbol, interval):
        now = int(time.time())
        step = 60
        end = (now // step) * step - step
        times = [end - (29 - index) * step for index in range(30)]
        closes = [Decimal("115") - Decimal(index) * Decimal("0.5") for index in range(30)]
        return {"data": {
            "time": times,
            "open": [str(value + Decimal("0.1")) for value in closes],
            "high": [str(value + Decimal("0.2")) for value in closes],
            "low": [str(value - Decimal("0.2")) for value in closes],
            "close": [str(value) for value in closes],
            "vol": ["100"] * 30,
        }}

    def get_order_book_depth(self, symbol, limit=1000):
        return {
            "data": {
                "version": 1,
                "timestamp": self.now_ms,
                "bids": [["94", "10000"]],
                "asks": [["94.2", "10000"]],
            }
        }


class PositionMonitorTests(unittest.TestCase):
    def setUp(self):
        self.now_ms = int(time.time() * 1000)
        self.portfolio = PaperPortfolio(Decimal("1000"))
        self.engine = PaperTradingEngine(self.portfolio)
        self.portfolio.open_position(
            ExecutionQuote(
                "BTC_USDT", Decimal("100"), Decimal("100.2"),
                self.now_ms, Decimal("100000"), Decimal("100000"), True,
            ),
            direction="LONG", quantity_base=Decimal("1"),
            leverage=Decimal("2"), now_ms=self.now_ms,
        )
        self.messages = []
        self.tmp = TemporaryDirectory()
        self.state_path = Path(self.tmp.name) / "paper.json"
        self.monitor = MexcPositionMonitor(
            FakeClient(self.now_ms), self.engine, self.state_path,
            on_message=self.messages.append,
        )
        self.monitor._specs["BTC_USDT"] = MexcContractSpec(
            "BTC_USDT", Decimal("1"), Decimal("1"), Decimal("1"), Decimal("1000000")
        )

    def tearDown(self):
        self.tmp.cleanup()

    def test_fresh_depth_update_manages_and_closes_position(self):
        book = OrderBook("BTC_USDT")
        book.load_snapshot(
            {
                "data": {
                    "version": 1,
                    "timestamp": self.now_ms,
                    "bids": [["94", "10000"]],
                    "asks": [["94.2", "10000"]],
                }
            },
            received_at_ms=int(time.time() * 1000),
        )
        self.monitor._manage_book(book)
        self.assertEqual(len(self.portfolio.positions), 0)
        self.assertEqual(len(self.portfolio.closed_trades), 1)
        self.assertTrue(any("MONITOR EXIT" in item for item in self.messages))
        self.assertTrue(any("POSITION MONITOR READY BTC_USDT" in item for item in self.messages))
        self.assertTrue(self.state_path.exists())

    def test_monitor_uses_aggressive_take_profit_policy(self):
        self.monitor.exit_policy = ExitPolicy(take_profit_pct=Decimal("0.5"))
        book = OrderBook("BTC_USDT")
        book.load_snapshot(
            {
                "data": {
                    "version": 2,
                    "timestamp": self.now_ms,
                    "bids": [["101", "10000"]],
                    "asks": [["101.2", "10000"]],
                }
            },
            received_at_ms=int(time.time() * 1000),
        )
        self.monitor._manage_book(book)
        self.assertEqual(len(self.portfolio.positions), 0)
        self.assertEqual(len(self.portfolio.closed_trades), 1)
        self.assertTrue(any("TAKE_PROFIT_TARGET" in item for item in self.messages))

    def test_aggressive_time_exit_closes_position_after_max_holding_time_when_net_profitable(self):
        position = next(iter(self.portfolio.positions.values()))
        object.__setattr__(position, "opened_at_ms", self.now_ms - 2_000)
        self.monitor.exit_policy = ExitPolicy(
            max_holding_ms=1_000,
            time_exit_enabled=True,
        )
        book = OrderBook("BTC_USDT")
        book.load_snapshot(
            {
                "data": {
                    "version": 4,
                    "timestamp": self.now_ms,
                    "bids": [["101", "10000"]],
                    "asks": [["101.2", "10000"]],
                }
            },
            received_at_ms=int(time.time() * 1000),
        )
        self.monitor._manage_book(book)
        self.assertEqual(len(self.portfolio.positions), 0)
        self.assertEqual(len(self.portfolio.closed_trades), 1)
        self.assertTrue(any("MAX_HOLD_TIME_PROFIT_EXIT" in item for item in self.messages))


    def test_aggressive_time_exit_holds_position_when_net_pnl_is_not_positive(self):
        position = next(iter(self.portfolio.positions.values()))
        object.__setattr__(position, "opened_at_ms", self.now_ms - 2_000)
        self.monitor.exit_policy = ExitPolicy(
            max_holding_ms=1_000,
            time_exit_enabled=True,
        )
        book = OrderBook("BTC_USDT")
        book.load_snapshot(
            {
                "data": {
                    "version": 5,
                    "timestamp": self.now_ms,
                    "bids": [["99", "10000"]],
                    "asks": [["99.2", "10000"]],
                }
            },
            received_at_ms=int(time.time() * 1000),
        )
        self.monitor._manage_book(book)
        self.assertEqual(len(self.portfolio.positions), 1)
        self.assertEqual(len(self.portfolio.closed_trades), 0)
        self.assertTrue(any("MAX_HOLD_TIME_LOSS_HOLD" in item for item in self.messages))

    def test_chart_reversal_requires_two_consecutive_fresh_checks(self):
        self.monitor._refresh_chart_signal("BTC_USDT")
        self.assertFalse(self.monitor._chart_opposite["BTC_USDT"])
        self.monitor._refresh_chart_signal("BTC_USDT")
        self.assertTrue(self.monitor._chart_opposite["BTC_USDT"])

    def test_confirmed_chart_reversal_closes_only_a_controlled_net_loss(self):
        position = next(iter(self.portfolio.positions.values()))
        self.monitor._chart_position_ids["BTC_USDT"] = position.position_id
        self.monitor._chart_opposite_count["BTC_USDT"] = 2
        self.monitor._chart_opposite["BTC_USDT"] = True
        book = OrderBook("BTC_USDT")
        book.load_snapshot(
            {
                "data": {
                    "version": 3,
                    "timestamp": self.now_ms,
                    "bids": [["100", "10000"]],
                    "asks": [["100.2", "10000"]],
                }
            },
            received_at_ms=int(time.time() * 1000),
        )
        self.monitor._manage_book(book)
        self.assertEqual(len(self.portfolio.positions), 0)
        self.assertEqual(len(self.portfolio.closed_trades), 1)
        self.assertTrue(any("STRUCTURAL_INVALIDATION_LOSS_CUT" in item for item in self.messages))

    def test_confirmed_reversal_does_not_cut_loss_above_structural_budget(self):
        position = next(iter(self.portfolio.positions.values()))
        self.monitor._chart_position_ids["BTC_USDT"] = position.position_id
        self.monitor._chart_opposite_count["BTC_USDT"] = 2
        self.monitor._chart_opposite["BTC_USDT"] = True
        book = OrderBook("BTC_USDT")
        book.load_snapshot(
            {"data": {"version": 8, "timestamp": self.now_ms,
                      "bids": [["99", "10000"]], "asks": [["99.2", "10000"]]}},
            received_at_ms=int(time.time() * 1000),
        )
        self.monitor._manage_book(book)
        self.assertEqual(len(self.portfolio.positions), 1)
        self.assertEqual(len(self.portfolio.closed_trades), 0)

    def test_time_exit_cuts_small_net_loss_after_max_holding_time(self):
        position = next(iter(self.portfolio.positions.values()))
        object.__setattr__(position, "opened_at_ms", self.now_ms - 2_000)
        self.monitor.exit_policy = ExitPolicy(max_holding_ms=1_000, time_exit_enabled=True)
        book = OrderBook("BTC_USDT")
        book.load_snapshot(
            {"data": {"version": 9, "timestamp": self.now_ms,
                      "bids": [["100", "10000"]], "asks": [["100.2", "10000"]]}},
            received_at_ms=int(time.time() * 1000),
        )
        self.monitor._manage_book(book)
        self.assertEqual(len(self.portfolio.positions), 0)
        self.assertEqual(len(self.portfolio.closed_trades), 1)
        self.assertTrue(any("MAX_HOLD_TIME_LOSS_CUT" in item for item in self.messages))

    def test_rest_fallback_updates_position_mark_when_stream_is_stale(self):
        # Use a quote close to entry so no exit condition is triggered.
        class FlatClient:
            def get_order_book_depth(self, symbol, limit=1000):
                return {
                    "data": {
                        "version": 1,
                        "timestamp": int(time.time() * 1000),
                        "bids": [["100", "10000"]],
                        "asks": [["100.2", "10000"]],
                    }
                }
        self.monitor.client = FlatClient()
        self.monitor._rest_fallback("BTC_USDT")
        self.assertEqual(len(self.portfolio.positions), 1)
        self.assertGreater(self.monitor._last_update_ms["BTC_USDT"], 0)


if __name__ == "__main__":
    unittest.main()
