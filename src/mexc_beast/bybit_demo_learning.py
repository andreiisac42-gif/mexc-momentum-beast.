"""Persistent, bounded feedback journal for Bybit Demo trade outcomes.

This records verified exchange outcomes, summarizes recurring losses, and exposes
read-only performance breakdowns. Adaptive risk may only reduce exposure after
verified losses; it never raises risk above the configured baseline.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import tempfile
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

DEFAULT_LEARNING_STATE = Path("reports/bybit_demo_learning.json")


def _atomic_write(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=path.name + ".", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, path)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def record_verified_outcome(
    path: Path,
    *,
    symbol: str,
    direction: str,
    quantity: str,
    entry_price: str,
    exit_price: str,
    closed_pnl: str,
    updated_time: str,
    exit_reason: str,
    close_order_id: str | None = None,
) -> dict[str, Any]:
    """Persist one exchange-verified close once; duplicate observations are ignored."""
    if not symbol.endswith("USDT") or direction not in {"LONG", "SHORT"}:
        raise ValueError("Invalid learning outcome identity")
    try:
        pnl = Decimal(str(closed_pnl))
        qty = Decimal(str(quantity))
        entry = Decimal(str(entry_price))
        exit_ = Decimal(str(exit_price))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError("Invalid learning outcome numeric field") from exc
    if (not all(x.is_finite() for x in (pnl, qty, entry, exit_))
            or qty <= 0 or entry <= 0 or exit_ <= 0):
        raise ValueError("Invalid learning outcome numeric field")
    if close_order_id is not None and (
        not isinstance(close_order_id, str) or not close_order_id.strip()
    ):
        raise ValueError("Invalid close order ID")
    identity = "|".join((symbol, direction, str(qty), str(entry), str(exit_),
                         str(pnl), str(updated_time), close_order_id or ""))
    trade_id = hashlib.sha256(identity.encode("utf-8")).hexdigest()
    if path.exists():
        # Validate the complete journal before appending; never preserve or extend
        # a partially malformed file while calculating adaptive statistics.
        build_learning_report(path)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or data.get("schema_version") != 1:
                raise ValueError("Unsupported learning-state schema")
            trades = data.get("trades")
            if not isinstance(trades, list):
                raise ValueError("Malformed learning trade list")
        except (OSError, ValueError, TypeError) as exc:
            raise ValueError("Learning state is corrupt; refusing to overwrite") from exc
    else:
        trades = []
    duplicate = any(item.get("trade_id") == trade_id for item in trades)
    if not duplicate:
        trades.append({
            "trade_id": trade_id, "symbol": symbol, "direction": direction,
            "quantity": str(qty), "entry_price": str(entry), "exit_price": str(exit_),
            "closed_pnl": str(pnl), "updated_time": str(updated_time),
            "exit_reason": str(exit_reason),
            **({"close_order_id": close_order_id} if close_order_id else {}),
        })
    trades = trades[-1000:]
    matching = [item for item in trades
                if item["symbol"] == symbol and item["direction"] == direction]
    try:
        matching.sort(key=lambda item: int(item["updated_time"]))
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("Learning trade timestamp is invalid") from exc
    wins = sum(Decimal(item["closed_pnl"]) > 0 for item in matching)
    losses = sum(Decimal(item["closed_pnl"]) < 0 for item in matching)
    total = sum((Decimal(item["closed_pnl"]) for item in matching), Decimal("0"))
    streak = 0
    for item in reversed(matching):
        if Decimal(item["closed_pnl"]) < 0:
            streak += 1
        else:
            break
    payload = {"schema_version": 1, "trades": trades}
    _atomic_write(path, payload)
    return {
        "recorded": not duplicate, "duplicate": duplicate,
        "symbol": symbol, "direction": direction, "sample_size": len(matching),
        "wins": wins, "losses": losses, "net_closed_pnl": str(total),
        "consecutive_losses": streak,
    }




DEFAULT_PENDING_CLOSES = Path("reports/bybit_demo_learning_pending.json")


def _load_pending_closes(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("schema_version") != 1:
            raise ValueError("Unsupported pending-close schema")
        rows = data.get("pending")
        if not isinstance(rows, list):
            raise ValueError("Malformed pending-close list")
        clean = []
        seen = set()
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError("Malformed pending-close row")
            order_id, symbol = row.get("order_id"), row.get("symbol")
            direction, reason = row.get("direction"), row.get("exit_reason")
            strategy_name, features = row.get("strategy_name"), row.get("features")
            if (not isinstance(order_id, str) or not order_id
                    or not isinstance(symbol, str) or not symbol.endswith("USDT")
                    or not symbol[:-4].isalnum()
                    or direction not in {"LONG", "SHORT"}
                    or not isinstance(reason, str) or not reason.strip()
                    or order_id in seen):
                raise ValueError("Invalid or duplicate pending-close identity")
            item = {
                "order_id": order_id, "symbol": symbol,
                "direction": direction, "exit_reason": reason.strip(),
            }
            if strategy_name is not None or features is not None:
                allowed = {
                    "TREND_FOLLOWING", "BREAKOUT", "PULLBACK_CONTINUATION",
                    "MEAN_REVERSION", "MULTITIMEFRAME_MOMENTUM",
                }
                expected = {
                    "signal_score", "regime_confidence", "volume_ratio",
                    "spread_bps", "atr_pct", "chart_alignment",
                }
                if (strategy_name not in allowed or not isinstance(features, dict)
                        or set(features) not in (expected, expected | {"regime_name"}, expected | {"direction"}, expected | {"regime_name", "direction"})):
                    raise ValueError("Invalid pending-close strategy context")
                regime_name = str(features.get("regime_name", "UNKNOWN")).upper()
        direction_feature = str(features.get("direction", "UNKNOWN")).upper()
        if direction_feature not in {"LONG", "SHORT", "UNKNOWN"}:
            raise ValueError("Invalid pending-close direction")
                if regime_name not in {"TREND_UP", "TREND_DOWN", "HIGH_VOLATILITY", "RANGE", "TRANSITION", "UNKNOWN"}:
                    raise ValueError("Invalid pending-close regime")
                for key, value in features.items():
                    if key == "regime_name":
                        continue
                    if (not isinstance(value, (int, float)) or isinstance(value, bool)
                            or not math.isfinite(float(value))):
                        raise ValueError("Invalid pending-close strategy feature")
                item["strategy_name"] = strategy_name
                item["features"] = dict(features)
            seen.add(order_id)
            clean.append(item)
        return clean
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise ValueError("Pending learning-close state is corrupt") from exc



def load_pending_closes(path: Path) -> list[dict[str, str]]:
    """Return validated durable pending close outcomes."""
    return _load_pending_closes(path)

def _save_pending_closes(path: Path, rows: list[dict[str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write(path, {"schema_version": 1, "pending": rows[-100:]})


def queue_pending_close(
    path: Path, *, order_id: str, symbol: str, direction: str, exit_reason: str,
    strategy_name: str | None = None, features: dict[str, float] | None = None,
) -> int:
    rows = _load_pending_closes(path)
    if any(row["order_id"] == order_id for row in rows):
        return len(rows)
    if (not isinstance(order_id, str) or not order_id
            or not symbol.endswith("USDT") or direction not in {"LONG", "SHORT"}
            or not isinstance(exit_reason, str) or not exit_reason.strip()):
        raise ValueError("Invalid pending learning-close identity")
    item = {
        "order_id": order_id, "symbol": symbol,
        "direction": direction, "exit_reason": exit_reason.strip(),
    }
    if strategy_name is not None or features is not None:
        allowed = {
            "TREND_FOLLOWING", "BREAKOUT", "PULLBACK_CONTINUATION",
            "MEAN_REVERSION", "MULTITIMEFRAME_MOMENTUM",
        }
        expected = {
            "signal_score", "regime_confidence", "volume_ratio",
            "spread_bps", "atr_pct", "chart_alignment",
        }
        if (strategy_name not in allowed or not isinstance(features, dict)
                or set(features) not in (expected, expected | {"regime_name"})):
            raise ValueError("Invalid pending-close strategy context")
        regime_name = str(features.get("regime_name", "UNKNOWN")).upper()
        if regime_name not in {"TREND_UP", "TREND_DOWN", "HIGH_VOLATILITY", "RANGE", "TRANSITION", "UNKNOWN"}:
            raise ValueError("Invalid pending-close regime")
        for key, value in features.items():
            if key in {"regime_name", "direction"}:
                continue
            if (not isinstance(value, (int, float)) or isinstance(value, bool)
                    or not math.isfinite(float(value))):
                raise ValueError(f"Invalid pending-close strategy feature: {key}")
        item["strategy_name"] = strategy_name
        item["features"] = dict(features)
    if len(rows) >= 100:
        raise ValueError("Pending learning-close journal is full; refusing to discard outcomes")
    rows.append(item)
    _save_pending_closes(path, rows)
    return len(rows)


def remove_pending_close(path: Path, order_id: str) -> int:
    rows = _load_pending_closes(path)
    remaining = [row for row in rows if row["order_id"] != order_id]
    if len(remaining) != len(rows):
        _save_pending_closes(path, remaining)
    return len(remaining)

def build_learning_report(path: Path) -> dict[str, Any]:
    """Build read-only performance summaries from verified journal rows."""
    if not path.exists():
        return {"sample_size": 0, "groups": [], "exit_reasons": []}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("schema_version") != 1:
            raise ValueError("Unsupported learning-state schema")
        trades = data.get("trades")
        if not isinstance(trades, list):
            raise ValueError("Malformed learning trade list")
        clean = []
        for item in trades:
            if not isinstance(item, dict):
                raise ValueError("Malformed learning trade row")
            symbol, direction, reason = (
                item.get("symbol"), item.get("direction"), item.get("exit_reason")
            )
            close_order_id = item.get("close_order_id")
            if (not isinstance(symbol, str) or not symbol.endswith("USDT")
                    or not symbol[:-4].isalnum()
                    or direction not in {"LONG", "SHORT"}
                    or not isinstance(reason, str) or not reason.strip()
                    or (close_order_id is not None and
                        (not isinstance(close_order_id, str) or not close_order_id.strip()))):
                raise ValueError("Invalid learning trade identity or exit reason")
            timestamp = int(item.get("updated_time"))
            pnl = Decimal(str(item.get("closed_pnl")))
            if timestamp <= 0 or not pnl.is_finite():
                raise ValueError("Invalid learning timestamp or PnL")
            clean.append({
                "symbol": symbol, "direction": direction,
                "exit_reason": reason.strip(), "updated_time": timestamp,
                "closed_pnl": pnl,
            })
    except (OSError, ValueError, TypeError, KeyError, InvalidOperation) as exc:
        raise ValueError("Learning journal invalid; refusing misleading statistics") from exc

    def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
        pnls = [row["closed_pnl"] for row in rows]
        wins = [value for value in pnls if value > 0]
        losses = [value for value in pnls if value < 0]
        flats = sum(value == 0 for value in pnls)
        total = sum(pnls, Decimal("0"))
        gross_profit = sum(wins, Decimal("0"))
        gross_loss = abs(sum(losses, Decimal("0")))
        average_win = gross_profit / len(wins) if wins else Decimal("0")
        average_loss = sum(losses, Decimal("0")) / len(losses) if losses else Decimal("0")
        expectancy = total / len(pnls) if pnls else Decimal("0")
        profit_factor = gross_profit / gross_loss if gross_loss else None
        win_rate = Decimal(len(wins)) / Decimal(len(pnls)) * Decimal("100") if pnls else Decimal("0")
        streak = max_streak = 0
        cumulative = peak = max_drawdown = Decimal("0")
        for row in sorted(rows, key=lambda item: item["updated_time"]):
            value = row["closed_pnl"]
            streak = streak + 1 if value < 0 else 0
            max_streak = max(max_streak, streak)
            cumulative += value
            peak = max(peak, cumulative)
            max_drawdown = max(max_drawdown, peak - cumulative)
        return {
            "sample_size": len(rows), "wins": len(wins), "losses": len(losses),
            "breakeven": flats, "win_rate_pct": str(win_rate.quantize(Decimal("0.01"))),
            "net_closed_pnl": str(total), "average_win": str(average_win),
            "average_loss": str(average_loss),
            "expectancy_per_trade": str(expectancy),
            "profit_factor": str(profit_factor) if profit_factor is not None else None,
            "max_consecutive_losses": max_streak,
            "max_closed_pnl_drawdown": str(max_drawdown),
        }

    grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
    by_reason: dict[str, list[dict[str, Any]]] = {}
    for row in clean:
        grouped.setdefault((row["symbol"], row["direction"]), []).append(row)
        by_reason.setdefault(row["exit_reason"], []).append(row)
    groups = [
        {"symbol": symbol, "direction": direction, **summarize(rows)}
        for (symbol, direction), rows in sorted(grouped.items())
    ]
    reasons = [
        {"exit_reason": reason, **summarize(rows)}
        for reason, rows in sorted(by_reason.items())
    ]
    return {"sample_size": len(clean), "groups": groups, "exit_reasons": reasons}

def adaptive_risk_profile(
    path: Path,
    *,
    symbol: str,
    direction: str,
    now_epoch_ms: int | None = None,
) -> dict[str, Any]:
    """Return a loss-only risk brake; learning can reduce, never increase, risk.

    One recent consecutive loss trims risk/leverage; repeated losses reduce
    exposure further. The profile is scoped to the exact symbol and direction.
    """
    if not symbol.endswith("USDT") or direction not in {"LONG", "SHORT"}:
        raise ValueError("Invalid adaptive risk identity")
    if not path.exists():
        return {"sample_size": 0, "consecutive_losses": 0,
                "risk_multiplier": "1", "max_leverage": 100,
                "entry_blocked": False, "reason": "NO_HISTORY"}
    try:
        # A malformed row for another symbol is still a corrupt journal.
        # Validate the entire file rather than silently skipping bad history.
        build_learning_report(path)
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("schema_version") != 1:
            raise ValueError("Unsupported learning-state schema")
        trades = data.get("trades")
        if not isinstance(trades, list):
            raise ValueError("Malformed learning trade list")
        matching = [item for item in trades
                    if isinstance(item, dict)
                    and item.get("symbol") == symbol
                    and item.get("direction") == direction]
        matching.sort(key=lambda item: int(item["updated_time"]))
        for item in matching:
            value = Decimal(str(item.get("closed_pnl")))
            if not value.is_finite():
                raise ValueError("Non-finite learning PnL")
        streak = 0
        for item in reversed(matching):
            if Decimal(str(item["closed_pnl"])) < 0:
                streak += 1
            else:
                break
        # A single winning close must not immediately restore full risk after
        # a loss. Recover in three bounded steps; a breakeven/non-positive close
        # resets the win counter but preserves the last loss-based risk brake.
        last_loss_index = next(
            (index for index in range(len(matching) - 1, -1, -1)
             if Decimal(str(matching[index]["closed_pnl"])) < 0),
            None,
        )
        has_loss_history = last_loss_index is not None
        loss_streak_at_last_loss = 0
        wins_since_last_loss = 0
        if last_loss_index is not None:
            for item in reversed(matching[:last_loss_index + 1]):
                if Decimal(str(item["closed_pnl"])) < 0:
                    loss_streak_at_last_loss += 1
                else:
                    break
            for item in reversed(matching[last_loss_index + 1:]):
                if Decimal(str(item["closed_pnl"])) <= 0:
                    break
                wins_since_last_loss += 1
    except (OSError, ValueError, TypeError, KeyError, InvalidOperation) as exc:
        raise ValueError("Learning state invalid; refusing adaptive entry sizing") from exc

    entry_blocked = False
    cooldown_minutes = None
    if streak == 0 and not has_loss_history:
        multiplier, leverage, reason = Decimal("1"), 100, "NO_LOSS_STREAK"
    elif streak == 0 and wins_since_last_loss == 1:
        multiplier, leverage, reason = Decimal("0.50"), 30, "RECOVERY_AFTER_ONE_VERIFIED_WIN"
    elif streak == 0 and wins_since_last_loss == 2:
        multiplier, leverage, reason = Decimal("0.75"), 50, "RECOVERY_AFTER_TWO_VERIFIED_WINS"
    elif streak == 0 and wins_since_last_loss >= 3:
        multiplier, leverage, reason = Decimal("1"), 100, "RECOVERY_CONFIRMED_THREE_VERIFIED_WINS"
    elif streak == 0:
        if loss_streak_at_last_loss == 1:
            multiplier, leverage, reason = Decimal("0.75"), 50, "LOSS_BRAKE_RETAINED_AFTER_NON_WIN"
        elif loss_streak_at_last_loss == 2:
            multiplier, leverage, reason = Decimal("0.50"), 30, "LOSS_BRAKE_RETAINED_AFTER_NON_WIN"
        else:
            multiplier, leverage, reason = Decimal("0.25"), 15, "LOSS_BRAKE_RETAINED_AFTER_NON_WIN"
    elif streak == 1:
        multiplier, leverage, reason = Decimal("0.75"), 50, "ONE_CONSECUTIVE_LOSS"
    elif streak == 2:
        multiplier, leverage, reason = Decimal("0.50"), 30, "TWO_CONSECUTIVE_LOSSES"
    else:
        multiplier, leverage, reason = Decimal("0.25"), 15, "THREE_OR_MORE_CONSECUTIVE_LOSSES"

    # A symbol-only streak misses a strategy-wide failure when losses rotate
    # across many symbols. Evaluate the latest outcomes for this direction
    # across the whole account as a second, independent quality brake.
    directional = [
        item for item in trades
        if isinstance(item, dict) and item.get("direction") == direction
    ]
    directional.sort(key=lambda item: int(item["updated_time"]))
    recent_directional = directional[-12:]
    directional_sample = len(recent_directional)
    directional_net = sum(
        (Decimal(str(item["closed_pnl"])) for item in recent_directional),
        Decimal("0"),
    )
    directional_wins = [
        Decimal(str(item["closed_pnl"])) for item in recent_directional
        if Decimal(str(item["closed_pnl"])) > 0
    ]
    directional_losses = [
        Decimal(str(item["closed_pnl"])) for item in recent_directional
        if Decimal(str(item["closed_pnl"])) < 0
    ]
    directional_gross_profit = sum(directional_wins, Decimal("0"))
    directional_gross_loss = abs(sum(directional_losses, Decimal("0")))
    directional_win_rate = (
        Decimal(len(directional_wins)) / Decimal(directional_sample)
        if directional_sample else Decimal("0")
    )
    directional_profit_factor = (
        directional_gross_profit / directional_gross_loss
        if directional_gross_loss > 0 else
        (Decimal("Infinity") if directional_gross_profit > 0 else Decimal("0"))
    )
    weak_directional_edge = (
        directional_sample >= 8
        and directional_net <= 0
        and directional_win_rate < Decimal("0.45")
        and directional_profit_factor < Decimal("0.80")
    )
    if weak_directional_edge:
        multiplier = min(multiplier, Decimal("0.25"))
        leverage = min(leverage, 10)
        reason = "DIRECTIONAL_EDGE_DEGRADED"

    # Cooldown is tied to the latest verified loss in the affected scope.
    # A poor rolling direction profile pauses that direction for one hour;
    # a symbol-specific streak keeps the existing 30-minute protection.
    try:
        current_ms = int(now_epoch_ms) if now_epoch_ms is not None else 0
        if streak >= 3:
            last_loss_ms = int(matching[-1]["updated_time"])
            if current_ms > 0 and last_loss_ms > 0 and current_ms - last_loss_ms < 30 * 60 * 1000:
                entry_blocked = True
                cooldown_minutes = 30
                reason = "THREE_LOSSES_30_MINUTE_COOLDOWN"
        if weak_directional_edge and directional:
            last_directional_ms = int(directional[-1]["updated_time"])
            last_directional_pnl = Decimal(str(directional[-1]["closed_pnl"]))
            if (last_directional_pnl < 0 and current_ms > 0 and last_directional_ms > 0
                    and current_ms - last_directional_ms < 60 * 60 * 1000):
                entry_blocked = True
                cooldown_minutes = 60
                reason = "DIRECTIONAL_EDGE_60_MINUTE_COOLDOWN"
    except (KeyError, TypeError, ValueError, InvalidOperation) as exc:
        raise ValueError("Learning cooldown timestamp invalid; refusing new entry") from exc

    return {
        "sample_size": len(matching), "consecutive_losses": streak,
        "risk_multiplier": str(multiplier), "max_leverage": leverage,
        "entry_blocked": entry_blocked, "reason": reason,
        "cooldown_minutes": cooldown_minutes,
        "directional_sample_size": directional_sample,
        "directional_recent_net_pnl": str(directional_net),
        "directional_win_rate": str(directional_win_rate),
        "directional_profit_factor": (
            str(directional_profit_factor)
            if directional_profit_factor.is_finite() else None
        ),
    }
