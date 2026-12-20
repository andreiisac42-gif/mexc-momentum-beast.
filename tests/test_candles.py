import unittest
from decimal import Decimal

from mexc_beast.market.candles import (
    CandleDataError, assess_candle_quality, parse_mexc_klines, resample_candles,
)


def payload(times):
    return {
        "time": times,
        "open": [str(100 + i) for i in range(len(times))],
        "high": [str(102 + i) for i in range(len(times))],
        "low": [str(99 + i) for i in range(len(times))],
        "close": [str(101 + i) for i in range(len(times))],
        "vol": ["2"] * len(times),
        "amount": ["200"] * len(times),
    }


class CandleTests(unittest.TestCase):
    def test_parse_columnar_mexc_response(self):
        rows = parse_mexc_klines("BTC_USDT", "Min1", payload([600, 660]))
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0].close, Decimal("101"))
        self.assertEqual(rows[0].amount, Decimal("200"))

    def test_rejects_mismatched_columns(self):
        raw = payload([600, 660])
        raw["close"] = ["100"]
        with self.assertRaises(CandleDataError):
            parse_mexc_klines("BTC_USDT", "Min1", raw)

    def test_quality_detects_gap_and_duplicate(self):
        rows = parse_mexc_klines("BTC_USDT", "Min1", payload([600, 600, 780]))
        quality = assess_candle_quality(rows, now_seconds=900, max_age_seconds=600)
        self.assertFalse(quality.valid)
        self.assertEqual(quality.duplicates, 1)
        self.assertEqual(quality.gaps, 2)

    def test_irregular_timestamp_gap_is_counted(self):
        rows = parse_mexc_klines("BTC_USDT", "Min1", payload([600, 750]))
        quality = assess_candle_quality(rows, now_seconds=900, max_age_seconds=600)
        self.assertEqual(quality.gaps, 2)

    def test_incomplete_candle_is_not_accepted(self):
        rows = parse_mexc_klines("BTC_USDT", "Min1", payload([600]))
        quality = assess_candle_quality(rows, now_seconds=650)
        self.assertIn("INCOMPLETE_LAST_CANDLE", quality.issues)

    def test_future_candle_is_rejected(self):
        rows = parse_mexc_klines("BTC_USDT", "Min1", payload([720]))
        quality = assess_candle_quality(rows, now_seconds=650)
        self.assertIn("FUTURE_CANDLES", quality.issues)

    def test_resamples_only_complete_groups(self):
        times = list(range(600, 900, 60))
        rows = parse_mexc_klines("BTC_USDT", "Min1", payload(times))
        bars = resample_candles(rows, "Min5")
        self.assertEqual(len(bars), 1)
        self.assertEqual(bars[0].open, Decimal("100"))
        self.assertEqual(bars[0].close, Decimal("105"))
        self.assertEqual(bars[0].volume, Decimal("10"))

    def test_resampling_drops_incomplete_group(self):
        rows = parse_mexc_klines("BTC_USDT", "Min1", payload([600, 660, 720]))
        self.assertEqual(resample_candles(rows, "Min5"), [])


if __name__ == "__main__":
    unittest.main()
