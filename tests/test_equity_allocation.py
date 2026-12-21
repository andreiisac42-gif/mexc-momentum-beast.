import unittest
from decimal import Decimal
from types import SimpleNamespace

from mexc_beast.paper.allocation import equity_scaled_portfolio_config
from mexc_beast.paper.engine import PaperEngineConfig, PaperTradingEngine
from mexc_beast.paper.portfolio import PaperPortfolio, PortfolioConfig
from mexc_beast.exchange.mexc.contract_specs import MexcContractSpec
from mexc_beast.market.order_flow import OrderFlowMetrics
from mexc_beast.paper.execution import ExecutionQuote
from mexc_beast.strategies.multitimeframe import MomentumSignal, TimeframeMomentum

NOW = 1_800_000_000_000
SPEC = MexcContractSpec(
    "BTC_USDT", Decimal("0.0001"), Decimal("1"), Decimal("1"), Decimal("1000000")
)


def make_signal():
    frames = tuple(
        TimeframeMomentum(name, Decimal("0.5"), "LONG", True)
        for name in ("Min1", "Min5", "Min15", "Min60")
    )
    return MomentumSignal(
        "BTC_USDT", "LONG", 90, frames, Decimal("2"),
        ("ALL_TIMEFRAMES_ALIGNED",),
    )


def make_metrics():
    return OrderFlowMetrics(
        symbol="BTC_USDT", levels_used=10,
        bid_depth_quantity=Decimal("100"), ask_depth_quantity=Decimal("30"),
        imbalance=Decimal("0.5"), spread_bps=Decimal("5"),
        mid_price=Decimal("100.1"), microprice=Decimal("100.12"),
        microprice_edge_bps=Decimal("2"), received_at_ms=NOW,
    )


def make_quote():
    return ExecutionQuote(
        symbol="BTC_USDT", bid=Decimal("100"), ask=Decimal("100.2"),
        observed_at_ms=NOW, bid_depth_notional=Decimal("100000"),
        ask_depth_notional=Decimal("100000"), synchronized=True,
    )


class EquityAllocationTests(unittest.TestCase):
    def test_position_and_exposure_limits_grow_with_equity(self):
        base = PortfolioConfig(
            max_leverage=Decimal("500"),
            max_position_notional=Decimal("200"),
            max_gross_exposure=Decimal("2000"),
        )
        grown = equity_scaled_portfolio_config(base, Decimal("1250"))
        self.assertEqual(grown.max_position_notional, Decimal("250.00"))
        self.assertEqual(grown.max_gross_exposure, Decimal("2500.0"))

    def test_position_and_exposure_limits_shrink_with_drawdown(self):
        base = PortfolioConfig(
            max_leverage=Decimal("500"),
            max_position_notional=Decimal("200"),
            max_gross_exposure=Decimal("2000"),
        )
        reduced = equity_scaled_portfolio_config(base, Decimal("800"))
        self.assertEqual(reduced.max_position_notional, Decimal("160.00"))
        self.assertEqual(reduced.max_gross_exposure, Decimal("1600.0"))

    def test_invalid_equity_is_rejected(self):
        with self.assertRaises(ValueError):
            equity_scaled_portfolio_config(PortfolioConfig(), Decimal("0"))

    def test_previous_loss_does_not_increase_next_position_size(self):
        config = PortfolioConfig(
            max_leverage=Decimal("500"),
            max_position_notional=Decimal("1000"),
            max_gross_exposure=Decimal("3000"),
        )
        clean = PaperPortfolio(Decimal("1000"), config=config)
        after_loss = PaperPortfolio(Decimal("1000"), config=config)
        after_loss.closed_trades.append(SimpleNamespace(net_pnl=Decimal("-2")))
        engine_config = PaperEngineConfig(
            minimum_score=70,
            minimum_volume_ratio=Decimal("1.2"),
            position_equity_fraction=Decimal("0.15"),
            maximum_spread_bps=Decimal("20"),
            minimum_abs_imbalance=Decimal("0.03"),
            auto_leverage=True,
            recovery_sizing=False,
            max_trade_risk_fraction=Decimal("0.0025"),
            max_recovery_risk_fraction=Decimal("0.0025"),
        )
        signal = make_signal()
        metrics = make_metrics()
        quote = make_quote()
        a = PaperTradingEngine(clean, engine_config).evaluate_entry(
            signal, metrics, quote, contract_spec=SPEC, now_ms=NOW + 100
        )
        b = PaperTradingEngine(after_loss, engine_config).evaluate_entry(
            signal, metrics, quote, contract_spec=SPEC, now_ms=NOW + 100
        )
        self.assertTrue(a.accepted, a.reason)
        self.assertTrue(b.accepted, b.reason)
        self.assertEqual(a.position.entry_notional, b.position.entry_notional)
        self.assertIn("recovery_step=0", b.reason)
        self.assertIn("risk_budget=0.250%", b.reason)


if __name__ == "__main__":
    unittest.main()
