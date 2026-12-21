import unittest

from mexc_beast.bybit_demo_runner import remaining_demo_order_budget


class DemoOrderBudgetTests(unittest.TestCase):
    def test_default_single_order_budget(self):
        self.assertEqual(remaining_demo_order_budget(1, 0), 1)

    def test_budget_is_exhausted_after_first_attempt(self):
        self.assertEqual(remaining_demo_order_budget(1, 1), 0)

    def test_larger_budget_decreases_by_attempts(self):
        self.assertEqual(remaining_demo_order_budget(3, 1), 2)

    def test_attempts_above_limit_stay_at_zero(self):
        self.assertEqual(remaining_demo_order_budget(1, 4), 0)

    def test_invalid_order_limit_is_rejected(self):
        for value in (0, 11, -1):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    remaining_demo_order_budget(value, 0)

    def test_negative_attempt_count_is_rejected(self):
        with self.assertRaises(ValueError):
            remaining_demo_order_budget(1, -1)


if __name__ == "__main__":
    unittest.main()
