import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path

from mexc_beast.bybit_demo_runner import DemoRiskLedger


class DemoRiskLedgerCurrencyTests(unittest.TestCase):
    def write_state(self, path, state):
        path.write_text(json.dumps(state), encoding="utf-8")

    def test_same_day_legacy_v1_baseline_is_reinitialized_without_daily_stop(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "risk.json"
            today = datetime.now(timezone.utc).date().isoformat()
            self.write_state(path, {
                "utc_date": today,
                "day_start_equity": "50000",
                "peak_equity": "146698.30449106",
            })
            ledger = DemoRiskLedger(path)
            daily_loss, drawdown = ledger.update(
                D("48616.36802583"), account_equity_usd=D("144848.304")
            )
            self.assertEqual(daily_loss, D("0"))
            self.assertEqual(drawdown, D("0"))
            self.assertEqual(ledger.data["day_start_equity"], "48616.36802583")
            self.assertEqual(ledger.data["peak_equity"], "48616.36802583")
    def test_previous_v2_migration_is_reinitialized_without_daily_stop(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "risk.json"
            today = datetime.now(timezone.utc).date().isoformat()
            self.write_state(path, {
                "schema_version": 2,
                "equity_currency": "USDT",
                "utc_date": today,
                "day_start_equity": "50000",
                "peak_equity": "50000",
                "legacy_peak_equity_usd": "146698.30449106",
                "migration_note": (
                    "Legacy peak matched account-wide USD equity; preserved separately. "
                    "USDT drawdown baseline starts from verified current USDT equity."
                ),
            })
            ledger = DemoRiskLedger(path)
            daily_loss, drawdown = ledger.update(
                D("48616.36802583"), account_equity_usd=D("144848.304")
            )
            self.assertEqual(daily_loss, D("0"))
            self.assertEqual(drawdown, D("0"))
            self.assertEqual(ledger.data["peak_equity"], "48616.36802583")
            restarted = DemoRiskLedger(path)
            _, later_drawdown = restarted.update(
                D("48000"), account_equity_usd=D("144000")
            )
            self.assertEqual(restarted.data["peak_equity"], "48616.36802583")
            self.assertGreater(later_drawdown, D("0"))

    def test_ambiguous_legacy_peak_is_reinitialized_for_drawdown(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "risk.json"
            today = datetime.now(timezone.utc).date().isoformat()
            self.write_state(path, {
                "utc_date": today,
                "day_start_equity": "50000",
                "peak_equity": "80000",
            })
            ledger = DemoRiskLedger(path)
            daily_loss, drawdown = ledger.update(
                D("49000"), account_equity_usd=D("145000")
            )
            self.assertEqual(daily_loss, D("0"))
            self.assertEqual(drawdown, D("0"))
            self.assertEqual(ledger.data["peak_equity"], "49000")
    def test_native_v2_usdt_baseline_keeps_daily_loss_and_drawdown(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "risk.json"
            today = datetime.now(timezone.utc).date().isoformat()
            self.write_state(path, {
                "schema_version": 2,
                "equity_currency": "USDT",
                "utc_date": today,
                "day_start_equity": "50000",
                "peak_equity": "52000",
            })
            ledger = DemoRiskLedger(path)
            daily_loss, drawdown = ledger.update(D("49000"), account_equity_usd=D("145000"))
            self.assertEqual(daily_loss, D("2"))
            self.assertEqual(drawdown, D("5.769230769230769230769230769"))
            saved = json.loads(path.read_text(encoding="utf-8"))
            self.assertTrue(saved["daily_baseline_verified"])

    def test_new_utc_day_starts_from_first_observed_usdt_equity(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "risk.json"
            yesterday = (
                datetime.now(timezone.utc).date() - timedelta(days=1)
            ).isoformat()
            self.write_state(path, {
                "utc_date": yesterday,
                "day_start_equity": "50000",
                "peak_equity": "146698.30449106",
            })
            ledger = DemoRiskLedger(path)
            daily_loss, drawdown = ledger.update(
                D("48616.36802583"), account_equity_usd=D("144848.304")
            )
            self.assertEqual(daily_loss, D("0"))
            self.assertEqual(ledger.data["day_start_equity"], "48616.36802583")
            self.assertEqual(ledger.data["peak_equity"], "48616.36802583")
            self.assertTrue(ledger.data["daily_baseline_verified"])
            self.assertEqual(ledger.data["equity_currency"], "USDT")


if __name__ == "__main__":
    unittest.main()
