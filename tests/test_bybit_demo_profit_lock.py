from decimal import Decimal as D
import unittest

from mexc_beast.bybit_demo_profit_lock import evaluate_profit_lock


class ProfitLockStateMachineTests(unittest.TestCase):
    def evaluate(self, record, current, *, notional="10000", reversal=False):
        return evaluate_profit_lock(
            record, current_net_profit=D(current), notional_usdt=D(notional),
            reversal_confirmed=reversal,
        )

    def test_arms_after_net_profit_activation_and_keeps_running(self):
        state, decision = self.evaluate(None, "5")
        self.assertEqual(decision.action, "HOLD")
        self.assertEqual(decision.reason, "PROFIT_LOCK_ARMED")
        self.assertTrue(decision.armed)
        self.assertEqual(state["peak_net_profit"], "5")

    def test_peak_is_persisted_and_updated(self):
        state, _ = self.evaluate(None, "10")
        updated, decision = self.evaluate(state, "15")
        self.assertEqual(updated["peak_net_profit"], "15")
        self.assertEqual(decision.action, "HOLD")

    def test_normal_pullback_does_not_exit_inside_allowance(self):
        state, _ = self.evaluate(None, "10")
        updated, decision = self.evaluate(state, "8")
        self.assertEqual(decision.action, "HOLD")
        self.assertEqual(updated["peak_net_profit"], "10")

    def test_large_pullback_exits_and_preserves_positive_floor(self):
        state, _ = self.evaluate(None, "10")
        _, decision = self.evaluate(state, "7")
        self.assertEqual(decision.action, "EXIT")
        self.assertEqual(decision.reason, "PROFIT_RETRACEMENT")
        self.assertEqual(decision.exit_floor, D("7.50"))

    def test_peak_40_exits_after_25_percent_giveback(self):
        state, _ = self.evaluate(None, "40")
        _, decision = self.evaluate(state, "29.99")
        self.assertEqual(decision.action, "EXIT")
        self.assertEqual(decision.exit_floor, D("30.00"))

    def test_confirmed_reversal_exits_positive_net_profit(self):
        state, _ = self.evaluate(None, "1")
        _, decision = self.evaluate(state, "0.50", reversal=True)
        self.assertEqual(decision.action, "EXIT")
        self.assertEqual(decision.reason, "REVERSAL_EXIT")

    def test_no_reversal_exit_when_net_is_below_locked_floor(self):
        state, _ = self.evaluate(None, "1")
        _, decision = self.evaluate(state, "-0.10", reversal=True)
        self.assertEqual(decision.action, "HOLD")

    def test_activation_scales_with_notional(self):
        state, decision = self.evaluate(None, "2.50", notional="100000")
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


if __name__ == "__main__":
    unittest.main()
