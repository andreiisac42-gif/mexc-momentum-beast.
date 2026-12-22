import unittest

from mexc_beast.bybit_demo_runner import remaining_demo_order_budget


class DemoOrderBudgetTests(unittest.TestCase):
    def test_zero_budget_means_unlimited_entries(self):
        self.assertIsNone(remaining_demo_order_budget(0, 0))
        self.assertIsNone(remaining_demo_order_budget(0, 1000))

    def test_finite_budget_decreases_by_attempts(self):
        self.assertEqual(remaining_demo_order_budget(1, 0), 1)
        self.assertEqual(remaining_demo_order_budget(3, 1), 2)

    def test_budget_is_exhausted_after_limit(self):
        self.assertEqual(remaining_demo_order_budget(1, 1), 0)
        self.assertEqual(remaining_demo_order_budget(1, 4), 0)

    def test_invalid_order_limit_is_rejected(self):
        for value in (11, -1):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    remaining_demo_order_budget(value, 0)

    def test_negative_attempt_count_is_rejected(self):
        with self.assertRaises(ValueError):
            remaining_demo_order_budget(1, -1)


if __name__ == "__main__":
    unittest.main()
