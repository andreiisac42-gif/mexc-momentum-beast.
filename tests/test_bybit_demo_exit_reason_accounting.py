import unittest
from types import SimpleNamespace

from mexc_beast.bybit_demo_runner import _classify_profit_exit_reason


class ProfitExitReasonAccountingTests(unittest.TestCase):
    def test_confirmed_reversal_takes_priority(self):
        decision = SimpleNamespace(action="EXIT", reason="PROFIT_RETRACEMENT")
        self.assertEqual(
            _classify_profit_exit_reason(reversal_exit=True, decision=decision),
            "CONFIRMED_REVERSAL_EXIT",
        )

    def test_positive_profit_lock_retracement_keeps_its_own_reason(self):
        decision = SimpleNamespace(action="EXIT", reason="PROFIT_RETRACEMENT")
        self.assertEqual(
            _classify_profit_exit_reason(reversal_exit=False, decision=decision),
            "PROFIT_RETRACEMENT",
        )

    def test_ordinary_positive_net_exit_keeps_positive_exit_reason(self):
        decision = SimpleNamespace(action="HOLD", reason="PEAK_UPDATED")
        self.assertEqual(
            _classify_profit_exit_reason(reversal_exit=False, decision=decision),
            "POSITIVE_NET_PROFIT_EXIT",
        )


if __name__ == "__main__":
    unittest.main()
