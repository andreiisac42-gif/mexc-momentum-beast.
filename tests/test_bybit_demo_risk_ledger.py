import json
import tempfile
import unittest
from datetime import datetime, timezone
from decimal import Decimal as D
from pathlib import Path

from mexc_beast.bybit_demo_runner import DemoRiskLedger


class DemoRiskLedgerCurrencyTests(unittest.TestCase):
    def test_legacy_account_usd_peak_is_migrated_without_losing_daily_baseline(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "risk.json"
            today = datetime.now(timezone.utc).date().isoformat()
            path.write_text(json.dumps({
                "utc_date": today,
                "day_start_equity": "50000",
                "peak_equity": "146698.30449106",
            }))
            ledger = DemoRiskLedger(path)
            daily_loss, drawdown = ledger.update(
                D("49043.28805834"),
                account_equity_usd=D("145882.4775455"),
            )
            self.assertLess(daily_loss, D("3"))
            self.assertEqual(drawdown, (D("50000") - D("49043.28805834")) / D("50000") * D("100"))
            saved = json.loads(path.read_text())
            self.assertEqual(saved["schema_version"], 2)
            self.assertEqual(saved["equity_currency"], "USDT")
            self.assertEqual(saved["day_start_equity"], "50000")
            self.assertEqual(saved["peak_equity"], "50000")
            self.assertEqual(saved["legacy_peak_equity_usd"], "146698.30449106")
            self.assertIn("account-wide USD", saved["migration_note"])

    def test_ambiguous_legacy_peak_fails_closed(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "risk.json"
            today = datetime.now(timezone.utc).date().isoformat()
            original = {
                "utc_date": today,
                "day_start_equity": "50000",
                "peak_equity": "80000",
            }
            path.write_text(json.dumps(original))
            ledger = DemoRiskLedger(path)
            with self.assertRaisesRegex(ValueError, "denomination is ambiguous"):
                ledger.update(D("49000"), account_equity_usd=D("145000"))
            self.assertEqual(json.loads(path.read_text()), original)

    def test_current_usdt_peak_keeps_real_drawdown(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "risk.json"
            today = datetime.now(timezone.utc).date().isoformat()
            path.write_text(json.dumps({
                "schema_version": 2,
                "equity_currency": "USDT",
                "utc_date": today,
                "day_start_equity": "50000",
                "peak_equity": "52000",
            }))
            ledger = DemoRiskLedger(path)
            daily_loss, drawdown = ledger.update(
                D("49000"), account_equity_usd=D("145000")
            )
            self.assertEqual(daily_loss, D("2"))
            self.assertEqual(drawdown, D("5.769230769230769230769230769"))


if __name__ == "__main__":
    unittest.main()
