import unittest
from types import SimpleNamespace
from decimal import Decimal

from mexc_beast.exchange.mexc.contract_specs import MexcContractSpec
from mexc_beast.market.order_book import OrderBook
from mexc_beast.market.order_flow import OrderFlowMetrics
from mexc_beast.paper.engine import PaperEngineConfig, PaperTradingEngine, build_execution_quote
from mexc_beast.paper.exits import ExitPolicy
from mexc_beast.paper.execution import ExecutionQuote
from mexc_beast.paper.portfolio import PaperPortfolio
from mexc_beast.strategies.multitimeframe import MomentumSignal, TimeframeMomentum

NOW = 1_800_000_000_000
SPEC = MexcContractSpec("BTC_USDT", Decimal("0.0001"), Decimal("1"), Decimal("1"), Decimal("1000000"))


def signal(symbol="BTC_USDT", direction="LONG", score=95, volume="2"):
    frames = tuple(TimeframeMomentum(x, Decimal("0.5"), direction, True)
                   for x in ("Min1", "Min5", "Min15", "Min60"))
    return MomentumSignal(symbol, direction, score, frames, Decimal(volume),
                          ("ALL_TIMEFRAMES_ALIGNED",))


def metrics(symbol="BTC_USDT", imbalance="0.2", at=NOW):
    return OrderFlowMetrics(
        symbol=symbol, levels_used=10, bid_depth_quantity=Decimal("100"),
        ask_depth_quantity=Decimal("50"), imbalance=Decimal(imbalance),
        spread_bps=Decimal("10"), mid_price=Decimal("100.1"),
        microprice=Decimal("100.12"), microprice_edge_bps=Decimal("2"),
        received_at_ms=at,
    )


def quote(symbol="BTC_USDT", at=NOW, bid="100", ask="100.2"):
    return ExecutionQuote(
        symbol=symbol, bid=Decimal(bid), ask=Decimal(ask),
        observed_at_ms=at, bid_depth_notional=Decimal("100000"),
        ask_depth_notional=Decimal("100000"), synchronized=True,
    )


class PaperEngineTests(unittest.TestCase):
    def setUp(self):
        self.portfolio = PaperPortfolio(Decimal("1000"))
        self.engine = PaperTradingEngine(self.portfolio)

    def test_aligned_signal_and_orderflow_open_paper_position(self):
        result = self.engine.evaluate_entry(signal(), metrics(), quote(), contract_spec=SPEC, now_ms=NOW + 100)
        self.assertTrue(result.accepted)
        self.assertEqual(result.reason, "PAPER_POSITION_OPENED")
        self.assertEqual(result.position.direction, "LONG")
        self.assertEqual(len(self.portfolio.positions), 1)

    def test_short_requires_negative_orderflow(self):
        result = self.engine.evaluate_entry(signal(direction="SHORT"),
                                            metrics(imbalance="0.2"), quote(), contract_spec=SPEC,
                                            now_ms=NOW + 100)
        self.assertFalse(result.accepted)
        self.assertEqual(result.reason, "ORDER_FLOW_NOT_ALIGNED")

    def test_rejects_symbol_mismatch(self):
        result = self.engine.evaluate_entry(signal(), metrics("ETH_USDT"), quote(),
                                            contract_spec=SPEC, now_ms=NOW + 100)
        self.assertFalse(result.accepted)
        self.assertEqual(result.reason, "SYMBOL_MISMATCH")

    def test_rejects_low_score_and_low_volume(self):
        low_score = self.engine.evaluate_entry(signal(score=60), metrics(), quote(), contract_spec=SPEC,
                                               now_ms=NOW + 100)
        low_volume = self.engine.evaluate_entry(signal(volume="1.0"), metrics(), quote(), contract_spec=SPEC,
                                                now_ms=NOW + 100)
        self.assertEqual(low_score.reason, "SIGNAL_SCORE_BELOW_MINIMUM")
        self.assertEqual(low_volume.reason, "VOLUME_RATIO_BELOW_MINIMUM")

    def test_rejects_stale_orderflow(self):
        result = self.engine.evaluate_entry(signal(), metrics(at=NOW - 5000), quote(), contract_spec=SPEC,
                                            now_ms=NOW)
        self.assertEqual(result.reason, "STALE_ORDER_FLOW_METRICS")

    def test_rejects_unsynchronized_quote(self):
        q = ExecutionQuote("BTC_USDT", Decimal("100"), Decimal("100.2"), NOW,
                           Decimal("100000"), Decimal("100000"), False)
        result = self.engine.evaluate_entry(signal(), metrics(), q, contract_spec=SPEC, now_ms=NOW + 10)
        self.assertEqual(result.reason, "UNSYNCHRONIZED_EXECUTION_QUOTE")

    def test_builds_usdt_depth_using_contract_multiplier(self):
        book = OrderBook("BTC_USDT")
        book.load_snapshot({"data": {"version": 10, "timestamp": NOW, "bids": [["100", "10000"]], "asks": [["100.2", "10000"]]}}, received_at_ms=NOW)
        q = build_execution_quote(book, SPEC, now_ms=NOW + 10)
        self.assertEqual(q.bid_depth_notional, Decimal("100.0000"))
        self.assertEqual(q.ask_depth_notional, Decimal("100.20000"))

    def test_execution_quote_builder_rejects_stale_book(self):
        book = OrderBook("BTC_USDT", stale_after_ms=100)
        book.load_snapshot({"data": {"version": 10, "timestamp": NOW, "bids": [["100", "10000"]], "asks": [["100.2", "10000"]]}}, received_at_ms=NOW)
        with self.assertRaisesRegex(ValueError, "STALE_OR_UNSYNCHRONIZED"):
            build_execution_quote(book, SPEC, now_ms=NOW + 101)

    def test_trailing_profit_exit_closes_after_retrace(self):
        opened = self.engine.evaluate_entry(signal(), metrics(), quote(), contract_spec=SPEC, now_ms=NOW + 100)
        self.portfolio.mark_prices({"BTC_USDT": Decimal("103")}, now_ms=NOW + 200)
        exits = self.engine.manage_exits({"BTC_USDT": quote(at=NOW + 300, bid="102", ask="102.2")}, now_ms=NOW + 300)
        self.assertEqual(exits[0].reason, "TRAILING_PROFIT_RETRACE")
        self.assertIsNotNone(exits[0].trade)
        self.assertEqual(len(self.portfolio.positions), 0)

    def test_take_profit_target_closes_position(self):
        self.engine.evaluate_entry(signal(), metrics(), quote(), contract_spec=SPEC, now_ms=NOW + 100)
        self.portfolio.mark_prices({"BTC_USDT": Decimal("101.1")}, now_ms=NOW + 200)
        exits = self.engine.manage_exits(
            {"BTC_USDT": quote(at=NOW + 300, bid="101.0", ask="101.2")},
            now_ms=NOW + 300,
            policy=ExitPolicy(take_profit_pct=Decimal("0.8")),
        )
        self.assertEqual(exits[0].reason, "TAKE_PROFIT_TARGET")
        self.assertIsNotNone(exits[0].trade)
        self.assertEqual(len(self.portfolio.positions), 0)

    def test_emergency_loss_exit_closes_position(self):
        self.engine.evaluate_entry(signal(), metrics(), quote(), contract_spec=SPEC, now_ms=NOW + 100)
        exits = self.engine.manage_exits({"BTC_USDT": quote(at=NOW + 200, bid="96", ask="96.2")}, now_ms=NOW + 200)
        self.assertEqual(exits[0].reason, "EMERGENCY_LOSS_LIMIT")
        self.assertEqual(len(self.portfolio.positions), 0)

    def test_elapsed_holding_time_is_diagnostic_not_an_exit(self):
        self.engine.evaluate_entry(signal(), metrics(), quote(), contract_spec=SPEC, now_ms=NOW + 100)
        exits = self.engine.manage_exits(
            {"BTC_USDT": quote(at=NOW + 200)}, now_ms=NOW + 200,
            policy=ExitPolicy(trailing_enabled=False, max_holding_ms=100),
        )
        self.assertEqual(exits, ())
        self.assertEqual(len(self.portfolio.positions), 1)

    def test_trailing_does_not_close_when_estimated_net_pnl_is_negative(self):
        self.engine.evaluate_entry(signal(), metrics(), quote(), contract_spec=SPEC, now_ms=NOW + 100)
        self.portfolio.mark_prices({"BTC_USDT": Decimal("103")}, now_ms=NOW + 200)
        exits = self.engine.manage_exits(
            {"BTC_USDT": quote(at=NOW + 300, bid="100", ask="100.2")},
            now_ms=NOW + 300,
        )
        self.assertEqual(exits, ())
        self.assertEqual(len(self.portfolio.positions), 1)

    def test_aggressive_entry_requires_four_timeframes_and_three_chart_votes(self):
        strict = PaperTradingEngine(self.portfolio, PaperEngineConfig(
            minimum_score=75, minimum_volume_ratio=Decimal("1.5"),
            require_full_timeframe_alignment=True, minimum_chart_alignment=3,
        ))
        missing_chart = strict.evaluate_entry(
            signal(), metrics(), quote(), contract_spec=SPEC, now_ms=NOW + 100,
        )
        self.assertFalse(missing_chart.accepted)
        self.assertEqual(missing_chart.reason, "CHART_CONFLUENCE_BELOW_MINIMUM")

        frames = tuple(TimeframeMomentum(x, Decimal("0.5"), "LONG", True)
                       for x in ("Min1", "Min5", "Min15", "Min60"))
        strong = MomentumSignal(
            "BTC_USDT", "LONG", 95, frames, Decimal("2"),
            ("ALL_TIMEFRAMES_ALIGNED",),
            ("CHART_ALIGNMENT_3_OF_3", "RSI14=55.0", "ATR14_PCT=0.10"),
        )
        accepted = strict.evaluate_entry(
            strong, metrics(), quote(), contract_spec=SPEC, now_ms=NOW + 100,
        )
        self.assertTrue(accepted.accepted, accepted.reason)

    def test_aggressive_entry_rejects_overextended_directional_rsi(self):
        strict = PaperTradingEngine(self.portfolio, PaperEngineConfig(
            minimum_score=75, minimum_volume_ratio=Decimal("1.5"),
            require_full_timeframe_alignment=True, minimum_chart_alignment=3,
        ))
        frames = tuple(TimeframeMomentum(x, Decimal("0.5"), "LONG", True)
                       for x in ("Min1", "Min5", "Min15", "Min60"))
        overbought = MomentumSignal(
            "BTC_USDT", "LONG", 95, frames, Decimal("2"),
            ("ALL_TIMEFRAMES_ALIGNED",),
            ("CHART_ALIGNMENT_3_OF_3", "RSI14=78.0", "ATR14_PCT=0.10"),
        )
        result = strict.evaluate_entry(
            overbought, metrics(), quote(), contract_spec=SPEC, now_ms=NOW + 100,
        )
        self.assertFalse(result.accepted)
        self.assertEqual(result.reason, "RSI_ENTRY_ZONE_REJECTED")

    def test_aggressive_entry_requires_six_extra_indicators(self):
        strict = PaperTradingEngine(self.portfolio, PaperEngineConfig(
            minimum_score=75, minimum_volume_ratio=Decimal("1.5"),
            require_full_timeframe_alignment=True, minimum_chart_alignment=3,
            minimum_extra_indicator_votes=4,
        ))
        frames = tuple(TimeframeMomentum(x, Decimal("0.5"), "LONG", True)
                       for x in ("Min1", "Min5", "Min15", "Min60"))
        missing = MomentumSignal(
            "BTC_USDT", "LONG", 95, frames, Decimal("2"), ("ALL_TIMEFRAMES_ALIGNED",),
            ("CHART_ALIGNMENT_3_OF_3", "RSI14=55.0", "INDICATOR_ALIGNMENT_4_OF_5"),
        )
        result = strict.evaluate_entry(missing, metrics(), quote(), contract_spec=SPEC, now_ms=NOW+100)
        self.assertFalse(result.accepted)
        self.assertEqual(result.reason, "EXTRA_INDICATOR_DATA_UNAVAILABLE")
        enough = MomentumSignal(
            "BTC_USDT", "LONG", 95, frames, Decimal("2"), ("ALL_TIMEFRAMES_ALIGNED",),
            ("CHART_ALIGNMENT_3_OF_3", "RSI14=55.0", "INDICATOR_ALIGNMENT_4_OF_6"),
        )
        result = strict.evaluate_entry(enough, metrics(), quote(), contract_spec=SPEC, now_ms=NOW+100)
        self.assertTrue(result.accepted, result.reason)

    def test_50x_minimum_rejects_signal_when_volatility_cap_is_lower(self):
        strict = PaperTradingEngine(self.portfolio, PaperEngineConfig(
            auto_leverage=True, minimum_auto_leverage=Decimal("50"),
            minimum_score=75, minimum_volume_ratio=Decimal("1.5"),
        ))
        frames = tuple(TimeframeMomentum(x, Decimal("2"), "LONG", True)
                       for x in ("Min1", "Min5", "Min15", "Min60"))
        high_vol = MomentumSignal(
            "BTC_USDT", "LONG", 95, frames, Decimal("3"), ("ALL_TIMEFRAMES_ALIGNED",),
            ("CHART_ALIGNMENT_3_OF_3", "RSI14=55.0", "ATR14_PCT=2.0"),
        )
        result = strict.evaluate_entry(high_vol, metrics(imbalance="0.8"), quote(),
                                       contract_spec=SPEC, now_ms=NOW+100)
        self.assertFalse(result.accepted)
        self.assertIn("AUTO_LEVERAGE_BELOW_MINIMUM", result.reason)

    def test_opposite_chart_signal_does_not_close_a_net_losing_position(self):
        self.engine.evaluate_entry(signal(), metrics(), quote(), contract_spec=SPEC, now_ms=NOW + 100)
        exits = self.engine.manage_exits(
            {"BTC_USDT": quote(at=NOW + 200, bid="99", ask="99.2")},
            now_ms=NOW + 200, opposite_signals={"BTC_USDT": True},
        )
        self.assertEqual(exits, ())
        self.assertEqual(len(self.portfolio.positions), 1)

    def test_opposite_chart_signal_can_close_when_net_pnl_is_nonnegative(self):
        self.engine.evaluate_entry(signal(), metrics(), quote(), contract_spec=SPEC, now_ms=NOW + 100)
        exits = self.engine.manage_exits(
            {"BTC_USDT": quote(at=NOW + 200, bid="101", ask="101.2")},
            now_ms=NOW + 200, opposite_signals={"BTC_USDT": True},
        )
        self.assertEqual(exits[0].reason, "OPPOSITE_MOMENTUM_SIGNAL")
        self.assertIsNotNone(exits[0].trade)

    def test_circuit_breaker_attempts_to_flatten_all_positions(self):
        from mexc_beast.paper.portfolio import PortfolioConfig
        self.portfolio = PaperPortfolio(Decimal("1000"), config=PortfolioConfig(max_daily_loss_pct=Decimal("1")))
        self.engine = PaperTradingEngine(self.portfolio)
        opened = self.engine.evaluate_entry(signal(), metrics(), quote(), contract_spec=SPEC, now_ms=NOW + 100)
        try:
            self.portfolio.mark_prices({"BTC_USDT": Decimal("80")}, now_ms=NOW + 200)
        except Exception:
            pass
        exits = self.engine.manage_exits({"BTC_USDT": quote(at=NOW + 300, bid="80", ask="80.2")}, now_ms=NOW + 300)
        self.assertEqual(exits[0].reason, "CIRCUIT_BREAKER_FLATTEN")
        self.assertEqual(len(self.portfolio.positions), 0)
    def test_aggressive_auto_leverage_is_applied_to_open_position(self):
        from mexc_beast.paper.portfolio import PortfolioConfig
        portfolio = PaperPortfolio(
            Decimal("1000"),
            config=PortfolioConfig(max_leverage=Decimal("500")),
        )
        engine = PaperTradingEngine(portfolio, PaperEngineConfig(
            minimum_score=60, minimum_volume_ratio=Decimal("0.5"),
            position_equity_fraction=Decimal("0.25"),
            maximum_spread_bps=Decimal("50"),
            minimum_abs_imbalance=Decimal("0.03"),
            auto_leverage=True, recovery_sizing=True,
        ))
        result = engine.evaluate_entry(
            signal(score=95, volume="3"), metrics(imbalance="0.7"), quote(),
            contract_spec=SPEC, now_ms=NOW + 100,
        )
        self.assertTrue(result.accepted, result.reason)
        self.assertGreater(result.position.leverage, Decimal("20"))
        self.assertLessEqual(result.position.leverage, Decimal("500"))
        self.assertGreater(result.position.entry_notional, Decimal("100"))

    def test_signal_score_does_not_increase_position_sizing(self):
        a = PaperTradingEngine(PaperPortfolio(Decimal("1000")),
                               PaperEngineConfig(position_equity_fraction=Decimal("0.1")))
        b = PaperTradingEngine(PaperPortfolio(Decimal("1000")),
                               PaperEngineConfig(position_equity_fraction=Decimal("0.1")))
        low = a.evaluate_entry(signal(score=75), metrics(), quote(), contract_spec=SPEC, now_ms=NOW + 100)
        high = b.evaluate_entry(signal(score=100), metrics(), quote(), contract_spec=SPEC, now_ms=NOW + 100)
        self.assertEqual(low.position.quantity_base, high.position.quantity_base)


    def test_aggressive_mode_allows_neutral_orderflow_when_book_is_valid(self):
        from mexc_beast.paper.portfolio import PortfolioConfig
        portfolio = PaperPortfolio(
            Decimal("1000"),
            config=PortfolioConfig(max_leverage=Decimal("500")),
        )
        engine = PaperTradingEngine(portfolio, PaperEngineConfig(
            minimum_score=55, minimum_volume_ratio=Decimal("0.35"),
            maximum_spread_bps=Decimal("75"), minimum_abs_imbalance=Decimal("0.03"),
            auto_leverage=True, aggressive_order_flow=True,
        ))
        neutral = metrics(imbalance="0.01")
        result = engine.evaluate_entry(
            signal(score=80, volume="0.8"), neutral, quote(),
            contract_spec=SPEC, now_ms=NOW + 100,
        )
        self.assertTrue(result.accepted, result.reason)

    def test_aggressive_mode_still_rejects_strongly_opposed_orderflow(self):
        from mexc_beast.paper.portfolio import PortfolioConfig
        portfolio = PaperPortfolio(
            Decimal("1000"),
            config=PortfolioConfig(max_leverage=Decimal("500")),
        )
        engine = PaperTradingEngine(portfolio, PaperEngineConfig(
            minimum_score=55, minimum_volume_ratio=Decimal("0.35"),
            maximum_spread_bps=Decimal("75"), minimum_abs_imbalance=Decimal("0.03"),
            auto_leverage=True, aggressive_order_flow=True,
        ))
        opposed = OrderFlowMetrics(
            symbol="BTC_USDT", levels_used=10,
            bid_depth_quantity=Decimal("20"), ask_depth_quantity=Decimal("100"),
            imbalance=Decimal("-0.65"), spread_bps=Decimal("10"),
            mid_price=Decimal("100.1"), microprice=Decimal("100.0"),
            microprice_edge_bps=Decimal("-5"), received_at_ms=NOW,
        )
        result = engine.evaluate_entry(
            signal(direction="LONG", score=90, volume="2"), opposed, quote(),
            contract_spec=SPEC, now_ms=NOW + 100,
        )
        self.assertFalse(result.accepted)
        self.assertEqual(result.reason, "ORDER_FLOW_STRONGLY_OPPOSED")

    def test_recovery_sizing_requires_strong_full_timeframe_signal(self):
        from mexc_beast.paper.portfolio import PortfolioConfig
        portfolio = PaperPortfolio(
            Decimal("1000"),
            config=PortfolioConfig(max_leverage=Decimal("500")),
        )
        portfolio.closed_trades.append(SimpleNamespace(net_pnl=Decimal("-2")))
        engine = PaperTradingEngine(portfolio, PaperEngineConfig(
            minimum_score=55, minimum_volume_ratio=Decimal("0.35"),
            maximum_spread_bps=Decimal("75"), minimum_abs_imbalance=Decimal("0.03"),
            auto_leverage=True, recovery_sizing=True,
            recovery_multiplier=Decimal("1.75"), maximum_recovery_steps=3,
            aggressive_order_flow=True,
        ))
        weak_frames = (
            TimeframeMomentum("Min1", Decimal("0.5"), "LONG", True),
            TimeframeMomentum("Min5", Decimal("0.5"), "LONG", True),
            TimeframeMomentum("Min15", Decimal("0.5"), "LONG", True),
            TimeframeMomentum("Min60", Decimal("-0.1"), "SHORT", False),
        )
        weak_signal = MomentumSignal(
            "BTC_USDT", "LONG", 95, weak_frames, Decimal("2"),
            ("THREE_OF_FOUR_TIMEFRAMES_ALIGNED",),
        )
        result = engine.evaluate_entry(
            weak_signal, metrics(imbalance="0.7"), quote(),
            contract_spec=SPEC, now_ms=NOW + 100,
        )
        self.assertTrue(result.accepted, result.reason)
        self.assertIn("recovery_step=0", result.reason)

    def test_recovery_sizing_applies_after_loss_only_to_confirmed_strong_signal(self):
        from mexc_beast.paper.portfolio import PortfolioConfig
        portfolio = PaperPortfolio(
            Decimal("1000"),
            config=PortfolioConfig(
                max_leverage=Decimal("500"),
                max_position_notional=Decimal("1000"),
                max_gross_exposure=Decimal("3000"),
            ),
        )
        portfolio.closed_trades.append(SimpleNamespace(net_pnl=Decimal("-2")))
        engine = PaperTradingEngine(portfolio, PaperEngineConfig(
            minimum_score=55, minimum_volume_ratio=Decimal("0.35"),
            maximum_spread_bps=Decimal("75"), minimum_abs_imbalance=Decimal("0.03"),
            auto_leverage=True, recovery_sizing=True,
            recovery_multiplier=Decimal("1.75"), maximum_recovery_steps=3,
            aggressive_order_flow=True,
        ))
        result = engine.evaluate_entry(
            signal(score=95, volume="2"), metrics(imbalance="0.7"), quote(),
            contract_spec=SPEC, now_ms=NOW + 100,
        )
        self.assertTrue(result.accepted, result.reason)
        self.assertIn("recovery_step=1", result.reason)

if __name__ == "__main__":
    unittest.main()
