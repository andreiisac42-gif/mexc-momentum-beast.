"""Autonomous strategy discovery from completed shadow outcomes.

Discovers parameterized variants of existing playbooks by evolving entry
filters over market features. Candidates are ranked chronologically using a
training segment and an untouched holdout. This is research-only: it cannot
change execution, leverage, position sizing, exits, or source code.
"""
from __future__ import annotations

import itertools
import json
import math
import os
import tempfile
import time
from pathlib import Path
from typing import Any

from mexc_beast.bybit_strategy_learning import STRATEGIES

DEFAULT_SHADOW_JOURNAL = Path("reports/bybit_demo_shadow_learning.json")
DEFAULT_PROFILE = Path("reports/bybit_evolved_strategy_profile.json")
MIN_TRAIN = 20
MIN_VALIDATION = 10
MIN_HOLDOUT = 10
MAX_PROFILE_AGE_MS = 7 * 24 * 60 * 60 * 1000
REFRESH_MS = 5 * 60 * 1000
MAX_CANDIDATES_PER_FAMILY = 200


def _atomic_write(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix=path.name + ".", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, sort_keys=True, separators=(",", ":"), allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def _load_rows(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("schema_version") != 1:
            raise ValueError("unsupported shadow journal")
        rows = data.get("candidates")
        if not isinstance(rows, list) or len(rows) > 2000:
            raise ValueError("invalid shadow rows")
        clean, seen = [], set()
        required = {"signal_score", "regime_confidence", "volume_ratio",
                    "spread_bps", "atr_pct", "chart_alignment"}
        for row in rows:
            if not isinstance(row, dict) or row.get("status") != "CLOSED":
                continue
            strategy = row.get("strategy_name")
            cid = row.get("candidate_id")
            features = row.get("features")
            stamp = int(row.get("closed_at_ms", 0))
            outcome = float(row.get("net_return_pct"))
            if (strategy not in STRATEGIES or not isinstance(cid, str) or len(cid) != 64
                    or cid in seen or not isinstance(features, dict)
                    or not required.issubset(features) or stamp <= 0
                    or not math.isfinite(outcome)):
                raise ValueError("invalid closed shadow sample")
            parsed = {}
            optional = {
                "rsi_directional", "stoch_directional", "indicator_alignment",
                "breakout_in_direction", "regime_aligned", "ema_aligned",
                "macd_aligned", "vwap_aligned", "dmi_aligned", "obv_aligned",
            }
            if set(features) - required - optional - {"regime_name"}:
                raise ValueError("unknown strategy discovery feature")
            for key in required | (set(features) & optional):
                value = float(features[key])
                if not math.isfinite(value):
                    raise ValueError("non-finite feature")
                parsed[key] = value
            if not (0 <= parsed["signal_score"] <= 100
                    and 0 <= parsed["regime_confidence"] <= 1
                    and 0 <= parsed["volume_ratio"] <= 5
                    and 0 <= parsed["spread_bps"] <= 50
                    and 0 <= parsed["atr_pct"] <= 5
                    and 0 <= parsed["chart_alignment"] <= 3
                    and ("rsi_directional" not in parsed or 0 <= parsed["rsi_directional"] <= 100)
                    and ("stoch_directional" not in parsed or 0 <= parsed["stoch_directional"] <= 100)
                    and ("indicator_alignment" not in parsed or 0 <= parsed["indicator_alignment"] <= 1)
                    and all(0 <= parsed[key] <= 1 for key in optional - {"rsi_directional", "stoch_directional", "indicator_alignment"} if key in parsed)):
                raise ValueError("feature outside schema")
            seen.add(cid)
            clean.append({"id": cid, "strategy": strategy, "features": parsed,
                          "closed_at_ms": stamp, "net": outcome})
        return sorted(clean, key=lambda x: (x["closed_at_ms"], x["id"]))
    except (OSError, ValueError, TypeError, KeyError, OverflowError) as exc:
        raise ValueError("Strategy discovery refused a corrupt shadow journal") from exc


def _genomes():
    # Evolve both simple thresholds and distinct indicator-combination recipes.
    # The grammar is intentionally interpretable and bounded.
    base = itertools.product(
        (65.0, 70.0, 75.0, 80.0),
        (0.8, 1.0, 1.2, 1.5),
        (6.0, 8.0, 10.0, 12.0),
        (1.0, 2.0, 3.0),
    )
    recipes = (
        ("BASE", {}),
        ("RSI_MOMENTUM_55", {"min_rsi_directional": 55.0}),
        ("RSI_MOMENTUM_60", {"min_rsi_directional": 60.0}),
        ("STOCH_MOMENTUM_60", {"min_stoch_directional": 60.0}),
        ("INDICATOR_CONFLUENCE_60", {"min_indicator_alignment": 0.60}),
        ("INDICATOR_CONFLUENCE_80", {"min_indicator_alignment": 0.80}),
        ("BREAKOUT_CONFIRMATION", {"require_breakout": True}),
        ("REGIME_ALIGNMENT", {"require_regime_alignment": True}),
        ("RSI_AND_CONFLUENCE", {"min_rsi_directional": 55.0, "min_indicator_alignment": 0.60}),
        ("STOCH_AND_CONFLUENCE", {"min_stoch_directional": 60.0, "min_indicator_alignment": 0.60}),
        ("BREAKOUT_AND_CONFLUENCE", {"require_breakout": True, "min_indicator_alignment": 0.60}),
        ("REGIME_AND_CONFLUENCE", {"require_regime_alignment": True, "min_indicator_alignment": 0.60}),
    )
    for min_score, min_volume, max_spread, min_alignment in base:
        for recipe_name, extra in recipes:
            yield {
                "rule_family": recipe_name,
                "min_signal_score": min_score,
                "min_volume_ratio": min_volume,
                "max_spread_bps": max_spread,
                "min_chart_alignment": min_alignment,
                **extra,
            }


def _matches(features: dict[str, float], genome: dict[str, Any]) -> bool:
    if not (
        features["signal_score"] >= genome["min_signal_score"]
        and features["volume_ratio"] >= genome["min_volume_ratio"]
        and features["spread_bps"] <= genome["max_spread_bps"]
        and features["chart_alignment"] >= genome["min_chart_alignment"]
    ):
        return False
    if "min_rsi_directional" in genome and features.get("rsi_directional", -1) < genome["min_rsi_directional"]:
        return False
    if "min_stoch_directional" in genome and features.get("stoch_directional", -1) < genome["min_stoch_directional"]:
        return False
    if "min_indicator_alignment" in genome and features.get("indicator_alignment", -1) < genome["min_indicator_alignment"]:
        return False
    if genome.get("require_breakout") and features.get("breakout_in_direction", 0) < 0.5:
        return False
    if genome.get("require_regime_alignment") and features.get("regime_aligned", 0) < 0.5:
        return False
    return True


def _metrics(rows: list[dict[str, Any]]) -> dict[str, float]:
    values = [row["net"] for row in rows]
    wins = [value for value in values if value > 0]
    losses = [-value for value in values if value < 0]
    gross_profit, gross_loss = sum(wins), sum(losses)
    pf = gross_profit / gross_loss if gross_loss else (99.0 if gross_profit else 0.0)
    return {
        "samples": len(values),
        "win_rate_pct": 100.0 * len(wins) / len(values),
        "average_net_return_pct": sum(values) / len(values),
        "profit_factor": pf,
    }


def discover_strategies(
    shadow_path: Path = DEFAULT_SHADOW_JOURNAL,
    profile_path: Path = DEFAULT_PROFILE,
    *,
    now_ms: int | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Evolve and validate entry-filter variants independently for each playbook."""
    now = int(now_ms) if now_ms is not None else time.time_ns() // 1_000_000
    if not force and profile_path.exists():
        try:
            previous = json.loads(profile_path.read_text(encoding="utf-8"))
            if now - int(previous.get("generated_at_ms", 0)) < REFRESH_MS:
                return {"updated": False, "reason": "REFRESH_INTERVAL", "families": []}
        except (OSError, ValueError, TypeError, AttributeError):
            pass
    rows = _load_rows(shadow_path)
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        grouped.setdefault(row["strategy"], []).append(row)

    families = {}
    for strategy, samples in sorted(grouped.items()):
        if len(samples) < MIN_TRAIN + MIN_VALIDATION + MIN_HOLDOUT:
            continue
        train_end = int(len(samples) * 0.50)
        validation_end = int(len(samples) * 0.75)
        train = samples[:train_end]
        validation = samples[train_end:validation_end]
        holdout = samples[validation_end:]
        if (len(train) < MIN_TRAIN or len(validation) < MIN_VALIDATION
                or len(holdout) < MIN_HOLDOUT):
            continue
        best = None
        tested = 0
        for genome in _genomes():
            train_rows = [row for row in train if _matches(row["features"], genome)]
            validation_rows = [row for row in validation if _matches(row["features"], genome)]
            if len(train_rows) < 10 or len(validation_rows) < 5:
                continue
            tested += 1
            train_metrics = _metrics(train_rows)
            validation_metrics = _metrics(validation_rows)
            # Select variants on validation only; final holdout remains untouched.
            score = (
                validation_metrics["average_net_return_pct"]
                * min(validation_metrics["profit_factor"], 5.0)
                * math.sqrt(len(validation_rows) / len(validation))
            )
            candidate = {
                "genome": genome,
                "training": train_metrics,
                "validation": validation_metrics,
                "selection_score": score,
            }
            if best is None or score > best["selection_score"]:
                best = candidate
        if best is not None:
            final_rows = [row for row in holdout if _matches(row["features"], best["genome"])]
            if len(final_rows) < 5:
                continue
            final_metrics = _metrics(final_rows)
            if (final_metrics["average_net_return_pct"] <= 0
                    or final_metrics["profit_factor"] < 1.05):
                continue
            families[strategy] = {
                "variant_id": strategy + "_" + str(best["genome"].get("rule_family", "EVOLVED")),
                **best,
                "holdout": final_metrics,
                "candidates_tested": tested,
            }
    if not families:
        return {"updated": False, "reason": "INSUFFICIENT_OR_UNPROVEN_VARIANTS",
                "families": []}
    profile = {
        "schema_version": 1,
        "generated_at_ms": now,
        "expires_at_ms": now + MAX_PROFILE_AGE_MS,
        "method": "indicator_rule_grammar_search_chronological_50_25_25_nested_validation_holdout",
        "families": families,
    }
    _atomic_write(profile_path, profile)
    return {"updated": True, "reason": "HOLDOUT_VALIDATED_VARIANTS",
            "families": [
                {"strategy": key, "variant_id": value["variant_id"],
                 "training_samples": value["training"]["samples"],
                 "holdout_samples": value["holdout"]["samples"],
                 "holdout_average_net_return_pct": round(value["holdout"]["average_net_return_pct"], 6),
                 "holdout_profit_factor": round(value["holdout"]["profit_factor"], 4),
                 "genome": value["genome"]}
                for key, value in sorted(families.items())
            ]}


def evolved_strategy_adjustment(
    strategy_name: str,
    features: dict[str, float],
    *,
    path: Path = DEFAULT_PROFILE,
    now_ms: int | None = None,
) -> tuple[int, str | None]:
    """Return a small ranking bonus when the evolved entry recipe matches."""
    if strategy_name not in STRATEGIES or not path.exists():
        return 0, None
    now = int(now_ms) if now_ms is not None else time.time_ns() // 1_000_000
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if (not isinstance(data, dict) or data.get("schema_version") != 1
                or int(data.get("expires_at_ms", 0)) <= now
                or int(data.get("expires_at_ms", 0)) - int(data.get("generated_at_ms", 0)) > MAX_PROFILE_AGE_MS):
            return 0, None
        family = data.get("families", {}).get(strategy_name)
        if not isinstance(family, dict) or not isinstance(family.get("genome"), dict):
            return 0, None
        if _matches(features, family["genome"]):
            return 5, str(family.get("variant_id", strategy_name + "_EVOLVED"))
        return 0, None
    except (OSError, ValueError, TypeError, AttributeError, KeyError):
        return 0, None
