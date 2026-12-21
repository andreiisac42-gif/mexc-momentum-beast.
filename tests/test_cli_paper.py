import subprocess
import sys
import unittest
from types import SimpleNamespace

from mexc_beast.cli import _ranked_entry_symbols


class PaperCliTests(unittest.TestCase):
    def test_ranked_entry_symbols_accepts_scan_row_objects(self):
        rows = [SimpleNamespace(symbol='btc_usdt'), SimpleNamespace(symbol='ETH_USDT')]
        self.assertEqual(_ranked_entry_symbols(rows), ['BTC_USDT', 'ETH_USDT'])

    def test_paper_commands_are_registered_and_help_is_available(self):
        for command in ("market-replay", "paper-scan", "paper-loop", "paper-status", "paper-report",
                        "paper-close", "paper-close-all", "paper-reset-breaker"):
            result = subprocess.run(
                [sys.executable, "-m", "mexc_beast", command, "--help"],
                capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(result.returncode, 0, msg=result.stderr)
            self.assertIn("usage:", result.stdout.lower())
        loop = subprocess.run(
            [sys.executable, "-m", "mexc_beast", "paper-loop", "--help"],
            capture_output=True, text=True, timeout=15,
        )
        self.assertIn("--interval-seconds", loop.stdout)
        self.assertIn("--journal-path", loop.stdout)


if __name__ == "__main__":
    unittest.main()
