import threading
import time
import unittest
from decimal import Decimal
from unittest.mock import patch

from mexc_beast.exchange.mexc.public_client import MexcPublicAPIError
from mexc_beast.market.candles import INTERVAL_SECONDS
from mexc_beast.market.momentum_scanner import scan_momentum_candidates
from mexc_beast.market.scanner import ScanRow, build_scan_rows, rank_momentum_universe


NOW = 1_800_000_000
SYMBOL = "BTC_USDT"
INTERVALS = ("Min1", "Min5", "Min15", "Min60")


def payload(interval, direction="up", count=30, volume_spike=True):
    step = INTERVAL_SECONDS[interval]
    end = (NOW // step) * step - step
    rows = [
        end - (count - index - 1) * step
        for index in range(count)
    ]
    closes = [
        Decimal("100") + Decimal(index) * Decimal("0.5")
        if direction == "up"
        else Decimal("115") - Decimal(index) * Decimal("0.5")
        for index in range(count)
    ]
    volumes = [Decimal("100") for _ in range(count)]
    if volume_spike:
        volumes[-1] = Decimal("250")
    return {
        "time": rows,
        "open": [str(value - Decimal("0.1")) for value in closes],
        "high": [str(value + Decimal("0.2")) for value in closes],
        "low": [str(value - Decimal("0.2")) for value in closes],
        "close": [str(value) for value in closes],
        "vol": [str(value) for value in volumes],
    }


def scan_row(symbol=SYMBOL, turnover="2500000"):
    return ScanRow(
        symbol, Decimal("100"), Decimal("99.9"), Decimal("100.1"),
        Decimal(turnover), Decimal("20"), Decimal("0.0001"),
        Decimal("50000"), Decimal("0.025"), False, False,
    )


class MomentumScannerTests(unittest.TestCase):
    def test_fetches_all_four_intervals_and_emits_long(self):
        calls = []

        def fetch(symbol, interval):
            calls.append((symbol, interval))
            return payload(interval)

        result = scan_momentum_candidates(
            [scan_row()], fetch, now_seconds=NOW
        )
        self.assertEqual(set(calls), {(SYMBOL, item) for item in INTERVALS})
        self.assertEqual(len(calls), len(INTERVALS))
        self.assertEqual(len(result.signals), 1)
        self.assertEqual(result.signals[0].signal.direction, "LONG")

    def test_emits_short_when_all_timeframes_are_bearish(self):
        result = scan_momentum_candidates(
            [scan_row()], lambda symbol, interval: payload(interval, "down"),
            now_seconds=NOW,
        )
        self.assertEqual(result.signals[0].signal.direction, "SHORT")

    def test_rejects_timeframe_divergence(self):
        def fetch(symbol, interval):
            return payload(interval, "down" if interval == "Min60" else "up")

        result = scan_momentum_candidates([scan_row()], fetch, now_seconds=NOW)
        self.assertEqual(result.signals, ())
        self.assertIn("TIMEFRAME_DIVERGENCE", result.items[0].rejection_reasons)

    def test_aggressive_mode_accepts_three_of_four_when_short_term_agrees(self):
        def fetch(symbol, interval):
            row = payload(interval, "down" if interval == "Min60" else "up")
            if interval == "Min60":
                row["close"][-3:] = ["100.2", "100.1", "100.0"]
                row["open"][-3:] = ["100.3", "100.2", "100.1"]
                row["high"][-3:] = ["100.4", "100.3", "100.2"]
                row["low"][-3:] = ["100.0", "99.9", "99.8"]
            return row

        result = scan_momentum_candidates(
            [scan_row()], fetch, now_seconds=NOW,
            minimum_score=55, minimum_volume_ratio=Decimal("0.35"),
            allow_three_timeframe_alignment=True,
        )
        self.assertEqual(len(result.signals), 1)
        self.assertEqual(result.signals[0].signal.direction, "LONG")
        self.assertIn("THREE_OF_FOUR_TIMEFRAMES_ALIGNED",
                      result.signals[0].signal.reasons)

    def test_aggressive_mode_accepts_one_chart_vote_for_early_setup(self):
        with patch(
            "mexc_beast.strategies.multitimeframe._chart_context",
            return_value=(("CHART_ALIGNMENT_1_OF_3", "RSI14=55"), 1),
        ):
            result = scan_momentum_candidates(
                [scan_row()],
                lambda symbol, interval: payload(interval),
                now_seconds=NOW,
                minimum_score=70,
                minimum_volume_ratio=Decimal("1.2"),
                allow_three_timeframe_alignment=True,
            )
        self.assertEqual(len(result.signals), 1)
        self.assertIn(
            "CHART_ALIGNMENT_1_OF_3",
            result.signals[0].signal.chart_diagnostics,
        )

    def test_aggressive_mode_still_rejects_strong_opposing_timeframe(self):
        def fetch(symbol, interval):
            return payload(interval, "down" if interval == "Min15" else "up")

        result = scan_momentum_candidates(
            [scan_row()], fetch, now_seconds=NOW,
            minimum_score=55, minimum_volume_ratio=Decimal("0.35"),
            allow_three_timeframe_alignment=True,
        )
        self.assertEqual(result.signals, ())
        self.assertIn("TIMEFRAME_DIVERGENCE", result.items[0].rejection_reasons)

    def test_public_api_failure_rejects_symbol_without_partial_signal(self):
        def fetch(symbol, interval):
            if interval == "Min15":
                raise MexcPublicAPIError("network unavailable")
            return payload(interval)

        result = scan_momentum_candidates([scan_row()], fetch, now_seconds=NOW)
        self.assertEqual(result.signals, ())
        self.assertEqual(result.items[0].rejection_reasons, ("Min15_PUBLIC_API_ERROR",))

    def test_unexpected_programming_errors_are_not_silenced(self):
        def fetch(symbol, interval):
            raise RuntimeError("unexpected bug")

        with self.assertRaises(RuntimeError):
            scan_momentum_candidates([scan_row()], fetch, now_seconds=NOW)

    def test_symbol_count_is_bounded(self):
        rows = [scan_row(f"COIN{index}_USDT") for index in range(25)]
        calls = []
        result = scan_momentum_candidates(
            rows,
            lambda symbol, interval: (calls.append((symbol, interval)) or payload(interval)),
            now_seconds=NOW,
            max_symbols=3,
        )
        self.assertEqual(len(result.items), 3)
        self.assertEqual(len(calls), 12)

    def test_scan_uses_one_globally_bounded_worker_pool(self):
        lock = threading.Lock()
        active = 0
        peak_active = 0
        calls = []

        def fetch(symbol, interval):
            nonlocal active, peak_active
            with lock:
                active += 1
                peak_active = max(peak_active, active)
                calls.append((symbol, interval))
            time.sleep(0.01)
            with lock:
                active -= 1
            return payload(interval)

        rows = [scan_row(f"COIN{index}_USDT") for index in range(3)]
        result = scan_momentum_candidates(
            rows, fetch, now_seconds=NOW, max_symbols=3
        )

        self.assertEqual(len(result.items), 3)
        self.assertEqual(len(calls), 3 * len(INTERVALS))
        self.assertGreater(peak_active, 1)
        self.assertLessEqual(peak_active, len(INTERVALS))

    def test_universe_ranking_surfaces_hot_momentum_mover_not_only_top_turnover(self):
        quiet_major = scan_row("MAJOR_USDT", turnover="10000000")
        quiet_major = ScanRow(
            quiet_major.symbol, quiet_major.last_price, quiet_major.bid, quiet_major.ask,
            quiet_major.turnover_24h, quiet_major.spread_bps, quiet_major.funding_rate,
            quiet_major.open_interest, Decimal("0.001"), False, False,
        )
        active_mover = scan_row("MOVER_USDT", turnover="3000000")
        active_mover = ScanRow(
            active_mover.symbol, active_mover.last_price, active_mover.bid, active_mover.ask,
            active_mover.turnover_24h, active_mover.spread_bps, active_mover.funding_rate,
            active_mover.open_interest, Decimal("0.18"), True, False,
        )
        middle = scan_row("MID_USDT", turnover="5000000")
        selected = rank_momentum_universe([quiet_major, middle, active_mover], 1)
        self.assertEqual([row.symbol for row in selected], ["MOVER_USDT"])

    def test_market_universe_rejects_malformed_symbols_before_websocket_selection(self):
        contracts = [
            {"symbol": "BTC_USDT", "state": 0, "futureType": 1,
             "quoteCoin": "USDT", "settleCoin": "USDT"},
            {"symbol": "BAD-SYMBOL", "state": 0, "futureType": 1,
             "quoteCoin": "USDT", "settleCoin": "USDT"},
            {"symbol": " btc_usdt ", "state": 0, "futureType": 1,
             "quoteCoin": "USDT", "settleCoin": "USDT"},
        ]
        tickers = [
            {"symbol": "BTC_USDT", "lastPrice": "100", "bid1": "99.9",
             "ask1": "100.1", "amount24": "250000"},
            {"symbol": "BAD-SYMBOL", "lastPrice": "100", "bid1": "99.9",
             "ask1": "100.1", "amount24": "250000"},
            {"symbol": " btc_usdt ", "lastPrice": "100", "bid1": "99.9",
             "ask1": "100.1", "amount24": "250000"},
        ]
        rows = build_scan_rows(contracts, tickers)
        self.assertEqual([row.symbol for row in rows], ["BTC_USDT"])

    def test_universe_ranking_rejects_invalid_limit(self):
        with self.assertRaises(ValueError):
            rank_momentum_universe([scan_row()], 0)

    def test_max_symbols_above_safety_bound_is_rejected(self):
        with self.assertRaises(ValueError):
            scan_momentum_candidates(
                [], lambda symbol, interval: {}, now_seconds=NOW, max_symbols=21
            )


if __name__ == "__main__":
    unittest.main()
