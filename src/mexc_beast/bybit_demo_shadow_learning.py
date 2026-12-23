"""Separate, bounded shadow-trade journal for evaluating rejected Demo signals.

Shadow outcomes are estimates from completed public candles. They are never
written to the exchange-verified trade journal and must not be treated as fills.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import tempfile
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Iterable

DEFAULT_SHADOW_STATE = Path("reports/bybit_demo_shadow_learning.json")
MAX_CANDIDATES = 2000
MAX_AGE_MS = 90 * 60 * 1000  # Keep candidate lifetime inside the scanner's 120-minute candle window.
ALLOWED_STRATEGIES = {
    "TREND_FOLLOWING", "BREAKOUT", "PULLBACK_CONTINUATION",
    "MEAN_REVERSION", "MULTITIMEFRAME_MOMENTUM", "UNCLASSIFIED",
}


def _decimal(value: object, field: str) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"Invalid shadow {field}") from exc
    if not result.is_finite():
        raise ValueError(f"Invalid shadow {field}")
    return result


def _atomic_write(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=path.name + ".", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _load(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict) or payload.get("schema_version") != 1:
            raise ValueError("Unsupported shadow-state schema")
        rows = payload.get("candidates")
        if not isinstance(rows, list) or len(rows) > MAX_CANDIDATES:
            raise ValueError("Malformed shadow candidate list")
        clean = []
        seen = set()
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError("Malformed shadow candidate")
            required = {
                "candidate_id", "symbol", "direction", "strategy_name",
                "entry_price", "stop_loss", "take_profit", "created_at_ms",
                "expires_at_ms", "status",
            }
            if not required.issubset(row):
                raise ValueError("Incomplete shadow candidate")
            symbol, direction = row["symbol"], row["direction"]
            strategy = row["strategy_name"]
            cid = row["candidate_id"]
            if (not isinstance(symbol, str) or not symbol.endswith("USDT")
                    or not symbol[:-4].isalnum()
                    or direction not in {"LONG", "SHORT"}
                    or strategy not in ALLOWED_STRATEGIES
                    or not isinstance(cid, str) or len(cid) != 64 or cid in seen
                    or row["status"] not in {"PENDING", "CLOSED"}):
                raise ValueError("Invalid shadow candidate identity")
            entry = _decimal(row["entry_price"], "entry")
            stop = _decimal(row["stop_loss"], "stop")
            target = _decimal(row["take_profit"], "target")
            created, expires = int(row["created_at_ms"]), int(row["expires_at_ms"])
            if entry <= 0 or stop <= 0 or target <= 0 or created <= 0 or expires <= created:
                raise ValueError("Invalid shadow candidate levels or timestamps")
            if direction == "LONG" and not stop < entry < target:
                raise ValueError("Invalid LONG shadow levels")
            if direction == "SHORT" and not target < entry < stop:
                raise ValueError("Invalid SHORT shadow levels")
            item = dict(row)
            item.update({
                "entry_price": str(entry), "stop_loss": str(stop),
                "take_profit": str(target), "created_at_ms": created,
                "expires_at_ms": expires,
            })
            seen.add(cid)
            clean.append(item)
        return clean
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise ValueError("Shadow learning state is corrupt; refusing to overwrite") from exc


def pending_shadow_symbols(path: Path = DEFAULT_SHADOW_STATE, *, limit: int = 40) -> set[str]:
    """Return a bounded set of most recently tracked symbols for continued candle updates."""
    if not 1 <= int(limit) <= 100:
        raise ValueError("Shadow symbol limit must be between 1 and 100")
    rows = _load(path)
    symbols = []
    seen = set()
    for row in reversed(rows):
        if row["status"] == "PENDING" and row["symbol"] not in seen:
            symbols.append(row["symbol"])
            seen.add(row["symbol"])
            if len(symbols) >= limit:
                break
    return set(symbols)


def record_shadow_candidate(
    path: Path = DEFAULT_SHADOW_STATE, *, symbol: str, direction: str,
    strategy_name: str, entry_price: str, stop_loss: str, take_profit: str,
    created_at_ms: int, rejection_reason: str, features: dict[str, float] | None = None,
    max_age_ms: int = MAX_AGE_MS,
) -> dict[str, Any]:
    """Store one hypothetical setup; duplicate identities are idempotent."""
    if not isinstance(symbol, str) or not symbol.endswith("USDT") or not symbol[:-4].isalnum():
        raise ValueError("Invalid shadow symbol")
    if direction not in {"LONG", "SHORT"} or strategy_name not in ALLOWED_STRATEGIES:
        raise ValueError("Invalid shadow strategy identity")
    entry, stop, target = (_decimal(entry_price, "entry"),
                           _decimal(stop_loss, "stop"),
                           _decimal(take_profit, "target"))
    if entry <= 0 or stop <= 0 or target <= 0:
        raise ValueError("Shadow prices must be positive")
    if direction == "LONG" and not stop < entry < target:
        raise ValueError("Invalid LONG shadow levels")
    if direction == "SHORT" and not target < entry < stop:
        raise ValueError("Invalid SHORT shadow levels")
    created = int(created_at_ms)
    if created <= 0 or not 60_000 <= int(max_age_ms) <= MAX_AGE_MS:
        raise ValueError("Invalid shadow candidate lifetime")
    if not isinstance(rejection_reason, str) or not rejection_reason.strip():
        raise ValueError("Shadow rejection reason is required")
    # Categorical context is intentionally retained as text. The strategy
    # learner uses regime_name/direction for model bucketing, while its
    # numeric feature vector reads only FEATURE_KEYS.
    safe_features: dict[str, float | str] = {}
    categorical = {
        "regime_name": {"TREND_UP", "TREND_DOWN", "HIGH_VOLATILITY", "RANGE", "TRANSITION", "UNKNOWN"},
        "direction": {"LONG", "SHORT", "UNKNOWN"},
    }
    for key, value in (features or {}).items():
        name = str(key)
        if name in categorical:
            category = str(value).upper()
            if category not in categorical[name]:
                raise ValueError(f"Invalid shadow categorical feature: {name}")
            safe_features[name] = category
            continue
        number = float(value)
        if not math.isfinite(number):
            raise ValueError("Non-finite shadow feature")
        safe_features[name] = number
    identity = "|".join((symbol, direction, strategy_name, str(entry), str(stop),
                         str(target), str(created)))
    candidate_id = hashlib.sha256(identity.encode("utf-8")).hexdigest()
    rows = _load(path)
    existing = next((item for item in rows if item["candidate_id"] == candidate_id), None)
    if existing:
        return {"recorded": False, "duplicate": True, "candidate_id": candidate_id}
    rows.append({
        "candidate_id": candidate_id, "symbol": symbol, "direction": direction,
        "strategy_name": strategy_name, "entry_price": str(entry),
        "stop_loss": str(stop), "take_profit": str(target),
        "created_at_ms": created, "expires_at_ms": created + int(max_age_ms),
        "rejection_reason": rejection_reason.strip()[:240],
        "features": safe_features, "status": "PENDING",
    })
    _atomic_write(path, {"schema_version": 1, "candidates": rows[-MAX_CANDIDATES:]})
    return {"recorded": True, "duplicate": False, "candidate_id": candidate_id}


def resolve_shadow_candidates(
    path: Path = DEFAULT_SHADOW_STATE, *, symbol: str,
    candles: Iterable[object], now_ms: int,
    taker_fee_rate: str = "0.00055", slippage_rate: str = "0.0005",
) -> dict[str, int]:
    """Resolve pending setups against closed OHLC candles, stop-first on ambiguity."""
    fee, slippage = _decimal(taker_fee_rate, "fee"), _decimal(slippage_rate, "slippage")
    if fee < 0 or slippage < 0 or fee + slippage >= 1:
        raise ValueError("Invalid shadow trading costs")
    parsed = []
    for candle in candles:
        def field(name):
            return getattr(candle, name) if hasattr(candle, name) else candle[name]
        raw_stamp = getattr(candle, "timestamp_ms", None)
        if raw_stamp is None:
            raw_stamp = field("timestamp") * 1000 if hasattr(candle, "timestamp") else field("timestamp_ms")
        stamp = int(raw_stamp)
        high, low, close = (_decimal(field(name), name) for name in ("high", "low", "close"))
        if stamp <= 0 or min(high, low, close) <= 0 or high < low:
            raise ValueError("Invalid shadow candle")
        parsed.append((stamp, high, low, close))
    parsed.sort(key=lambda item: item[0])
    rows = _load(path)
    resolved = 0
    pending = 0
    for row in rows:
        if row["status"] != "PENDING":
            continue
        if row["symbol"] != symbol:
            pending += 1
            continue
        entry = Decimal(row["entry_price"])
        stop, target = Decimal(row["stop_loss"]), Decimal(row["take_profit"])
        direction = row["direction"]
        outcome = None
        for stamp, high, low, close in parsed:
            # Candles are one-minute bars; only score fully closed bars, and
            # never use bars that begin after the hypothetical expiry.
            if (stamp <= row["created_at_ms"]
                    or stamp + 60_000 > row["expires_at_ms"]
                    or stamp + 60_000 > int(now_ms)):
                continue
            stop_hit = low <= stop if direction == "LONG" else high >= stop
            target_hit = high >= target if direction == "LONG" else low <= target
            if stop_hit:
                outcome = ("STOP_LOSS", stop, stamp)
                break
            if target_hit:
                outcome = ("TAKE_PROFIT", target, stamp)
                break
        if outcome is None and int(now_ms) >= row["expires_at_ms"]:
            # Use the first fully closed one-minute candle whose close is
            # strictly after expiry (the candle spanning expiry, or next bar).
            eligible = [
                item for item in parsed
                if (row["created_at_ms"] < item[0]
                    and item[0] + 60_000 <= int(now_ms)
                    and item[0] + 60_000 > row["expires_at_ms"])
            ]
            if eligible:
                stamp, _, _, close = eligible[0]
                outcome = ("TIMEOUT", close, stamp)
        if outcome is None:
            pending += 1
            continue
        reason, exit_price, closed_at = outcome
        gross = ((exit_price - entry) / entry if direction == "LONG"
                 else (entry - exit_price) / entry)
        net = gross - (Decimal("2") * (fee + slippage))
        # Train only the independent shadow model. Verified Demo outcomes
        # continue to use their own journal and model file.
        from mexc_beast.bybit_strategy_learning import (
            DEFAULT_SHADOW_STRATEGY_MODEL, STRATEGIES,
            record_shadow_strategy_outcome,
        )
        if row["strategy_name"] in STRATEGIES:
            model_path = (
                DEFAULT_SHADOW_STRATEGY_MODEL if path == DEFAULT_SHADOW_STATE
                else path.with_name("shadow_strategy_model.json")
            )
            record_shadow_strategy_outcome(
                model_path, candidate_id=row["candidate_id"],
                strategy_name=row["strategy_name"],
                features=row.get("features", {}),
                net_return_pct=str(net * Decimal("100")),
            )
        row.update({
            "status": "CLOSED", "exit_reason": reason,
            "exit_price": str(exit_price), "closed_at_ms": closed_at,
            "net_return_pct": str(net * Decimal("100")),
        })
        resolved += 1
    if resolved:
        _atomic_write(path, {"schema_version": 1, "candidates": rows[-MAX_CANDIDATES:]})
    return {"resolved": resolved, "pending": pending}
