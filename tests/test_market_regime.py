import unittest
from dataclasses import replace
from decimal import Decimal

from mexc_beast.market.candles import Candle
from mexc_beast.market.regime import assess_market_regime, leverage_cap_for_regime


class MarketRegimeTests(unittest.TestCase):
    def candles(self, *, rising=True, volatile=False):
        rows = []
        start = 1_800_000_000
        price = Decimal("100")
        for i in range(60):
            if rising:
                price += Decimal("0.20")
            else:
                price -= Decimal("0.20")
            spread = Decimal("3") if volatile else Decimal("0.10")
            rows.append(Candle(
                symbol="BTC_USDT", interval="Min1", timestamp=start + i * 60,
                open=price, high=price + spread, low=price - spread,
                close=price, volume=Decimal("100"), amount=None,
            ))
        return rows, start + 60 * 60

    def test_uptrend_is_classified(self):
        rows, now = self.candles()
        result = assess_market_regime(rows, now_seconds=now)
        self.assertEqual(result.name, "TREND_UP")
        self.assertEqual(result.directional_bias, "LONG")

    def test_downtrend_is_classified(self):
        rows, now = self.candles(rising=False)
        result = assess_market_regime(rows, now_seconds=now)
        self.assertEqual(result.name, "TREND_DOWN")
        self.assertEqual(result.directional_bias, "SHORT")

    def test_high_volatility_caps_leverage(self):
        rows, now = self.candles(volatile=True)
        result = assess_market_regime(rows, now_seconds=now)
        self.assertEqual(result.name, "HIGH_VOLATILITY")
        self.assertEqual(leverage_cap_for_regime(result.name, "LONG", "LONG"), Decimal("5"))

    def test_opposing_trend_caps_leverage(self):
        self.assertEqual(leverage_cap_for_regime("TREND_UP", "SHORT", "LONG"), Decimal("5"))

    def test_low_confidence_reduces_leverage(self):
        self.assertEqual(leverage_cap_for_regime("TREND_UP", "LONG", "LONG", 30), Decimal("3"))
        self.assertEqual(leverage_cap_for_regime("TREND_UP", "LONG", "LONG", 50), Decimal("5"))
        self.assertEqual(leverage_cap_for_regime("TREND_UP", "LONG", "LONG", 65), Decimal("10"))

    def test_rejects_open_or_mixed_candles(self):
        rows, now = self.candles()
        with self.assertRaises(ValueError):
            assess_market_regime(rows, now_seconds=now - 1)
        rows[-1] = replace(rows[-1], symbol="ETH_USDT")
        with self.assertRaises(ValueError):
            assess_market_regime(rows, now_seconds=now)


if __name__ == "__main__":
    unittest.main()
