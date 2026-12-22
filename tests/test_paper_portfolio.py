import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from mexc_beast.paper.execution import ExecutionQuote
from mexc_beast.paper.portfolio import (
    PaperPortfolio, PaperPosition, PortfolioConfig, PortfolioError,
)

NOW = 1_800_000_000_000


def quote(bid="100", ask="100.2", at=NOW, symbol="BTC_USDT"):
    return ExecutionQuote(
        symbol=symbol, bid=Decimal(bid), ask=Decimal(ask),
        observed_at_ms=at, bid_depth_notional=Decimal("100000"),
        ask_depth_notional=Decimal("100000"), synchronized=True,
    )


class PaperPortfolioTests(unittest.TestCase):
    def test_open_long_reserves_margin_and_deducts_entry_fee(self):
        p = PaperPortfolio(Decimal("1000"))
        pos = p.open_position(quote(), direction="LONG",
                              quantity_base=Decimal("1"), leverage=Decimal("2"),
                              now_ms=NOW)
        self.assertEqual(pos.direction, "LONG")
        self.assertGreater(p.used_margin, Decimal("0"))
        self.assertLess(p.cash_balance, Decimal("1000"))

    def test_entry_fee_breaker_rolls_back_the_new_position(self):
        p = PaperPortfolio(Decimal("1000"), config=PortfolioConfig(max_daily_loss_pct=Decimal("0.001")))
        with self.assertRaisesRegex(PortfolioError, "CIRCUIT_BREAKER_TRIGGERED"):
            p.open_position(quote(), direction="LONG", quantity_base=Decimal("1"),
                            leverage=Decimal("2"), now_ms=NOW)
        self.assertEqual(len(p.positions), 0)
        self.assertEqual(p.cash_balance, Decimal("1000"))
        self.assertTrue(p.halted)

    def test_open_short_and_close_records_net_pnl_after_both_fees(self):
        p = PaperPortfolio(Decimal("1000"))
        pos = p.open_position(quote(), direction="SHORT",
                              quantity_base=Decimal("1"), leverage=Decimal("2"),
                              now_ms=NOW)
        trade = p.close_position(pos.position_id, quote("99.8", "100"),
                                 now_ms=NOW + 100)
        self.assertLess(trade.net_pnl, trade.gross_pnl)
        self.assertEqual(len(p.positions), 0)
        self.assertEqual(len(p.closed_trades), 1)

    def test_unrealized_pnl_updates_equity(self):
        p = PaperPortfolio(Decimal("1000"))
        p.open_position(quote(), direction="LONG", quantity_base=Decimal("1"),
                        leverage=Decimal("2"), now_ms=NOW)
        before = p.equity
        after = p.mark_prices({"BTC_USDT": Decimal("105")}, now_ms=NOW + 100)
        self.assertGreater(after, before)

    def test_funding_is_applied_to_cash_and_position(self):
        p = PaperPortfolio(Decimal("1000"))
        pos = p.open_position(quote(), direction="LONG", quantity_base=Decimal("1"),
                              leverage=Decimal("2"), now_ms=NOW)
        flow = p.apply_funding("BTC_USDT", Decimal("0.001"), settlement_time_ms=NOW + 50, now_ms=NOW + 100)
        self.assertLess(flow, Decimal("0"))
        self.assertEqual(p.positions[pos.position_id].funding_total, flow)

    def test_funding_settlement_is_idempotent(self):
        p = PaperPortfolio(Decimal("1000"))
        p.open_position(quote(), direction="LONG", quantity_base=Decimal("1"),
                        leverage=Decimal("2"), now_ms=NOW)
        first = p.apply_funding("BTC_USDT", Decimal("0.001"),
                                settlement_time_ms=NOW + 50, now_ms=NOW + 100)
        second = p.apply_funding("BTC_USDT", Decimal("0.001"),
                                 settlement_time_ms=NOW + 50, now_ms=NOW + 200)
        self.assertLess(first, Decimal("0"))
        self.assertEqual(second, Decimal("0"))

    def test_position_and_exposure_limits_block_new_positions(self):
        cfg = PortfolioConfig(max_positions=1)
        p = PaperPortfolio(Decimal("1000"), config=cfg)
        p.open_position(quote(), direction="LONG", quantity_base=Decimal("1"),
                        leverage=Decimal("2"), now_ms=NOW)
        with self.assertRaisesRegex(PortfolioError, "MAX_OPEN_POSITIONS"):
            p.open_position(quote("99", "99.2", symbol="ETH_USDT"), direction="SHORT",
                            quantity_base=Decimal("1"), leverage=Decimal("2"),
                            now_ms=NOW + 100)

    def test_daily_loss_trips_latched_circuit_breaker(self):
        cfg = PortfolioConfig(max_daily_loss_pct=Decimal("1"))
        p = PaperPortfolio(Decimal("1000"), config=cfg)
        p.open_position(quote(), direction="LONG", quantity_base=Decimal("1"),
                        leverage=Decimal("2"), now_ms=NOW)
        p.mark_prices({"BTC_USDT": Decimal("80")}, now_ms=NOW + 100)
        self.assertTrue(p.halted)
        with self.assertRaisesRegex(PortfolioError, "CIRCUIT_BREAKER_ACTIVE"):
            p.open_position(quote(), direction="LONG", quantity_base=Decimal("0.1"),
                            leverage=Decimal("1"), now_ms=NOW + 200)

    def test_halted_portfolio_can_still_close_position(self):
        p = PaperPortfolio(Decimal("1000"),
                           config=PortfolioConfig(max_daily_loss_pct=Decimal("1")))
        pos = p.open_position(quote(), direction="LONG", quantity_base=Decimal("1"),
                              leverage=Decimal("2"), now_ms=NOW)
        try:
            p.mark_prices({"BTC_USDT": Decimal("80")}, now_ms=NOW + 100)
        except PortfolioError:
            pass
        trade = p.close_position(pos.position_id, quote("79.8", "80"),
                                 now_ms=NOW + 200)
        self.assertEqual(trade.symbol, "BTC_USDT")
        self.assertEqual(len(p.positions), 0)

    def test_closed_trade_persists_entry_leverage_and_margin(self):
        p = PaperPortfolio(Decimal("1000"), config=PortfolioConfig(max_leverage=Decimal("10")))
        opened = p.open_position(
            quote(), direction="LONG", quantity_base=Decimal("1"),
            leverage=Decimal("7.5"), now_ms=NOW,
        )
        trade = p.close_position(opened.position_id, quote("101", "101.2"), now_ms=NOW + 100)
        self.assertEqual(trade.leverage, Decimal("7.5"))
        self.assertEqual(trade.margin_used, opened.margin_used)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "paper-state.json"
            p.save(path)
            restored = PaperPortfolio.load(path)
        self.assertEqual(restored.closed_trades[0].leverage, Decimal("7.5"))
        self.assertEqual(restored.closed_trades[0].margin_used, opened.margin_used)

    def test_state_round_trip_preserves_positions_and_halt(self):
        p = PaperPortfolio(Decimal("1000"))
        p.open_position(quote(), direction="LONG", quantity_base=Decimal("1"),
                        leverage=Decimal("2"), now_ms=NOW)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "paper-state.json"
            p.save(path)
            restored = PaperPortfolio.load(path)
        self.assertEqual(restored.cash_balance, p.cash_balance)
        self.assertEqual(len(restored.positions), 1)
        self.assertEqual(restored.equity, p.equity)

    def test_breaker_reset_requires_explicit_acknowledgement(self):
        p = PaperPortfolio(Decimal("1000"))
        p.halted = True
        p.halt_reason = "MAX_DAILY_LOSS"
        with self.assertRaisesRegex(PortfolioError, "EXPLICIT_RISK_ACKNOWLEDGEMENT_REQUIRED"):
            p.reset_circuit_breaker()
        p.reset_circuit_breaker(acknowledge_risk=True)
        self.assertFalse(p.halted)
        self.assertIsNone(p.halt_reason)

    def test_breaker_reset_requires_all_positions_closed(self):
        p = PaperPortfolio(Decimal("1000"))
        p.halted = True
        p.halt_reason = "MAX_DAILY_LOSS"
        p.positions["P00000001"] = PaperPosition(
            "P00000001", "BTC_USDT", "LONG", Decimal("1"), Decimal("100"), Decimal("100"),
            Decimal("100"), Decimal("0.05"), Decimal("2"), Decimal("50"), NOW,
        )
        with self.assertRaisesRegex(PortfolioError, "CLOSE_OPEN_POSITIONS_BEFORE_RESET"):
            p.reset_circuit_breaker(acknowledge_risk=True)

    def test_corrupt_state_fails_closed(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "bad.json"
            path.write_text("{broken", encoding="utf-8")
            with self.assertRaisesRegex(PortfolioError, "STATE_UNREADABLE"):
                PaperPortfolio.load(path)


if __name__ == "__main__":
    unittest.main()
