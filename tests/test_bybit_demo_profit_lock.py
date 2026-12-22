from decimal import Decimal as D
import unittest
import tempfile
from pathlib import Path
from types import SimpleNamespace

from mexc_beast.bybit_demo_runner import (
    _confirmed_position_reversal, _fresh_profit_exit_reason,
    load_profit_lock_state, persist_profit_lock_state,
)
from mexc_beast.bybit_demo_profit_lock import evaluate_profit_lock


class ProfitLockStateMachineTests(unittest.TestCase):
    def evaluate(self, record, current, *, gross=None, notional="10000", reversal=False):
        return evaluate_profit_lock(
            record, current_net_profit=D(current), notional_usdt=D(notional),
            current_gross_profit=None if gross is None else D(gross),
            reversal_confirmed=reversal,
        )

    def test_arms_early_after_small_fee_adjusted_net_profit(self):
        state, decision = self.evaluate(None, "0.06", notional="100")
        self.assertEqual(decision.action, "HOLD")
        self.assertEqual(decision.reason, "PROFIT_LOCK_ARMED")
        self.assertTrue(decision.armed)
        self.assertEqual(state["peak_net_profit"], "0.06")
        self.assertEqual(decision.exit_floor, D("0.05"))


    def test_arms_from_gross_price_profit_before_net_break_even(self):
        state, decision = self.evaluate(None, "-0.03", gross="0.12", notional="100")
        self.assertTrue(decision.armed)
        self.assertEqual(state["peak_gross_profit"], "0.12")
        self.assertEqual(state["peak_net_profit"], "0")

    def test_gross_peak_retracement_exits_once_net_is_positive(self):
        state, first = self.evaluate(None, "-0.02", gross="0.20", notional="100")
        self.assertEqual(first.action, "HOLD")
        _, decision = self.evaluate(state, "0.01", gross="0.15", notional="100")
        self.assertEqual(decision.action, "EXIT")
        self.assertEqual(decision.reason, "PROFIT_RETRACEMENT")

    def test_gross_retracement_never_forces_negative_net_close(self):
        state, _ = self.evaluate(None, "-0.02", gross="0.20", notional="100")
        _, decision = self.evaluate(state, "-0.01", gross="0.10", notional="100")
        self.assertEqual(decision.action, "HOLD")

    def test_doge_like_gross_retracement_waits_for_net_positive_recovery(self):
        # DOGE reached a gross peak, then fell below the gross lock floor while
        # fees and exit slippage still left the estimated net result negative.
        state, armed = self.evaluate(
            None, "-0.03558", gross="0.10445", notional="100"
        )
        self.assertTrue(armed.armed)

        state, pullback = self.evaluate(
            state, "-0.05645", gross="0.08356", notional="100"
        )
        self.assertEqual(pullback.action, "HOLD")
        self.assertEqual(
            pullback.reason, "PROFIT_FLOOR_BREACHED_WAIT_FOR_RECOVERY"
        )

        # Once a fresh position estimate becomes net-positive, the runner's
        # ordinary exit path must allow a close without a fixed USDT floor.
        recovered = {
            "symbol": "DOGEUSDT", "side": "Buy", "size": "2089",
            "avgPrice": "0.04785", "markPrice": "0.04793",
            "unrealisedPnl": "0.16712",
        }
        reason, _, blocked = _fresh_profit_exit_reason(
            recovered, fee_rate=D("0.0006"),
            lock_record=state, reversal=False,
        )
        self.assertEqual(reason, "POSITIVE_NET_PROFIT_EXIT")
        self.assertIsNone(blocked)

    def test_peak_is_persisted_and_updated(self):
        state, _ = self.evaluate(None, "10")
        updated, decision = self.evaluate(state, "15")
        self.assertEqual(updated["peak_net_profit"], "15")
        self.assertEqual(decision.action, "HOLD")

    def test_normal_pullback_does_not_exit_inside_allowance(self):
        state, _ = self.evaluate(None, "10")
        updated, decision = self.evaluate(state, "8.60")
        self.assertEqual(decision.action, "HOLD")
        self.assertEqual(updated["peak_net_profit"], "10")
        self.assertEqual(decision.exit_floor, D("8.50"))

    def test_large_pullback_exits_and_preserves_positive_net_profit(self):
        state, _ = self.evaluate(None, "10")
        _, decision = self.evaluate(state, "8.49")
        self.assertEqual(decision.action, "EXIT")
        self.assertEqual(decision.reason, "PROFIT_RETRACEMENT")
        self.assertEqual(decision.exit_floor, D("8.50"))

    def test_small_positive_profit_is_not_blocked_by_fixed_usdt_floor(self):
        state, _ = self.evaluate(None, "0.06", notional="100")
        _, decision = self.evaluate(state, "0.01", notional="100")
        self.assertEqual(decision.action, "EXIT")
        self.assertEqual(decision.reason, "PROFIT_RETRACEMENT")
        self.assertGreater(decision.current_net_profit, D("0"))

    def test_gap_to_zero_or_loss_does_not_force_ordinary_exit(self):
        state, _ = self.evaluate(None, "0.50", notional="100")
        updated, decision = self.evaluate(state, "-0.02", notional="100")
        self.assertEqual(decision.action, "HOLD")
        self.assertEqual(decision.reason, "PROFIT_FLOOR_BREACHED_WAIT_FOR_RECOVERY")
        self.assertEqual(updated["peak_net_profit"], "0.50")
        self.assertEqual(decision.exit_floor, D("0.4250"))

    def test_recovery_to_positive_exit_floor_allows_profit_exit(self):
        state, _ = self.evaluate(None, "0.50", notional="100")
        _, decision = self.evaluate(state, "0.425", notional="100")
        self.assertEqual(decision.action, "EXIT")
        self.assertEqual(decision.reason, "PROFIT_RETRACEMENT")

    def test_peak_40_exits_after_15_percent_giveback(self):
        state, _ = self.evaluate(None, "40")
        _, decision = self.evaluate(state, "33.99")
        self.assertEqual(decision.action, "EXIT")
        self.assertEqual(decision.exit_floor, D("34.00"))

    def test_confirmed_reversal_exits_positive_net_profit(self):
        state, _ = self.evaluate(None, "1")
        _, decision = self.evaluate(state, "0.50", reversal=True)
        self.assertEqual(decision.action, "EXIT")
        self.assertEqual(decision.reason, "REVERSAL_EXIT")

    def test_confirmed_reversal_exits_even_when_net_is_negative(self):
        state, _ = self.evaluate(None, "1")
        _, decision = self.evaluate(state, "-0.10", reversal=True)
        self.assertEqual(decision.action, "EXIT")
        self.assertEqual(decision.reason, "REVERSAL_EXIT")

    def test_unconfirmed_reversal_does_not_force_negative_pnl_exit(self):
        state, _ = self.evaluate(None, "1")
        _, decision = self.evaluate(state, "-0.10", reversal=False)
        self.assertEqual(decision.action, "HOLD")

    def test_activation_scales_with_notional(self):
        state, decision = self.evaluate(None, "2.50", notional="1000")
        self.assertTrue(decision.armed)
        self.assertEqual(state["peak_net_profit"], "2.50")
        _, small = self.evaluate(None, "2.50", notional="1000000")
        self.assertFalse(small.armed)

    def test_invalid_saved_state_fails_closed(self):
        with self.assertRaises(ValueError):
            self.evaluate({"peak_net_profit": "NaN", "armed": "true"}, "5")

    def test_negative_peak_is_not_accepted(self):
        with self.assertRaises(ValueError):
            self.evaluate({"peak_net_profit": "-1", "armed": "false"}, "1")

    def test_four_timeframe_reversal_requires_min1_min5_and_three_of_four(self):
        rows = SimpleNamespace(
            signal=None,
            rejection=("TIMEFRAME_DIVERGENCE_DETAIL:Min1=SHORT:-0.2%(strong);"
                       "Min5=SHORT:-0.3%(strong);Min15=SHORT:-0.4%(strong);"
                       "Min60=LONG:+0.8%(strong)",),
        )
        self.assertTrue(_confirmed_position_reversal(rows, "LONG"))
        weak_confirmation = SimpleNamespace(
            signal=None,
            rejection=("TIMEFRAME_DIVERGENCE_DETAIL:Min1=SHORT:-0.2%(strong);"
                       "Min5=SHORT:-0.3%(strong);Min15=LONG:+0.4%(strong);"
                       "Min60=LONG:+0.8%(strong)",),
        )
        self.assertFalse(_confirmed_position_reversal(weak_confirmation, "LONG"))

    def test_reversal_does_not_trigger_without_min1_and_min5_alignment(self):
        rows = SimpleNamespace(
            signal=None,
            rejection=("TIMEFRAME_DIVERGENCE_DETAIL:Min1=LONG:+0.2%(strong);"
                       "Min5=SHORT:-0.3%(strong);Min15=SHORT:-0.4%(strong);"
                       "Min60=SHORT:-0.8%(strong)",),
        )
        self.assertFalse(_confirmed_position_reversal(rows, "LONG"))

    def test_profit_lock_state_round_trips_atomically(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "profit-lock.json"
            expected = {"BTCUSDT:LONG": {"peak_net_profit": "12.5", "peak_gross_profit": "0", "armed": "true"}}
            persist_profit_lock_state(path, expected)
            self.assertEqual(load_profit_lock_state(path), expected)

    def test_corrupt_profit_lock_state_fails_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "profit-lock.json"
            path.write_text('{"schema_version":1,"positions":{"BTCUSDT:LONG":{"peak_net_profit":"NaN","armed":"true"}}}')
            with self.assertRaises(ValueError):
                load_profit_lock_state(path)


if __name__ == "__main__":
    unittest.main()
