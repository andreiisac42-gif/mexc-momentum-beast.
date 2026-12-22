"""Walk-forward autonomous strategy optimizer for Bybit Demo.

Only completed shadow candidates are eligible. The optimizer trains on the
older portion of each strategy's observations and evaluates on a later,
untouched holdout. It can only adjust strategy ranking by +/-3 points; it
cannot change risk, leverage, SL/TP, order permissions, or source code.
"""
from __future__ import annotations

import json
import math
import os
import tempfile
from pathlib import Path
from typing import Any

from mexc_beast.bybit_strategy_learning import (
    STRATEGIES,
    predict_strategy_probability,
    record_shadow_strategy_outcome,
)

DEFAULT_PROFILE = Path("reports/bybit_autonomous_strategy_profile.json")
DEFAULT_SHADOW_JOURNAL = Path("reports/bybit_demo_shadow_learning.json")
MIN_TRAIN_SAMPLES = 20
MIN_HOLDOUT_SAMPLES = 10
MIN_TOTAL_SAMPLES = MIN_TRAIN_SAMPLES + MIN_HOLDOUT_SAMPLES
MAX_PROFILE_AGE_MS = 7 * 24 * 60 * 60 * 1000
MIN_REFRESH_INTERVAL_MS = 5 * 60 * 1000
MAX_ADJUSTMENT = 3


def _atomic_write(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=path.name + ".", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, sort_keys=True, separators=(",", ":"), allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _closed_shadow_rows(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict) or payload.get("schema_version") != 1:
            raise ValueError("Unsupported shadow journal schema")
        rows = payload.get("candidates")
        if not isinstance(rows, list) or len(rows) > 2000:
            raise ValueError("Malformed shadow candidate list")
        clean: list[dict[str, Any]] = []
        seen: set[str] = set()
        for row in rows:
            if not isinstance(row, dict) or row.get("status") != "CLOSED":
                continue
            candidate_id = row.get("candidate_id")
            strategy = row.get("strategy_name")
            features = row.get("features", {})
            stamp = int(row.get("closed_at_ms", 0))
            net_return = float(row.get("net_return_pct"))
            if (not isinstance(candidate_id, str) or len(candidate_id) != 64
                    or candidate_id in seen or strategy not in STRATEGIES
                    or not isinstance(features, dict) or stamp <= 0
                    or not math.isfinite(net_return)):
                raise ValueError("Invalid closed shadow candidate")
            seen.add(candidate_id)
            clean.append({
                "candidate_id": candidate_id,
                "strategy_name": strategy,
                "features": features,
                "closed_at_ms": stamp,
                "net_return_pct": net_return,
            })
        return sorted(clean, key=lambda item: (item["closed_at_ms"], item["candidate_id"]))
    except (OSError, ValueError, TypeError, KeyError, OverflowError) as exc:
        raise ValueError("Autonomous optimizer refused a corrupt shadow journal") from exc


def strategy_profile_adjustment(
    strategy_name: str,
    *,
    path: Path = DEFAULT_PROFILE,
    now_ms: int | None = None,
) -> int:
    """Read a fresh, validated out-of-sample ranking adjustment; otherwise neutral."""
    if strategy_name not in STRATEGIES or not path.exists():
        return 0
    current = int(now_ms) if now_ms is not None else __import__("time").time_ns() // 1_000_000
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        adjustments = data.get("adjustments")
        generated = int(data.get("generated_at_ms", 0))
        expires = int(data.get("expires_at_ms", 0))
        if (not isinstance(data, dict) or data.get("schema_version") != 1
                or not isinstance(adjustments, dict) or generated <= 0
                or expires <= current or expires - generated > MAX_PROFILE_AGE_MS):
            return 0
        value = adjustments.get(strategy_name, 0)
        if isinstance(value, bool) or not isinstance(value, int) or not -MAX_ADJUSTMENT <= value <= MAX_ADJUSTMENT:
            return 0
        return value
    except (OSError, ValueError, TypeError, AttributeError):
        return 0


def optimize_shadow_strategies(
    shadow_path: Path = DEFAULT_SHADOW_JOURNAL,
    profile_path: Path = DEFAULT_PROFILE,
    *,
    now_ms: int | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Train on older observations and promote only walk-forward-validated edges.

    Each strategy needs >=20 training samples and >=10 later holdout samples.
    Positive promotion requires positive net holdout expectancy, PF >=1.10,
    win rate >=52%, and Brier score better than the neutral 0.25 baseline.
    Negative evidence can reduce ranking by at most three points. No result
    changes execution permissions or risk controls.
    """
    current = int(now_ms) if now_ms is not None else __import__("time").time_ns() // 1_000_000
    if not force and profile_path.exists():
        try:
            previous = json.loads(profile_path.read_text(encoding="utf-8"))
            if current - int(previous.get("generated_at_ms", 0)) < MIN_REFRESH_INTERVAL_MS:
                return {"updated": False, "reason": "REFRESH_INTERVAL", "strategies": []}
        except (OSError, ValueError, TypeError, AttributeError):
            pass

    rows = _closed_shadow_rows(shadow_path)
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        grouped.setdefault(row["strategy_name"], []).append(row)

    results: list[dict[str, Any]] = []
    adjustments: dict[str, int] = {}
    with tempfile.TemporaryDirectory(prefix="bybit-demo-optimizer-") as directory:
        model_path = Path(directory) / "walk_forward_model.json"
        for strategy, samples in sorted(grouped.items()):
            if len(samples) < MIN_TOTAL_SAMPLES:
                continue
            split = max(MIN_TRAIN_SAMPLES, int(len(samples) * 0.67))
            training, holdout = samples[:split], samples[split:]
            if len(training) < MIN_TRAIN_SAMPLES or len(holdout) < MIN_HOLDOUT_SAMPLES:
                continue
            for sample in training:
                record_shadow_strategy_outcome(
                    model_path,
                    candidate_id=sample["candidate_id"],
                    strategy_name=strategy,
                    features=sample["features"],
                    net_return_pct=sample["net_return_pct"],
                )

            brier_total = 0.0
            wins = 0
            gross_profit = 0.0
            gross_loss = 0.0
            net_total = 0.0
            for sample in holdout:
                prediction = predict_strategy_probability(
                    model_path, strategy_name=strategy, features=sample["features"],
                )
                outcome = sample["net_return_pct"]
                label = 1.0 if outcome > 0 else 0.0
                brier_total += (float(prediction["probability"]) - label) ** 2
                wins += int(outcome > 0)
                net_total += outcome
                if outcome > 0:
                    gross_profit += outcome
                elif outcome < 0:
                    gross_loss += abs(outcome)
            count = len(holdout)
            win_rate = wins / count
            average_net = net_total / count
            profit_factor = gross_profit / gross_loss if gross_loss > 0 else (
                math.inf if gross_profit > 0 else 0.0
            )
            brier = brier_total / count
            adjustment = 0
            if (average_net > 0.02 and profit_factor >= 1.10
                    and win_rate >= 0.52 and brier < 0.25):
                adjustment = MAX_ADJUSTMENT
            elif average_net < -0.02 and profit_factor < 0.80:
                adjustment = -MAX_ADJUSTMENT
            adjustments[strategy] = adjustment
            results.append({
                "strategy": strategy,
                "training_samples": len(training),
                "holdout_samples": count,
                "holdout_win_rate_pct": round(win_rate * 100.0, 2),
                "holdout_average_net_return_pct": round(average_net, 6),
                "holdout_profit_factor": (
                    round(profit_factor, 4) if math.isfinite(profit_factor) else None
                ),
                "holdout_brier_score": round(brier, 6),
                "ranking_adjustment": adjustment,
            })

    if not adjustments:
        return {"updated": False, "reason": "INSUFFICIENT_WALK_FORWARD_HISTORY", "strategies": []}

    profile = {
        "schema_version": 1,
        "generated_at_ms": current,
        "expires_at_ms": current + MAX_PROFILE_AGE_MS,
        "method": "chronological_67_33_walk_forward_shadow_only",
        "max_ranking_adjustment": MAX_ADJUSTMENT,
        "adjustments": adjustments,
        "validation": results,
    }
    _atomic_write(profile_path, profile)
    return {"updated": True, "reason": "WALK_FORWARD_VALIDATED", "strategies": results}
