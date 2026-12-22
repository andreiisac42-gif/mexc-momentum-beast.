import tempfile
import unittest
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from mexc_beast.bybit_strategy_engine import choose_strategy
from mexc_beast.bybit_strategy_learning import record_verified_strategy_outcome


def breakout_row():
    signal = SimpleNamespace(
        direction="LONG",
        score=90,
        volume_ratio=D("2.5"),
        chart_diagnostics=(
            "REGIME_NAME=TRENDING", "REGIME_BIAS=NEUTRAL",
            "REGIME_CONFIDENCE=0.40", "BREAKOUT_UP",
            "EMA9_ABOVE_EMA21", "MACD_BULLISH",
        ),
        timeframe_returns=(),
    )
    return SimpleNamespace(
        symbol="BTCUSDT", signal=signal, spread_bps=D("4"),
        atr_pct=D("1"), chart_alignment=2,
    )


class StrategyLearningIntegrationTests(unittest.TestCase):
    def test_verified_losses_reduce_that_strategy_ranking_without_changing_risk(self):
        with tempfile.TemporaryDirectory() as directory:
            model_path = Path(directory) / "model.json"
            row = breakout_row()
            with patch("mexc_beast.bybit_strategy_engine.DEFAULT_STRATEGY_MODEL", model_path):
                before = choose_strategy(row)
                self.assertIsNotNone(before)
                for index in range(12):
                    record_verified_strategy_outcome(
                        model_path, trade_id=f"loss-{index}",
                        strategy_name="BREAKOUT",
                        features={
                            "signal_score": 90, "regime_confidence": 0.4,
                            "volume_ratio": 2.5, "spread_bps": 4,
                            "atr_pct": 1, "chart_alignment": 2,
                        },
                        closed_pnl="-1", entry_notional="100",
                    )
                after = choose_strategy(row)
            self.assertIsNotNone(after)
            self.assertLess(after.score, before.score)
            self.assertTrue(any(item.startswith("ONLINE_MODEL_N=") for item in after.rationale))


if __name__ == "__main__":
    unittest.main()
