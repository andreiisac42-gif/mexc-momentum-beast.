import unittest
from types import SimpleNamespace

from mexc_beast.bybit_demo_runner import _candidate_priority_key, _regime_leverage_cap


def row(direction="LONG", regime="TREND_UP", bias="LONG", confidence="0.80"):
    diagnostics = (
        f"REGIME_NAME={regime}",
        f"REGIME_BIAS={bias}",
        f"REGIME_CONFIDENCE={confidence}",
    )
    return SimpleNamespace(signal=SimpleNamespace(
        direction=direction, chart_diagnostics=diagnostics,
    ))


class RegimeLeverageIntegrationTests(unittest.TestCase):
    def test_high_volatility_is_capped_at_five(self):
        self.assertEqual(_regime_leverage_cap(row(regime="HIGH_VOLATILITY")), 5)

    def test_range_is_capped_at_three(self):
        self.assertEqual(_regime_leverage_cap(row(regime="RANGE")), 3)

    def test_transition_is_capped_at_ten(self):
        self.assertEqual(_regime_leverage_cap(row(regime="TRANSITION")), 10)

    def test_countertrend_signal_is_capped_at_five(self):
        self.assertEqual(_regime_leverage_cap(row(direction="SHORT", bias="LONG")), 5)

    def test_low_confidence_caps_leverage(self):
        self.assertEqual(_regime_leverage_cap(row(confidence="0.30")), 3)
        self.assertEqual(_regime_leverage_cap(row(confidence="0.50")), 5)
        self.assertEqual(_regime_leverage_cap(row(confidence="0.65")), 10)

    def test_unknown_regime_does_not_invent_a_regime_cap(self):
        self.assertIsNone(_regime_leverage_cap(row(regime="UNKNOWN")))

    def test_missing_or_malformed_confidence_fails_conservatively(self):
        self.assertEqual(_regime_leverage_cap(row(confidence="NaN")), 3)
        missing = SimpleNamespace(signal=SimpleNamespace(
            direction="LONG",
            chart_diagnostics=("REGIME_NAME=TREND_UP", "REGIME_BIAS=LONG"),
        ))
        self.assertEqual(_regime_leverage_cap(missing), 3)


    def test_candidate_priority_prefers_quality_then_confidence_alignment_and_spread(self):
        def candidate(symbol, score, confidence, alignment, spread):
            return SimpleNamespace(
                symbol=symbol,
                signal=SimpleNamespace(score=score),
                regime_confidence=confidence,
                chart_alignment=alignment,
                spread_bps=spread,
            )
        best = candidate("AAAUSDT", 90, 0.9, 3, 2)
        lower_confidence = candidate("BBBUSDT", 90, 0.6, 3, 1)
        lower_score = candidate("CCCUSDT", 85, 1.0, 3, 1)
        ranked = sorted([lower_score, lower_confidence, best], key=_candidate_priority_key)
        self.assertEqual([item.symbol for item in ranked], ["AAAUSDT", "BBBUSDT", "CCCUSDT"])

    def test_candidate_priority_is_deterministic_and_handles_invalid_metadata(self):
        weak = SimpleNamespace(
            symbol="ZZZUSDT", signal=SimpleNamespace(score=float("nan")),
            regime_confidence=float("nan"), chart_alignment=None, spread_bps=float("nan"),
        )
        strong = SimpleNamespace(
            symbol="AAAUSDT", signal=SimpleNamespace(score=80),
            regime_confidence=0.8, chart_alignment=2, spread_bps=4,
        )
        self.assertEqual(sorted([weak, strong], key=_candidate_priority_key), [strong, weak])


if __name__ == "__main__":
    unittest.main()
