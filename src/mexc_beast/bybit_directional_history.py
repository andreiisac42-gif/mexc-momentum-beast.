"""Read-only audit of verified historical Bybit Demo outcomes by direction.

This report deliberately does not assign old trades to strategies or feed the
strategy learner: the historical journal does not contain strategy attribution
or the feature vector captured at entry.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import tempfile
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

DEFAULT_INPUT = Path("reports/bybit_demo_learning.json")
DEFAULT_OUTPUT = Path("reports/bybit_directional_history_audit.json")


def _summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    pnls = [row["closed_pnl"] for row in rows]
    wins = [value for value in pnls if value > 0]
    losses = [value for value in pnls if value < 0]
    gross_profit = sum(wins, Decimal("0"))
    gross_loss = abs(sum(losses, Decimal("0")))
    net = sum(pnls, Decimal("0"))
    count = len(pnls)
    factor = gross_profit / gross_loss if gross_loss else None
    return {
        "trades": count,
        "wins": len(wins),
        "losses": len(losses),
        "breakeven": count - len(wins) - len(losses),
        "win_rate_pct": str(
            (Decimal(len(wins)) / Decimal(count) * Decimal("100")).quantize(Decimal("0.01"))
        ) if count else "0.00",
        "net_closed_pnl_usdt": str(net),
        "average_pnl_usdt": str(net / count) if count else "0",
        "gross_profit_usdt": str(gross_profit),
        "gross_loss_usdt": str(gross_loss),
        "profit_factor": str(factor.quantize(Decimal("0.0001"))) if factor is not None else None,
        "average_win_usdt": str(gross_profit / len(wins)) if wins else "0",
        "average_loss_usdt": str(sum(losses, Decimal("0")) / len(losses)) if losses else "0",
    }


def build_directional_history_report(path: Path = DEFAULT_INPUT) -> dict[str, Any]:
    """Validate the historical journal and return LONG/SHORT aggregate metrics."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("schema_version") != 1:
            raise ValueError("Unsupported historical learning schema")
        trades = data.get("trades")
        if not isinstance(trades, list):
            raise ValueError("Malformed historical trade list")
        clean: list[dict[str, Any]] = []
        seen: set[str] = set()
        for row in trades:
            if not isinstance(row, dict):
                raise ValueError("Malformed historical trade row")
            trade_id = row.get("trade_id")
            direction = row.get("direction")
            pnl = Decimal(str(row.get("closed_pnl")))
            if (not isinstance(trade_id, str) or not trade_id or trade_id in seen
                    or direction not in {"LONG", "SHORT"} or not pnl.is_finite()):
                raise ValueError("Invalid historical trade identity or PnL")
            seen.add(trade_id)
            clean.append({"direction": direction, "closed_pnl": pnl})
    except (OSError, ValueError, TypeError, InvalidOperation) as exc:
        raise ValueError(
            "Historical learning journal is invalid; refusing a misleading audit"
        ) from exc

    return {
        "schema_version": 1,
        "source": str(path),
        "source_sample_size": len(clean),
        "strategy_attribution": "UNAVAILABLE_NOT_PRESENT_IN_HISTORICAL_ROWS",
        "model_training": False,
        "directions": {
            direction: _summarize([row for row in clean if row["direction"] == direction])
            for direction in ("LONG", "SHORT")
        },
        "warning": (
            "Aggregate direction history only. Do not treat these outcomes as "
            "strategy-specific training samples."
        ),
    }


def _atomic_write(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=path.name + ".", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, sort_keys=True, indent=2)
            stream.write("\\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, path)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Build a read-only LONG/SHORT audit from verified Bybit Demo closes."
    )
    parser.add_argument("--input", type=Path, default=DEFAULT_INPUT)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args()
    report = build_directional_history_report(args.input)
    _atomic_write(args.output, report)
    print(json.dumps(report, indent=2, sort_keys=True))
    print(f"\\nDIRECTIONAL HISTORY AUDIT SAVED: {args.output}")
    print("Strategy model was not modified; no historical trades were replayed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
