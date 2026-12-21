from decimal import Decimal as D
from pathlib import Path
import tempfile
import unittest

from mexc_beast.bybit_demo_profit_exit import estimate_net_profit, should_take_profit
from mexc_beast.bybit_demo_runner import manage_fee_aware_profit_exits


class FeeAwareProfitExitTests(unittest.TestCase):
    def position(self, *, gross="1.00", mark="101", size="1", entry="100"):
        return {
            "symbol": "BTCUSDT", "side": "Buy", "size": size,
            "avgPrice": entry, "markPrice": mark, "unrealisedPnl": gross,
        }

    def test_gross_profit_is_not_enough_when_fees_consume_it(self):
        estimate = estimate_net_profit(
            self.position(gross="0.10", mark="100.10"),
            taker_fee_rate=D("0.0006"),
        )
        self.assertIsNotNone(estimate)
        self.assertLess(estimate.estimated_net_pnl, D("0"))
        self.assertFalse(should_take_profit(estimate))

    def test_closes_only_after_net_profit_clears_minimum(self):
        estimate = estimate_net_profit(
            self.position(gross="1.00", mark="101"),
            taker_fee_rate=D("0.0006"),
        )
        self.assertIsNotNone(estimate)
        self.assertGreater(estimate.estimated_net_pnl, D("0.05"))
        self.assertTrue(should_take_profit(estimate))


    def test_fixed_close_threshold_is_exactly_twenty_cents_net(self):
        estimate = estimate_net_profit(
            self.position(gross="0.3408", mark="101"),
            taker_fee_rate=D("0.0006"),
        )
        self.assertIsNotNone(estimate)
        self.assertEqual(estimate.close_threshold, D("0.20"))
        self.assertEqual(estimate.estimated_net_pnl, D("0.2000"))
        self.assertTrue(should_take_profit(estimate))

    def test_slippage_reserve_reduces_net_profit(self):
        base = estimate_net_profit(
            self.position(gross="0.50", mark="100.50"),
            taker_fee_rate=D("0.0006"), slippage_rate=D("0"),
        )
        buffered = estimate_net_profit(
            self.position(gross="0.50", mark="100.50"),
            taker_fee_rate=D("0.0006"), slippage_rate=D("0.002"),
        )
        self.assertGreater(base.estimated_net_pnl, buffered.estimated_net_pnl)

    def test_supplied_open_fee_is_used(self):
        position = self.position(gross="1.00", mark="101")
        position["openFee"] = "0.25"
        estimate = estimate_net_profit(position, taker_fee_rate=D("0.0006"))
        self.assertEqual(estimate.estimated_entry_fee, D("0.25"))

    def test_invalid_or_missing_market_data_fails_closed(self):
        self.assertIsNone(estimate_net_profit(
            {"symbol": "BTCUSDT", "size": "1", "avgPrice": "100"},
            taker_fee_rate=D("0.0006"),
        ))
        bad = self.position()
        bad["unrealisedPnl"] = "NaN"
        self.assertIsNone(estimate_net_profit(bad, taker_fee_rate=D("0.0006")))

    def test_negative_gross_pnl_is_valid_and_never_triggers_profit_exit(self):
        estimate = estimate_net_profit(
            self.position(gross="-0.10", mark="99.90"),
            taker_fee_rate=D("0.0006"),
        )
        self.assertIsNotNone(estimate)
        self.assertLess(estimate.estimated_net_pnl, D("0"))
        self.assertFalse(should_take_profit(estimate))

    def test_missing_exchange_pnl_is_reconstructed_from_side_and_prices(self):
        position = {
            "symbol": "NEARUSDT", "side": "Sell", "size": "100",
            "avgPrice": "2.192", "markPrice": "2.196",
        }
        estimate = estimate_net_profit(position, taker_fee_rate=D("0.0006"))
        self.assertIsNotNone(estimate)
        self.assertEqual(estimate.gross_unrealised_pnl, D("-0.400"))
        self.assertFalse(should_take_profit(estimate))

    def test_accepts_spelling_alias_for_exchange_pnl(self):
        position = self.position(gross="1.00", mark="101")
        position["unrealisedPnl"] = None
        position["unrealizedPnl"] = "1.00"
        estimate = estimate_net_profit(position, taker_fee_rate=D("0.0006"))
        self.assertIsNotNone(estimate)
        self.assertEqual(estimate.gross_unrealised_pnl, D("1.00"))

    def test_plan_only_profit_exit_calculates_but_never_submits_close(self):
        class ReadOnlyPrivate:
            close_calls = 0

            def get_taker_fee_rate(self, symbol):
                return D("0.0006")

            def close_position_market(self, position):
                self.close_calls += 1
                raise AssertionError("plan-only must never submit a close")

        private = ReadOnlyPrivate()
        position = self.position(gross="1.00", mark="101")
        with tempfile.TemporaryDirectory() as directory:
            faults = manage_fee_aware_profit_exits(
                private, [position], {"BTCUSDT": "LONG"}, set(),
                Path(directory) / "position-state.json", dry_run=True,
            )
            self.assertEqual(faults, [])
            self.assertEqual(private.close_calls, 0)


if __name__ == "__main__":
    unittest.main()
