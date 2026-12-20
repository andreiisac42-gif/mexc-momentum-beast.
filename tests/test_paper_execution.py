import unittest
from decimal import Decimal

from mexc_beast.paper.execution import (
    ExecutionQuote,
    PaperExecutionConfig,
    PaperExecutionError,
    funding_cashflow,
    simulate_market_fill,
)


NOW = 1_800_000_000_000


def quote(**overrides):
    values = {
        "symbol": "BTC_USDT",
        "bid": Decimal("100"),
        "ask": Decimal("100.2"),
        "observed_at_ms": NOW,
        "bid_depth_notional": Decimal("100000"),
        "ask_depth_notional": Decimal("100000"),
        "synchronized": True,
    }
    values.update(overrides)
    return ExecutionQuote(**values)


class PaperExecutionTests(unittest.TestCase):
    def test_buy_crosses_ask_and_pays_fee(self):
        fill = simulate_market_fill(
            quote(), side="BUY", quantity_base=Decimal("1"),
            now_ms=NOW + 100,
        )
        self.assertGreater(fill.fill_price, Decimal("100.2"))
        self.assertGreater(fill.fee, Decimal("0"))
        self.assertEqual(fill.side, "BUY")

    def test_sell_crosses_bid_and_receives_adverse_slippage(self):
        fill = simulate_market_fill(
            quote(), side="SELL", quantity_base=Decimal("1"),
            now_ms=NOW + 100,
        )
        self.assertLess(fill.fill_price, Decimal("100"))
        self.assertGreater(fill.fee, Decimal("0"))

    def test_larger_order_has_no_less_market_impact(self):
        small = simulate_market_fill(
            quote(), side="BUY", quantity_base=Decimal("1"), now_ms=NOW,
        )
        large = simulate_market_fill(
            quote(), side="BUY", quantity_base=Decimal("100"), now_ms=NOW,
        )
        self.assertGreaterEqual(large.slippage_bps, small.slippage_bps)

    def test_slippage_is_bounded(self):
        cfg = PaperExecutionConfig(max_slippage_bps=Decimal("8"))
        fill = simulate_market_fill(
            quote(ask_depth_notional=Decimal("1")),
            side="BUY", quantity_base=Decimal("1000"),
            now_ms=NOW, config=cfg,
        )
        self.assertEqual(fill.slippage_bps, Decimal("8"))

    def test_stale_quote_is_rejected(self):
        with self.assertRaisesRegex(PaperExecutionError, "STALE_MARKET_QUOTE"):
            simulate_market_fill(
                quote(), side="BUY", quantity_base=Decimal("1"),
                now_ms=NOW + 3000,
            )

    def test_unsynchronized_quote_is_rejected(self):
        with self.assertRaisesRegex(PaperExecutionError, "UNSYNCHRONIZED"):
            simulate_market_fill(
                quote(synchronized=False), side="BUY",
                quantity_base=Decimal("1"), now_ms=NOW,
            )

    def test_crossed_quote_is_rejected(self):
        with self.assertRaises(PaperExecutionError):
            simulate_market_fill(
                quote(bid=Decimal("101"), ask=Decimal("100")),
                side="BUY", quantity_base=Decimal("1"), now_ms=NOW,
            )

    def test_invalid_side_and_quantity_are_rejected(self):
        with self.assertRaises(PaperExecutionError):
            simulate_market_fill(
                quote(), side="HOLD", quantity_base=Decimal("1"), now_ms=NOW,
            )
        with self.assertRaises(PaperExecutionError):
            simulate_market_fill(
                quote(), side="BUY", quantity_base=Decimal("0"), now_ms=NOW,
            )

    def test_positive_funding_is_paid_by_long_and_received_by_short(self):
        long_flow = funding_cashflow(
            direction="LONG", position_notional=Decimal("1000"),
            funding_rate=Decimal("0.001"),
        )
        short_flow = funding_cashflow(
            direction="SHORT", position_notional=Decimal("1000"),
            funding_rate=Decimal("0.001"),
        )
        self.assertEqual(long_flow, Decimal("-1.000"))
        self.assertEqual(short_flow, Decimal("1.000"))

    def test_negative_funding_reverses_cashflow(self):
        long_flow = funding_cashflow(
            direction="LONG", position_notional=Decimal("1000"),
            funding_rate=Decimal("-0.001"),
        )
        self.assertEqual(long_flow, Decimal("1.000"))

    def test_zero_funding_has_no_cashflow(self):
        self.assertEqual(
            funding_cashflow(
                direction="SHORT", position_notional=Decimal("1000"),
                funding_rate=Decimal("0"),
            ),
            Decimal("0"),
        )


if __name__ == "__main__":
    unittest.main()
