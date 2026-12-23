"""Small, dependency-free online learner for verified Bybit Demo strategy outcomes.

The model is deliberately conservative: it learns only from exchange-verified
closed trades, uses a fixed feature schema, persists atomically, and can only
adjust strategy ranking by a bounded number of points. It never changes risk,
leverage, position size, or execution permissions.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import tempfile
from pathlib import Path
from typing import Any, Mapping

DEFAULT_STRATEGY_MODEL = Path("reports/bybit_strategy_model.json")
DEFAULT_SHADOW_STRATEGY_MODEL = Path("reports/bybit_shadow_strategy_model.json")
STRATEGIES = {
    "TREND_FOLLOWING",
    "BREAKOUT",
    "PULLBACK_CONTINUATION",
    "MEAN_REVERSION",
    "MULTITIMEFRAME_MOMENTUM",
}
FEATURE_KEYS = (
    "signal_score",
    "regime_confidence",
    "volume_ratio",
    "spread_bps",
    "atr_pct",
    "chart_alignment",
)
MAX_ROWS = 1000
LEARNING_RATE = 0.12
L2 = 0.002


def _features(values: Mapping[str, Any]) -> list[float]:
    if not isinstance(values, Mapping):
        raise ValueError("Strategy learning features must be a mapping")
    limits = {
        "signal_score": (0.0, 100.0),
        "regime_confidence": (0.0, 1.0),
        "volume_ratio": (0.0, 5.0),
        "spread_bps": (0.0, 50.0),
        "atr_pct": (0.0, 5.0),
        "chart_alignment": (0.0, 3.0),
    }
    result = []
    for key in FEATURE_KEYS:
        try:
            value = float(values.get(key, 0.0))
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(f"Invalid strategy learning feature: {key}") from exc
        low, high = limits[key]
        if not math.isfinite(value) or value < low or value > high:
            raise ValueError(f"Out-of-range strategy learning feature: {key}")
        result.append(value / high if high else 0.0)
    return result


def _sigmoid(value: float) -> float:
    value = max(-30.0, min(30.0, value))
    return 1.0 / (1.0 + math.exp(-value))


def _empty() -> dict[str, Any]:
    return {"schema_version": 1, "models": {}, "seen_trade_ids": []}


def _load(path: Path) -> dict[str, Any]:
    if not path.exists():
        return _empty()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("schema_version") != 1:
            raise ValueError("Unsupported strategy-model schema")
        models = data.get("models")
        seen = data.get("seen_trade_ids")
        if not isinstance(models, dict) or not isinstance(seen, list):
            raise ValueError("Malformed strategy-model state")
        if (len(seen) > MAX_ROWS
                or any(not isinstance(x, str) or not x or len(x) > 200 for x in seen)
                or len(set(seen)) != len(seen)):
            raise ValueError("Invalid strategy-model idempotency journal")
        for name, model in models.items():
            base, separator, suffix = name.partition("#")
            direction = ""
            if separator:
                base, direction_suffix = base, suffix
                if "@" in direction_suffix:
                    direction, regime_suffix = direction_suffix.split("@", 1)
                else:
                    direction, regime_suffix = direction_suffix, ""
                if direction not in {"LONG", "SHORT"}:
                    raise ValueError("Invalid strategy-model direction")
            else:
                regime_suffix = name.split("@", 1)[1] if "@" in name else ""
                base = name.split("@", 1)[0]
            if (base not in STRATEGIES or not isinstance(model, dict)
                    or (regime_suffix and regime_suffix not in {
                        "TREND_UP", "TREND_DOWN", "HIGH_VOLATILITY",
                        "RANGE", "TRANSITION", "UNKNOWN",
                    })):
                raise ValueError("Invalid strategy-model key")
            weights = model.get("weights")
            if (not isinstance(weights, list) or len(weights) != len(FEATURE_KEYS) + 1
                    or any(isinstance(x, bool) or not isinstance(x, (int, float))
                           or not math.isfinite(x) or abs(x) > 8.0 for x in weights)):
                raise ValueError("Invalid strategy-model weights")
            samples = model.get("samples")
            wins = model.get("wins")
            breakeven = model.get("breakeven", 0)
            reward = model.get("net_reward")
            if (not isinstance(samples, int) or isinstance(samples, bool) or samples < 0
                    or not isinstance(wins, int) or isinstance(wins, bool)
                    or wins < 0 or wins > samples
                    or not isinstance(breakeven, int) or isinstance(breakeven, bool)
                    or breakeven < 0 or wins + breakeven > samples
                    or not isinstance(reward, (int, float)) or isinstance(reward, bool)
                    or not math.isfinite(reward)):
                raise ValueError("Invalid strategy-model performance counters")
        return data
    except (OSError, ValueError, TypeError) as exc:
        raise ValueError("Strategy model is corrupt; refusing to learn or rank strategies") from exc


def _save(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=path.name + ".", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, sort_keys=True, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, path)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def record_verified_strategy_outcome(
    path: Path,
    *,
    trade_id: str,
    strategy_name: str,
    features: Mapping[str, Any],
    closed_pnl: str | float,
    entry_notional: str | float,
) -> dict[str, Any]:
    """Train once from an exchange-verified close; reward is normalized net PnL."""
    if not isinstance(trade_id, str) or not trade_id.strip() or len(trade_id) > 200:
        raise ValueError("Invalid verified trade identity")
    if strategy_name not in STRATEGIES:
        raise ValueError("Unknown strategy name")
    vector = _features(features)
    regime_name = str(features.get("regime_name", "UNKNOWN")).upper()
    if regime_name not in {"TREND_UP", "TREND_DOWN", "HIGH_VOLATILITY", "RANGE", "TRANSITION", "UNKNOWN"}:
        regime_name = "UNKNOWN"
    try:
        pnl = float(closed_pnl)
        notional = float(entry_notional)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("Invalid verified strategy outcome") from exc
    if not math.isfinite(pnl) or not math.isfinite(notional) or notional <= 0:
        raise ValueError("Invalid verified strategy outcome")

    data = _load(path)
    if trade_id in data["seen_trade_ids"]:
        model = data["models"].get(strategy_name, {})
        return {"recorded": False, "duplicate": True,
                "samples": int(model.get("samples", 0)), "strategy": strategy_name}

    models = data["models"]
    x = [1.0] + vector
    reward = pnl / notional
    direction = str(features.get("direction", "")).upper()
    if direction not in {"LONG", "SHORT"}:
        direction = ""
    # Preserve legacy aggregate models while also learning independent
    # direction and direction+regime histories when direction is known.
    model_keys = [strategy_name, f"{strategy_name}@{regime_name}"]
    if direction:
        directional = f"{strategy_name}#{direction}"
        model_keys.extend((directional, f"{directional}@{regime_name}"))
    for model_key in model_keys:
        model = models.setdefault(model_key, {
            "weights": [0.0] * (len(FEATURE_KEYS) + 1),
            "samples": 0, "wins": 0, "breakeven": 0, "net_reward": 0.0,
        })
        weights = [float(x) for x in model["weights"]]
        probability = _sigmoid(sum(w * v for w, v in zip(weights, x)))
        # A verified breakeven is neutral, not a negative training label.
        if pnl != 0:
            label = 1.0 if pnl > 0 else 0.0
            for index, value in enumerate(x):
                weights[index] = weights[index] * (1.0 - L2) + LEARNING_RATE * (label - probability) * value
                weights[index] = max(-8.0, min(8.0, weights[index]))
        model["weights"] = weights
        model["samples"] += 1
        model["wins"] += int(pnl > 0)
        model["breakeven"] = int(model.get("breakeven", 0)) + int(pnl == 0)
        model["net_reward"] = float(model.get("net_reward", 0.0)) + reward
    data["seen_trade_ids"] = (data["seen_trade_ids"] + [trade_id])[-MAX_ROWS:]
    _save(path, data)
    return {"recorded": True, "duplicate": False,
            "samples": model["samples"], "strategy": strategy_name,
            "normalized_reward": reward}


def record_shadow_strategy_outcome(
    path: Path = DEFAULT_SHADOW_STRATEGY_MODEL, *,
    candidate_id: str, strategy_name: str,
    features: Mapping[str, Any], net_return_pct: str | float,
) -> dict[str, Any]:
    """Train a separate shadow-only model from hypothetical, cost-adjusted outcomes."""
    if not isinstance(candidate_id, str) or len(candidate_id) != 64:
        raise ValueError("Invalid shadow candidate identity")
    if strategy_name not in STRATEGIES:
        raise ValueError("Unknown shadow strategy name")
    try:
        net_pct = float(net_return_pct)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("Invalid shadow net return") from exc
    if not math.isfinite(net_pct):
        raise ValueError("Invalid shadow net return")
    # A notional of 100 makes the normalized reward equal to net percent / 100.
    return record_verified_strategy_outcome(
        path, trade_id="shadow:" + candidate_id,
        strategy_name=strategy_name, features=features,
        closed_pnl=net_pct, entry_notional=100.0,
    )


def build_shadow_strategy_learning_report(
    path: Path = DEFAULT_SHADOW_STRATEGY_MODEL,
) -> dict[str, Any]:
    """Report shadow-only model metrics without mixing them with exchange fills."""
    return build_strategy_learning_report(path)


def predict_strategy_probability(
    path: Path, *, strategy_name: str, features: Mapping[str, Any],
) -> dict[str, Any]:
    """Return a calibrated-to-this-model score; low sample counts remain neutral."""
    if strategy_name not in STRATEGIES:
        raise ValueError("Unknown strategy name")
    vector = _features(features)
    data = _load(path)
    regime_name = str(features.get("regime_name", "UNKNOWN")).upper()
    if regime_name not in {"TREND_UP", "TREND_DOWN", "HIGH_VOLATILITY", "RANGE", "TRANSITION", "UNKNOWN"}:
        regime_name = "UNKNOWN"
    global_model = data["models"].get(strategy_name)
    regime_model = data["models"].get(f"{strategy_name}@{regime_name}")
    direction = str(features.get("direction", "")).upper()
    if direction not in {"LONG", "SHORT"}:
        direction = ""
    directional_global = data["models"].get(f"{strategy_name}#{direction}") if direction else None
    directional_regime = data["models"].get(f"{strategy_name}#{direction}@{regime_name}") if direction else None
    model = (
        directional_regime if directional_regime is not None and int(directional_regime["samples"]) >= 3
        else directional_global if directional_global is not None and int(directional_global["samples"]) >= 3
        else regime_model if regime_model is not None and int(regime_model["samples"]) >= 3
        else global_model
    )
    if model is None:
        return {
            "probability": 0.5, "samples": 0, "adjustment": 0,
            "average_normalized_reward": 0.0, "reward_adjustment": 0,
            "reward_samples": 0,
        }
    x = [1.0] + vector
    probability = _sigmoid(sum(float(w) * value for w, value in zip(model["weights"], x)))
    samples = int(model["samples"])
    if samples < 3:
        adjustment = 0
    else:
        confidence = min(1.0, samples / 12.0)
        adjustment = int(round(max(-8.0, min(8.0, (probability - 0.5) * 24.0 * confidence))))

    # Win/loss classification alone ignores payoff size. Add a separate,
    # sample-qualified reward signal from verified net PnL / entry notional.
    # Prefer a mature regime sample; otherwise fall back to the global strategy
    # history so a young regime bucket cannot hide a well-established loss trend.
    reward_model = (
        directional_regime if directional_regime is not None
        and int(directional_regime["samples"]) >= 10
        else directional_global if directional_global is not None
        and int(directional_global["samples"]) >= 10
        else regime_model if regime_model is not None
        and int(regime_model["samples"]) >= 10 else global_model
    )
    reward_samples = int(reward_model["samples"]) if reward_model is not None else 0
    average_reward = (
        float(reward_model["net_reward"]) / reward_samples
        if reward_model is not None and reward_samples else 0.0
    )
    if not math.isfinite(average_reward):
        raise ValueError("Invalid average strategy reward")
    if reward_samples < 10:
        reward_adjustment = 0
    else:
        reward_confidence = min(1.0, reward_samples / 30.0)
        reward_adjustment = int(round(max(
            -8.0, min(8.0, average_reward * 20000.0 * reward_confidence)
        )))
    return {
        "probability": probability, "samples": samples,
        "adjustment": adjustment,
        "average_normalized_reward": average_reward,
        "reward_adjustment": reward_adjustment,
        "reward_samples": reward_samples,
        "direction": direction or "ALL",
        "scope": (
            "DIRECTION_REGIME" if model is directional_regime and directional_regime is not None
            else "DIRECTION" if model is directional_global and directional_global is not None
            else "REGIME" if model is regime_model and regime_model is not None
            else "GLOBAL"
        ),
    }



def build_strategy_learning_report(path: Path = DEFAULT_STRATEGY_MODEL) -> dict[str, Any]:
    """Return read-only aggregate, directional, and regime metrics."""
    data = _load(path)

    def metrics(model: Mapping[str, Any], *, strategy: str,
                direction: str = "ALL", regime: str | None = None) -> dict[str, Any]:
        samples = int(model["samples"])
        wins = int(model.get("wins", 0))
        breakeven = int(model.get("breakeven", 0))
        if wins < 0 or breakeven < 0 or wins + breakeven > samples:
            raise ValueError("Strategy model outcome counters are invalid")
        reward = float(model.get("net_reward", 0.0))
        if not math.isfinite(reward):
            raise ValueError("Strategy model reward counter is invalid")
        row = {
            "strategy": strategy,
            "direction": direction,
            "samples": samples,
            "wins": wins,
            "losses": samples - wins - breakeven,
            "breakeven": breakeven,
            "win_rate_pct": round((wins / samples) * 100.0, 2) if samples else 0.0,
            "normalized_net_reward": reward,
            "average_normalized_reward": reward / samples if samples else 0.0,
        }
        if regime is not None:
            row["regime"] = regime
        return row

    strategies = []
    regimes = []
    directions = []
    direction_regimes = []
    for name, model in sorted(data["models"].items()):
        # Supported keys: STRATEGY, STRATEGY@REGIME,
        # STRATEGY#DIRECTION, STRATEGY#DIRECTION@REGIME.
        core, has_regime, regime = name.partition("@")
        strategy, has_direction, direction = core.partition("#")
        direction = direction if has_direction else "ALL"
        if has_direction and has_regime:
            direction_regimes.append(metrics(
                model, strategy=strategy, direction=direction, regime=regime,
            ))
        elif has_direction:
            directions.append(metrics(
                model, strategy=strategy, direction=direction,
            ))
        elif has_regime:
            regimes.append(metrics(model, strategy=strategy, regime=regime))
        else:
            strategies.append(metrics(model, strategy=strategy))

    return {
        "sample_size": sum(item["samples"] for item in strategies),
        "strategies": strategies,
        "regime_sample_size": sum(item["samples"] for item in regimes),
        "regimes": regimes,
        "direction_sample_size": sum(item["samples"] for item in directions),
        "directions": directions,
        "direction_regime_sample_size": sum(item["samples"] for item in direction_regimes),
        "direction_regimes": direction_regimes,
    }

def verified_trade_id(close_order_id: str, symbol: str) -> str:
    """Create a stable opaque id for one exchange close execution."""
    if not isinstance(close_order_id, str) or not close_order_id.strip():
        raise ValueError("A verified close order ID is required")
    if not isinstance(symbol, str) or not symbol.endswith("USDT"):
        raise ValueError("A valid symbol is required")
    return hashlib.sha256(f"{symbol}|{close_order_id}".encode("utf-8")).hexdigest()
