import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from mexc_beast.core.config import load_config
from mexc_beast.core.models import MarketSnapshot
from mexc_beast.market.quality import validate_snapshot
from mexc_beast.risk.guards import RiskContext, check_trade


class FoundationTests(unittest.TestCase):
    def test_config_is_paper_only(self):
        cfg = load_config(Path("config/default.toml"))
        self.assertEqual(cfg.mode, "paper")
        self.assertFalse(cfg.live_trading_enabled)

    def test_stale_market_data_is_rejected(self):
        snapshot = MarketSnapshot(
            "BTC/USDT", Decimal("100"), Decimal("99"), Decimal("101"),
            Decimal("1000"), datetime.now(timezone.utc) - timedelta(seconds=20),
        )
        self.assertEqual(validate_snapshot(snapshot, 5)[1], "STALE_MARKET_DATA")

    def test_risk_blocks_stale_data(self):
        ctx = RiskContext(Decimal("75"), Decimal("0"), Decimal("1"),
                          Decimal("0"), 0, 2, False)
        result = check_trade(ctx, max_leverage=3, position_risk=Decimal(".005"),
                             total_exposure=Decimal(".30"), daily_loss=Decimal(".03"),
                             max_positions=2)
        self.assertFalse(result.allowed)
        self.assertEqual(result.reason, "STALE_MARKET_DATA")


if __name__ == "__main__":
    unittest.main()
