"""Continuous Bybit Demo scanner/execution loop.

Trading is disabled unless BOTH explicit CLI confirmation flags are supplied.
The client is pinned to api-demo.bybit.com and attaches exchange-side TP/SL
to every market entry. Local risk state is persisted atomically.
"""
from __future__ import annotations

import argparse
from dataclasses import replace
import hashlib
import json
import math
import os
import tempfile
import time
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from mexc_beast.bybit_decision_engine import build_bybit_decision
from mexc_beast.bybit_demo_execution import BybitDemoExecutionClient, BybitDemoExecutionError
from mexc_beast.bybit_demo_risk import DemoRiskConfig
from mexc_beast.bybit_demo_profit_exit import (
    DEFAULT_MIN_NET_PROFIT_USDT, DEFAULT_SLIPPAGE_RATE,
    FALLBACK_TAKER_FEE_RATE, estimate_net_profit,
)
from mexc_beast.bybit_demo_profit_lock import evaluate_profit_lock
from mexc_beast.bybit_demo_learning import (
    DEFAULT_LEARNING_STATE, DEFAULT_PENDING_CLOSES, adaptive_risk_profile, build_learning_report,
    queue_pending_close, record_verified_outcome, remove_pending_close, load_pending_closes,
)
from mexc_beast.bybit_strategy_learning import (
    DEFAULT_STRATEGY_MODEL, build_strategy_learning_report,
    record_verified_strategy_outcome, verified_trade_id,
)
from mexc_beast.bybit_demo_shadow_learning import (
    DEFAULT_SHADOW_STATE, pending_shadow_symbols, record_shadow_candidate,
    resolve_shadow_candidates,
)
from mexc_beast.bybit_autonomous_optimizer import optimize_shadow_strategies
from mexc_beast.bybit_strategy_discovery import discover_strategies
from mexc_beast.bybit_strategy_exit_engine import confirmed_strategy_reversal
from mexc_beast.market.regime import leverage_cap_for_regime
from mexc_beast.bybit_scan import scan_bybit
from mexc_beast.exchange.bybit_public import BybitPublicClient

D = Decimal
DEFAULT_STATE = Path("reports/bybit_demo_risk_state.json")

DEFAULT_POSITION_STATE = Path("reports/bybit_demo_position_state.json")
DEFAULT_PENDING_ENTRY_STATE = Path("reports/bybit_demo_pending_entries.json")
DEFAULT_PROFIT_LOCK_STATE = Path("reports/bybit_demo_profit_lock_state.json")
DEFAULT_STRATEGY_CONTEXT = Path("reports/bybit_demo_strategy_context.json")



def _candidate_priority_key(row) -> tuple:
    """Rank entry candidates before consuming scarce portfolio slots.

    Higher signal quality, regime confidence, and chart alignment win;
    tighter spreads break ties. Invalid/non-finite metadata is least preferred.
    """
    signal = getattr(row, "signal", None)
    if signal is None:
        return (1, 0.0, 0.0, 0.0, 0.0, str(getattr(row, "symbol", "")))
    def finite(value, default=0.0):
        try:
            number = float(value)
            return number if math.isfinite(number) else default
        except (TypeError, ValueError, ArithmeticError):
            return default
    score = finite(getattr(signal, "score", 0))
    confidence = finite(getattr(row, "regime_confidence", 0))
    alignment = finite(getattr(row, "chart_alignment", 0))
    spread = finite(getattr(row, "spread_bps", float("inf")), float("inf"))
    return (
        0, -score, -confidence, -alignment, spread,
        str(getattr(row, "symbol", "")),
    )


def _regime_leverage_cap(row) -> int | None:
    """Return an additional leverage ceiling from a recognized market regime.

    This cap can only reduce the configured/learned ceiling. Unknown regime
    metadata leaves the existing risk policy unchanged; malformed confidence
    is treated conservatively as zero confidence.
    """
    signal = getattr(row, "signal", None)
    diagnostics = {}
    for item in (getattr(signal, "chart_diagnostics", ()) or ()):
        raw = str(item)
        if "=" in raw:
            key, value = raw.split("=", 1)
            diagnostics[key.strip().upper()] = value.strip().upper()
    regime = diagnostics.get("REGIME_NAME", "")
    bias = diagnostics.get("REGIME_BIAS", "NEUTRAL")
    direction = str(getattr(signal, "direction", "")).upper()
    known = {"TREND_UP", "TREND_DOWN", "HIGH_VOLATILITY", "RANGE", "TRANSITION"}
    if regime not in known:
        return None
    if bias not in {"LONG", "SHORT", "NEUTRAL"}:
        bias = "NEUTRAL"
    raw_confidence = diagnostics.get("REGIME_CONFIDENCE")
    if raw_confidence is None:
        confidence = 0
    else:
        try:
            parsed = D(raw_confidence)
            if not parsed.is_finite():
                confidence = 0
            else:
                if parsed <= D("1"):
                    parsed *= D("100")
                confidence = max(0, min(100, int(parsed)))
        except (ArithmeticError, TypeError, ValueError):
            confidence = 0
    cap = leverage_cap_for_regime(regime, direction, bias, confidence)
    return max(1, int(cap))


def _strategy_features(row) -> dict[str, float]:
    values = {}
    for item in (getattr(getattr(row, "signal", None), "chart_diagnostics", ()) or ()):
        raw = str(item)
        if "=" in raw:
            key, value = raw.split("=", 1)
            values[key.strip().upper()] = value.strip()
    def bounded(value, low, high):
        number = float(value)
        if not math.isfinite(number):
            raise ValueError("Non-finite strategy context feature")
        return max(low, min(high, number))
    regime_name = values.get("REGIME_NAME", "UNKNOWN").upper()
    if regime_name not in {"TREND_UP", "TREND_DOWN", "HIGH_VOLATILITY", "RANGE", "TRANSITION"}:
        regime_name = "UNKNOWN"
    direction = str(getattr(row.signal, "direction", "")).upper()
    if direction not in {"LONG", "SHORT"}:
        direction = "UNKNOWN"
    return {
        "regime_name": regime_name,
        "direction": direction,
        "signal_score": bounded(getattr(row.signal, "score", 0), 0.0, 100.0),
        "regime_confidence": bounded(values.get("REGIME_CONFIDENCE", 0.5), 0.0, 1.0),
        "volume_ratio": bounded(row.signal.volume_ratio, 0.0, 5.0),
        "spread_bps": bounded(row.spread_bps, 0.0, 50.0),
        "atr_pct": bounded(row.atr_pct or 0, 0.0, 5.0),
        "chart_alignment": bounded(row.chart_alignment, 0.0, 3.0),
    }


def _strategy_discovery_features(row) -> dict[str, float]:
    """Capture additional directional indicators for autonomous rule discovery only."""
    signal = getattr(row, "signal", None)
    if signal is None:
        return _strategy_features(row)
    features = _strategy_features(row)
    diagnostics = tuple(str(item).upper() for item in (getattr(signal, "chart_diagnostics", ()) or ()))
    values = {}
    flags = set()
    for item in diagnostics:
        if "=" in item:
            key, value = item.split("=", 1)
            values[key.strip()] = value.strip()
        else:
            flags.add(item.strip())
    direction = str(getattr(signal, "direction", "")).upper()
    try:
        if "RSI14" in values:
            rsi = float(values["RSI14"])
            if math.isfinite(rsi) and 0 <= rsi <= 100:
                features["rsi_directional"] = rsi if direction == "LONG" else 100.0 - rsi
        if "STOCH14" in values:
            stoch = float(values["STOCH14"])
            if math.isfinite(stoch) and 0 <= stoch <= 100:
                features["stoch_directional"] = stoch if direction == "LONG" else 100.0 - stoch
    except (TypeError, ValueError, OverflowError):
        pass
    for item in diagnostics:
        if item.startswith("INDICATOR_ALIGNMENT_") and "_OF_" in item:
            try:
                votes, total = item.removeprefix("INDICATOR_ALIGNMENT_").split("_OF_", 1)
                ratio = float(votes) / float(total)
                if math.isfinite(ratio) and 0 <= ratio <= 1:
                    features["indicator_alignment"] = ratio
            except (ValueError, ZeroDivisionError):
                pass
            break
    breakout_flag = "BREAKOUT_UP" if direction == "LONG" else "BREAKOUT_DOWN"
    regime_bias = values.get("REGIME_BIAS", "NEUTRAL")
    features["breakout_in_direction"] = float(breakout_flag in flags)
    features["regime_aligned"] = float(regime_bias == direction)
    for key, positive in (
        ("ema_aligned", "EMA9_ABOVE_EMA21" if direction == "LONG" else "EMA9_BELOW_EMA21"),
        ("macd_aligned", "MACD_BULLISH" if direction == "LONG" else "MACD_BEARISH"),
        ("vwap_aligned", "PRICE_ABOVE_VWAP" if direction == "LONG" else "PRICE_BELOW_VWAP"),
        ("dmi_aligned", "DMI_BULLISH" if direction == "LONG" else "DMI_BEARISH"),
        ("obv_aligned", "OBV_RISING" if direction == "LONG" else "OBV_FALLING"),
    ):
        features[key] = float(positive in flags)
    return features


def load_strategy_context(path: Path) -> dict[str, dict]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("Malformed strategy-context root")
        contexts = data.get("positions")
        if data.get("schema_version") != 1 or not isinstance(contexts, dict):
            raise ValueError("Unsupported strategy-context schema")
        allowed = {
            "TREND_FOLLOWING", "BREAKOUT", "PULLBACK_CONTINUATION",
            "MEAN_REVERSION", "MULTITIMEFRAME_MOMENTUM",
        }
        clean = {}
        for symbol, item in contexts.items():
            if (not isinstance(symbol, str) or not symbol.endswith("USDT")
                    or not isinstance(item, dict) or item.get("strategy_name") not in allowed
                    or item.get("direction") not in {"LONG", "SHORT"}
                    or not isinstance(item.get("features"), dict)):
                raise ValueError("Invalid strategy context record")
            record = {
                "strategy_name": item["strategy_name"],
                "direction": item["direction"],
                "features": _strategy_features_from_mapping(item["features"]),
            }
            if any(key in item for key in ("entry_price", "entry_quantity", "opened_at_ms")):
                entry_price = D(str(item.get("entry_price", "0")))
                entry_quantity = D(str(item.get("entry_quantity", "0")))
                opened_at_ms = int(item.get("opened_at_ms", 0))
                if (not entry_price.is_finite() or entry_price <= 0
                        or not entry_quantity.is_finite() or entry_quantity <= 0
                        or opened_at_ms <= 0):
                    raise ValueError("Invalid persisted strategy entry identity")
                record.update({
                    "entry_price": str(entry_price),
                    "entry_quantity": str(entry_quantity),
                    "opened_at_ms": opened_at_ms,
                })
            clean[symbol] = record
        return clean
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise ValueError("Demo strategy context is corrupt; refusing to trade") from exc


def _strategy_features_from_mapping(values: dict) -> dict[str, float]:
    expected = {
        "signal_score": (0.0, 100.0), "regime_confidence": (0.0, 1.0),
        "volume_ratio": (0.0, 5.0), "spread_bps": (0.0, 50.0),
        "atr_pct": (0.0, 5.0), "chart_alignment": (0.0, 3.0),
    }
    allowed_keys = set(expected) | {"regime_name", "direction"}
    if set(expected) - set(values) or set(values) - allowed_keys:
        raise ValueError("Invalid strategy feature keys")
    regime_name = str(values.get("regime_name", "UNKNOWN")).upper()
    direction = str(values.get("direction", "UNKNOWN")).upper()
    if direction not in {"LONG", "SHORT", "UNKNOWN"}:
        raise ValueError("Invalid strategy direction feature")
    if regime_name not in {"TREND_UP", "TREND_DOWN", "HIGH_VOLATILITY", "RANGE", "TRANSITION", "UNKNOWN"}:
        raise ValueError("Invalid strategy regime name")
    clean = {}
    if "regime_name" in values:
        clean["regime_name"] = regime_name
    if "direction" in values:
        clean["direction"] = direction
    for key, (low, high) in expected.items():
        number = float(values[key])
        if not __import__("math").isfinite(number) or not low <= number <= high:
            raise ValueError(f"Invalid strategy feature: {key}")
        clean[key] = number
    return clean


def persist_strategy_context(path: Path, contexts: dict[str, dict]) -> None:
    clean = {}
    for symbol, item in contexts.items():
        if (not isinstance(symbol, str) or not symbol.endswith("USDT")
                or not isinstance(item, dict)
                or item.get("strategy_name") not in {
                    "TREND_FOLLOWING", "BREAKOUT", "PULLBACK_CONTINUATION",
                    "MEAN_REVERSION", "MULTITIMEFRAME_MOMENTUM",
                }
                or item.get("direction") not in {"LONG", "SHORT"}):
            raise ValueError("Invalid strategy context state")
        record = {
            "strategy_name": item["strategy_name"], "direction": item["direction"],
            "features": _strategy_features_from_mapping(item["features"]),
        }
        if any(key in item for key in ("entry_price", "entry_quantity", "opened_at_ms")):
            entry_price = D(str(item.get("entry_price", "0")))
            entry_quantity = D(str(item.get("entry_quantity", "0")))
            opened_at_ms = int(item.get("opened_at_ms", 0))
            if (not entry_price.is_finite() or entry_price <= 0
                    or not entry_quantity.is_finite() or entry_quantity <= 0
                    or opened_at_ms <= 0):
                raise ValueError("Invalid strategy entry identity")
            record.update({
                "entry_price": str(entry_price),
                "entry_quantity": str(entry_quantity),
                "opened_at_ms": opened_at_ms,
            })
        clean[symbol] = record
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=path.name + ".", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump({"schema_version": 1, "positions": clean}, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, path)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def load_position_state(path: Path) -> tuple[dict[str, str], set[str]]:
    """Restore only positions explicitly recorded as opened by this bot."""
    if not path.exists():
        return {}, set()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("schema_version") != 1:
            raise ValueError("Unsupported position-state schema")
        owned, armed = data.get("owned_directions"), data.get("trailing_armed")
        if not isinstance(owned, dict) or not isinstance(armed, list):
            raise ValueError("Malformed position-state fields")
        for symbol, direction in owned.items():
            if (not isinstance(symbol, str) or not symbol.endswith("USDT")
                    or not symbol[:-4].isalnum() or direction not in {"LONG", "SHORT"}):
                raise ValueError("Invalid owned-position record")
        if any(not isinstance(symbol, str) for symbol in armed) or not set(armed).issubset(owned):
            raise ValueError("Invalid trailing-state record")
        return dict(owned), set(armed)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise ValueError("Demo position state is corrupt; refusing to manage or enter") from exc


def persist_position_state(path: Path, owned: dict[str, str], armed: set[str]) -> None:
    """Atomically persist bot ownership so trailing management survives restarts."""
    if not armed.issubset(owned.keys()):
        raise ValueError("Trailing state references an unowned position")
    for symbol, direction in owned.items():
        if (not symbol.endswith("USDT") or not symbol[:-4].isalnum()
                or direction not in {"LONG", "SHORT"}):
            raise ValueError("Invalid owned-position state")
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({"schema_version": 1, "owned_directions": dict(sorted(owned.items())),
                          "trailing_armed": sorted(armed)}, sort_keys=True)
    fd, temp_name = tempfile.mkstemp(prefix=path.name + ".", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, path)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def load_pending_entry_state(path: Path) -> dict[str, dict[str, str]]:
    """Load durable order intents used to reconcile ambiguous entry POSTs."""
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("schema_version") != 1:
            raise ValueError("Unsupported pending-entry schema")
        entries = data.get("pending_entries")
        if not isinstance(entries, dict):
            raise ValueError("Malformed pending-entry records")
        for symbol, record in entries.items():
            if (not isinstance(symbol, str) or not symbol.endswith("USDT")
                    or not symbol[:-4].isalnum() or not isinstance(record, dict)
                    or record.get("direction") not in {"LONG", "SHORT"}
                    or not isinstance(record.get("order_link_id"), str)
                    or not record["order_link_id"].startswith("beast-")):
                raise ValueError("Invalid pending-entry record")
            if "strategy_name" in record or "features" in record:
                if (record.get("strategy_name") not in {
                        "TREND_FOLLOWING", "BREAKOUT", "PULLBACK_CONTINUATION",
                        "MEAN_REVERSION", "MULTITIMEFRAME_MOMENTUM",
                    } or not isinstance(record.get("features"), dict)):
                    raise ValueError("Invalid pending-entry strategy context")
                _strategy_features_from_mapping(record["features"])
        return {key: dict(value) for key, value in entries.items()}
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise ValueError("Pending Demo entry state is corrupt; refusing new entries") from exc


def persist_pending_entry_state(path: Path, entries: dict[str, dict[str, str]]) -> None:
    """Atomically save each orderLinkId before submitting its exchange POST."""
    for symbol, record in entries.items():
        if (not isinstance(symbol, str) or not symbol.endswith("USDT")
                or not symbol[:-4].isalnum() or not isinstance(record, dict)
                or record.get("direction") not in {"LONG", "SHORT"}
                or not isinstance(record.get("order_link_id"), str)
                or not record["order_link_id"].startswith("beast-")):
            raise ValueError("Invalid pending-entry state")
        if "strategy_name" in record or "features" in record:
            if (record.get("strategy_name") not in {
                    "TREND_FOLLOWING", "BREAKOUT", "PULLBACK_CONTINUATION",
                    "MEAN_REVERSION", "MULTITIMEFRAME_MOMENTUM",
                } or not isinstance(record.get("features"), dict)):
                raise ValueError("Invalid pending-entry strategy context")
            _strategy_features_from_mapping(record["features"])
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({"schema_version": 1, "pending_entries": entries}, sort_keys=True)
    fd, temp_name = tempfile.mkstemp(prefix=path.name + ".", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, path)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)

# Explicit Demo-only limits. Never inherit the much looser PAPER profile.
# Conservative Demo defaults: these are risk ceilings, not targets to maximize.
DEMO_RISK_CONFIG = DemoRiskConfig(
    # Aggressive Demo profile: use the instrument's allowed leverage when
    # market quality qualifies, while keeping the planner's 0.25% loss budget.
    risk_per_trade=D("0.0025"),
    max_leverage=100,
    max_notional_equity_fraction=D("0.50"),
    max_margin_equity_fraction=D("0.20"),
    minimum_reward_risk=D("1.5"),
    minimum_score=75,
    max_open_positions=10,
    max_total_notional_equity_fraction=D("2.0"),
)
def audit_position_protection(positions: list[dict], protective_orders: list[dict]) -> list[str]:
    """Return fail-closed diagnostics for live positions lacking full MarkPrice TP/SL."""
    faults: list[str] = []
    active_statuses = {"UNTRIGGERED", "NEW"}
    for position in positions:
        symbol = str(position.get("symbol", ""))
        side = str(position.get("side", ""))
        try:
            size = D(str(position.get("size", "0")))
            entry = D(str(position.get("avgPrice", position.get("entryPrice", "0"))))
            position_idx = int(position.get("positionIdx", 0))
        except (ValueError, TypeError):
            faults.append(f"{symbol or 'UNKNOWN'}: invalid position fields")
            continue
        if (not symbol.endswith("USDT") or side not in {"Buy", "Sell"}
                or not size.is_finite() or size <= 0
                or not entry.is_finite() or entry <= 0):
            faults.append(f"{symbol or 'UNKNOWN'}: invalid live position")
            continue
        matching = []
        for order in protective_orders:
            if str(order.get("symbol", "")) != symbol:
                continue
            if str(order.get("side", "")) != ("Sell" if side == "Buy" else "Buy"):
                continue
            try:
                idx = int(order.get("positionIdx", -1))
            except (ValueError, TypeError):
                continue
            if idx == position_idx:
                matching.append(order)

        def valid_order(kind: str) -> bool:
            for order in matching:
                order_type = str(order.get("stopOrderType", order.get("orderType", ""))).lower()
                status = str(order.get("orderStatus", "")).upper()
                reduce_only = order.get("reduceOnly") is True or str(order.get("reduceOnly", "")).lower() == "true"
                close_on_trigger = order.get("closeOnTrigger") is True or str(order.get("closeOnTrigger", "")).lower() == "true"
                if kind.lower() not in order_type or status not in active_statuses:
                    continue
                if not reduce_only or not close_on_trigger or str(order.get("triggerBy", "")) != "MarkPrice":
                    continue
                try:
                    qty = D(str(order.get("qty", "0")))
                    trigger = D(str(order.get("triggerPrice", "0")))
                except (ValueError, TypeError):
                    continue
                if not qty.is_finite() or qty < size or not trigger.is_finite() or trigger <= 0:
                    continue
                if side == "Buy":
                    correct_level = trigger < entry if kind == "StopLoss" else trigger > entry
                else:
                    correct_level = trigger > entry if kind == "StopLoss" else trigger < entry
                if correct_level:
                    return True
            return False

        missing = [kind for kind in ("StopLoss", "TakeProfit") if not valid_order(kind)]
        if missing:
            faults.append(f"{symbol} {side} size={size}: missing/invalid " + " and ".join(missing))
    return faults


def manage_owned_demo_positions(
    private: BybitDemoExecutionClient,
    positions: list[dict],
    rows: tuple,
    instruments: dict,
    owned_directions: dict[str, str],
    trailing_armed: set[str],
) -> list[str]:
    """Arm exchange-native trailing protection only for positions opened by this run.

    Existing/manual positions are never modified. The original exchange-side
    StopLoss and TakeProfit remain attached; trailing protection activates only
    after a favorable move of 0.75 ATR and trails by 0.5 ATR.
    """
    faults: list[str] = []
    row_by_symbol = {row.symbol: row for row in rows}
    live_by_symbol = {str(row.get("symbol", "")): row for row in positions}
    for symbol, direction in list(owned_directions.items()):
        position = live_by_symbol.get(symbol)
        if position is None:
            owned_directions.pop(symbol, None)
            trailing_armed.discard(symbol)
            continue
        if direction not in {"LONG", "SHORT"}:
            faults.append(f"{symbol}: invalid owned direction; management skipped")
            continue
        expected_side = "Buy" if direction == "LONG" else "Sell"
        if str(position.get("side", "")) != expected_side:
            faults.append(f"{symbol}: live side differs from owned entry; management skipped")
            continue
        try:
            existing_trailing = D(str(position.get("trailingStop", "0")))
        except (ValueError, TypeError):
            faults.append(f"{symbol}: invalid exchange trailing-stop state")
            continue
        if existing_trailing.is_finite() and existing_trailing > 0:
            trailing_armed.add(symbol)
            continue
        if symbol in trailing_armed:
            continue
        row = row_by_symbol.get(symbol)
        instrument = instruments.get(symbol)
        if row is None or instrument is None or row.atr_pct is None:
            # No fresh ATR/price context: retain the original exchange SL/TP.
            continue
        try:
            entry = D(str(position.get("avgPrice", position.get("entryPrice", "0"))))
            mark_price = getattr(row, "mark_price", None)
            if mark_price is None:
                continue
            current = D(str(mark_price))
            atr_pct = D(str(row.atr_pct))
            position_idx = int(position.get("positionIdx", 0))
        except (ValueError, TypeError):
            faults.append(f"{symbol}: invalid position/market fields for trailing protection")
            continue
        if (not entry.is_finite() or entry <= 0 or not current.is_finite()
                or current <= 0 or not atr_pct.is_finite() or atr_pct <= 0
                or position_idx != 0):
            faults.append(f"{symbol}: unsafe trailing-stop inputs")
            continue
        atr_distance = max(entry * atr_pct / D("100"), instrument.tick_size)
        trailing_distance = max(atr_distance * D("0.5"), instrument.tick_size)
        activation = entry + atr_distance * D("0.75") if direction == "LONG" else entry - atr_distance * D("0.75")
        activated = current >= activation if direction == "LONG" else current <= activation
        if not activated:
            continue
        private.set_trailing_stop(
            symbol=symbol, position_idx=position_idx,
            trailing_distance=trailing_distance, active_price=None,
        )
        active_orders = private.get_active_protective_orders(symbol=symbol)
        protection_faults = audit_position_protection([position], active_orders)
        if protection_faults:
            faults.extend(protection_faults)
            faults.append(f"{symbol}: trailing stop request made; verify original SL/TP immediately")
            continue
        trailing_armed.add(symbol)
        print(
            f"TRAILING PROTECTION ARMED {symbol} {direction}: "
            f"activation={activation} distance={trailing_distance} (0.5 ATR; activation 0.75 ATR); "
            "active immediately after activation threshold; original MarkPrice SL/TP audit PASS"
        )
    return faults



def _fresh_profit_exit_reason(
    position: dict,
    *,
    fee_rate: Decimal,
    lock_record: dict[str, str] | None,
    reversal: bool,
) -> tuple[str | None, dict[str, str] | None, str | None]:
    """Revalidate an ordinary profit exit against the latest exchange position."""
    fresh_estimate = estimate_net_profit(
        position,
        taker_fee_rate=fee_rate,
        slippage_rate=DEFAULT_SLIPPAGE_RATE,
        min_net_profit_usdt=DEFAULT_MIN_NET_PROFIT_USDT,
    )
    if fresh_estimate is None:
        return None, lock_record, "invalid fresh PnL data; positive net cannot be verified"

    try:
        fresh_size = D(str(position.get("size", "0")))
        fresh_mark = D(str(
            position.get("markPrice") or position.get("mark_price") or "0"
        ))
        fresh_notional = fresh_size * fresh_mark
        if (
            not fresh_size.is_finite() or fresh_size <= 0
            or not fresh_mark.is_finite() or fresh_mark <= 0
            or not fresh_notional.is_finite() or fresh_notional <= 0
        ):
            raise ValueError("invalid fresh position notional")
        fresh_state, fresh_decision = evaluate_profit_lock(
            lock_record,
            current_net_profit=fresh_estimate.estimated_net_pnl,
            current_gross_profit=fresh_estimate.gross_unrealised_pnl,
            notional_usdt=fresh_notional,
            reversal_confirmed=reversal,
        )
    except (ValueError, ArithmeticError):
        return None, lock_record, "invalid fresh position notional; positive net cannot be verified"

    # A fresh, confirmed thesis reversal is allowed to cut a losing position.
    # Otherwise ordinary profit-taking still requires positive estimated net PnL.
    # Exchange-side SL/liquidation remain independent execution risks.
    if reversal:
        return "CONFIRMED_REVERSAL_EXIT", fresh_state, None
    if fresh_estimate.estimated_net_pnl <= D("0"):
        return None, fresh_state, (
            f"fresh_net={fresh_estimate.estimated_net_pnl:+.5f} USDT is not positive; "
            "ordinary profit close withheld"
        )
    return "POSITIVE_NET_PROFIT_EXIT", fresh_state, None

def _classify_profit_exit_reason(*, reversal_exit: bool, decision) -> str:
    """Keep verified exit-reason statistics aligned with the actual exit trigger."""
    if reversal_exit:
        return "CONFIRMED_REVERSAL_EXIT"
    if getattr(decision, "action", None) == "EXIT" and getattr(decision, "reason", None) == "PROFIT_RETRACEMENT":
        return "PROFIT_RETRACEMENT"
    return "POSITIVE_NET_PROFIT_EXIT"


def manage_fee_aware_profit_exits(
    private: BybitDemoExecutionClient,
    positions: list[dict],
    owned_directions: dict[str, str],
    trailing_armed: set[str],
    position_state_path: Path,
    *,
    dry_run: bool = False,
    profit_lock_state: dict[str, dict[str, str]] | None = None,
    profit_lock_state_path: Path = DEFAULT_PROFIT_LOCK_STATE,
    rows: tuple = (),
    strategy_context: dict[str, dict] | None = None,
    strategy_context_path: Path = DEFAULT_STRATEGY_CONTEXT,
) -> list[str]:
    """Track peak net PnL and close bot-owned positions on giveback or confirmed reversal."""
    faults: list[str] = []
    lock_state = profit_lock_state if profit_lock_state is not None else {}
    context_state = strategy_context if strategy_context is not None else {}
    row_by_symbol = {row.symbol: row for row in rows}
    live_keys = set()
    for position in list(positions):
        symbol = str(position.get("symbol", ""))
        direction = owned_directions.get(symbol)
        if direction not in {"LONG", "SHORT"}:
            continue
        expected_side = "Buy" if direction == "LONG" else "Sell"
        if str(position.get("side", "")) != expected_side:
            faults.append(f"{symbol}: side differs from owned direction; profit exit skipped")
            continue
        key = f"{symbol}:{direction}"
        live_keys.add(key)
        # A close order already accepted by Bybit remains a hard per-position
        # lock until its exact closed-PnL record is reconciled. Never submit a
        # second market close merely because the follow-up position read failed.
        try:
            pending_for_position = [
                item for item in load_pending_closes(DEFAULT_PENDING_CLOSES)
                if item["symbol"] == symbol and item["direction"] == direction
            ]
        except (OSError, ValueError, RuntimeError, TypeError) as exc:
            faults.append(f"{symbol}: pending close journal unavailable; close blocked: {exc}")
            continue
        if pending_for_position:
            print(
                f"CLOSE PENDING {symbol}: existing orderId="
                f"{pending_for_position[0]['order_id']}; duplicate close blocked pending reconciliation."
            )
            continue
        fee_lookup = getattr(private, "get_taker_fee_rate", None)
        try:
            fee_rate = fee_lookup(symbol) if callable(fee_lookup) else FALLBACK_TAKER_FEE_RATE
            source_lookup = getattr(private, "get_taker_fee_rate_source", None)
            fee_source = (
                source_lookup(symbol) if callable(source_lookup)
                else "standard taker fallback; exchange fee source unavailable"
            )
        except (OSError, ValueError, RuntimeError, ArithmeticError):
            fee_rate = FALLBACK_TAKER_FEE_RATE
            fee_source = "standard taker fallback; exchange fee lookup failed"
        estimate = estimate_net_profit(
            position, taker_fee_rate=fee_rate,
            slippage_rate=DEFAULT_SLIPPAGE_RATE,
            min_net_profit_usdt=DEFAULT_MIN_NET_PROFIT_USDT,
        )
        if estimate is None:
            print(f"PROFIT LOCK {symbol}: skipped; live PnL/price fields are incomplete or invalid.")
            continue
        try:
            size = D(str(position.get("size", "0")))
            mark = D(str(position.get("markPrice") or position.get("mark_price") or "0"))
            notional = size * mark
            if (not size.is_finite() or size <= 0 or not mark.is_finite()
                    or mark <= 0 or not notional.is_finite() or notional <= 0):
                raise ValueError("invalid live position notional")
            reversal = _confirmed_position_reversal(row_by_symbol.get(symbol), direction)
            updated, decision = evaluate_profit_lock(
                lock_state.get(key),
                current_net_profit=estimate.estimated_net_pnl,
                current_gross_profit=estimate.gross_unrealised_pnl,
                notional_usdt=notional,
                reversal_confirmed=reversal,
            )
        except (ValueError, ArithmeticError) as exc:
            faults.append(f"{symbol}: profit-lock calculation rejected unsafe inputs: {exc}")
            continue
        lock_state[key] = updated
        print(
            f"NET CHECK {symbol} gross={estimate.gross_unrealised_pnl:+.5f} "
            f"entry_fee~{estimate.estimated_entry_fee:.5f} "
            f"exit_fee~{estimate.estimated_exit_fee:.5f} "
            f"slippage~{estimate.slippage_reserve:.5f} "
            f"net~{estimate.estimated_net_pnl:+.5f} USDT "
            f"notional={notional:.5f} fee_source={fee_source}"
        )
        print(
            f"PROFIT PEAKS {symbol}: gross_peak={getattr(decision, 'peak_gross_profit', estimate.gross_unrealised_pnl):+.5f} "
            f"gross_now={getattr(decision, 'current_gross_profit', estimate.gross_unrealised_pnl):+.5f} "
            f"gross_floor={getattr(decision, 'gross_exit_floor', D('0')):.5f}; "
            f"net_peak={decision.peak_net_profit:+.5f} "
            f"net_now={decision.current_net_profit:+.5f} "
            f"net_floor={decision.exit_floor:.5f} armed={decision.armed}"
        )
        if decision.reason == "PROFIT_LOCK_ARMED":
            print(f"PROFIT LOCK ARMED {symbol}: activation reached; tracking net-profit peak.")
        reversal_exit = reversal and decision.action == "EXIT"
        fixed_target_exit = estimate.estimated_net_pnl > D("0")
        exit_reason = _classify_profit_exit_reason(
            reversal_exit=reversal_exit, decision=decision,
        )
        if not (reversal_exit or fixed_target_exit):
            print(
                f"PROFIT EXIT HOLD {symbol}: estimated_net={estimate.estimated_net_pnl:+.5f} USDT "
                f"is not positive after estimated entry fee, exit fee and slippage; "
                f"gross={estimate.gross_unrealised_pnl:+.5f} "
                f"entry_fee={estimate.estimated_entry_fee:.5f} "
                f"exit_fee={estimate.estimated_exit_fee:.5f} "
                f"slippage_reserve={estimate.slippage_reserve:.5f}; "
                f"profit_lock_reason={decision.reason}. "
                "No confirmed thesis reversal is active. Exchange-side protective "
                "stop-loss remains active. No bot market close submitted."
            )
            continue
        print(f"{exit_reason} {symbol}: current_net={decision.current_net_profit:+.5f} "
              f"peak_net={decision.peak_net_profit:+.5f} floor={decision.exit_floor:.5f}.")
        if dry_run:
            print(f"PLAN-ONLY {exit_reason} {symbol}: would submit reduce-only market close; no order sent.")
            continue
        try:
            # Refresh immediately before the reduce-only POST; never close from a stale scan snapshot.
            position_idx = int(position.get("positionIdx", 0))
            fresh_positions = private.get_positions(symbol)
            matching = [
                item for item in fresh_positions
                if str(item.get("symbol", "")) == symbol
                and str(item.get("side", "")) == expected_side
                and int(item.get("positionIdx", 0)) == position_idx
            ]
            if len(matching) > 1:
                raise ValueError("multiple live records match one symbol/side/positionIdx")
            if not matching:
                print(f"CLOSE RECONCILE {symbol}: matching position already flat; no close order sent.")
                owned_directions.pop(symbol, None)
                trailing_armed.discard(symbol)
                lock_state.pop(key, None)
                persist_position_state(position_state_path, owned_directions, trailing_armed)
                persist_profit_lock_state(profit_lock_state_path, lock_state)
                continue
            fresh_position = matching[0]
            fresh_exit_reason, fresh_lock_state, block_reason = _fresh_profit_exit_reason(
                fresh_position,
                fee_rate=fee_rate,
                lock_record=lock_state.get(key),
                reversal=reversal,
            )
            if fresh_lock_state is not None:
                lock_state[key] = fresh_lock_state
                persist_profit_lock_state(profit_lock_state_path, lock_state)
            if fresh_exit_reason is None:
                print(f"CLOSE CANCELLED {symbol}: {block_reason}.")
                continue
            exit_reason = fresh_exit_reason
            response = private.close_position_market(fresh_position)
            order_id = str(response.get("orderId", ""))
            if not order_id:
                # The POST may have reached Bybit even when its response omitted
                # the identifier. Persist a non-reconcilable sentinel lock so
                # the runner cannot blindly submit another close next cycle.
                unresolved_id = f"UNRESOLVED-{symbol}-{position_idx}"
                context = context_state.get(symbol, {})
                queue_pending_close(
                    DEFAULT_PENDING_CLOSES, order_id=unresolved_id, symbol=symbol,
                    direction=direction, exit_reason="UNRESOLVED_CLOSE_SUBMISSION",
                    strategy_name=context.get("strategy_name"), features=context.get("features"),
                )
                raise ValueError(
                    "Bybit close response omitted orderId; position is locked for manual reconciliation"
                )
            print(f"CLOSE SUBMITTED {symbol}: reduce-only market orderId={order_id}.")
            # Persist the accepted exchange identity before any further network
            # request. If get_positions() fails or the process restarts, the
            # next cycle sees this lock and cannot blindly resubmit the close.
            context = context_state.get(symbol, {})
            queue_pending_close(
                DEFAULT_PENDING_CLOSES, order_id=order_id, symbol=symbol,
                direction=direction, exit_reason=exit_reason,
                strategy_name=context.get("strategy_name"), features=context.get("features"),
            )
            remaining = private.get_positions(symbol)
            matching_remaining = [
                item for item in remaining
                if str(item.get("symbol", "")) == symbol
                and str(item.get("side", "")) == expected_side
                and int(item.get("positionIdx", 0)) == position_idx
            ]
        except (OSError, ValueError, RuntimeError, TypeError) as exc:
            faults.append(f"{symbol}: close/verification uncertain (no blind retry): {exc}")
            continue
        if matching_remaining:
            print(f"CLOSE PARTIAL {symbol}: remaining_size={matching_remaining[0].get('size', '?')}; "
                  "exchange-side protection retained; no automatic retry.")
            continue
        # The exact order identity was durably queued immediately after POST,
        # before the position verification request above.
        owned_directions.pop(symbol, None)
        trailing_armed.discard(symbol)
        lock_state.pop(key, None)
        context_state.pop(symbol, None)
        persist_position_state(position_state_path, owned_directions, trailing_armed)
        persist_profit_lock_state(profit_lock_state_path, lock_state)
        persist_strategy_context(strategy_context_path, context_state)
        try:
            reconcile_pending_learning_outcomes(private)
            print(f"CLOSE VERIFIED {symbol}: reduce-only close confirmed; learning reconciliation queued.")
        except (OSError, ValueError, RuntimeError, TypeError) as exc:
            faults.append(f"{symbol}: close verified but learning reconciliation is pending: {exc}")
            print(f"LEARNING RECONCILIATION PENDING {symbol}: {exc}")
    # Discard peak records only after the exchange confirms the position is no longer live.
    for key in list(lock_state):
        if key not in live_keys and key.split(":", 1)[0] not in owned_directions:
            lock_state.pop(key, None)
    persist_profit_lock_state(profit_lock_state_path, lock_state)
    return faults



def load_profit_lock_state(path: Path) -> dict[str, dict[str, str]]:
    """Restore peak net PnL per bot-owned symbol and direction."""
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("schema_version") != 1:
            raise ValueError("Unsupported profit-lock schema")
        records = data.get("positions")
        if not isinstance(records, dict):
            raise ValueError("Malformed profit-lock records")
        clean = {}
        for key, record in records.items():
            if (not isinstance(key, str) or ":" not in key
                    or not isinstance(record, dict)
                    or record.get("armed") not in {"true", "false"}):
                raise ValueError("Invalid profit-lock record")
            symbol, direction = key.rsplit(":", 1)
            if (not symbol.endswith("USDT") or not symbol[:-4].isalnum()
                    or direction not in {"LONG", "SHORT"}):
                raise ValueError("Invalid profit-lock position key")
            peak = D(str(record.get("peak_net_profit")))
            gross_peak = D(str(record.get("peak_gross_profit", "0")))
            if (not peak.is_finite() or peak < 0
                    or not gross_peak.is_finite() or gross_peak < 0):
                raise ValueError("Invalid profit-lock peak")
            clean[key] = {
                "peak_net_profit": str(peak),
                "peak_gross_profit": str(gross_peak),
                "armed": record["armed"],
            }
        return clean
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise ValueError("Demo profit-lock state is corrupt; refusing position management") from exc


def persist_profit_lock_state(path: Path, records: dict[str, dict[str, str]]) -> None:
    """Atomically persist net-profit peaks so a runner restart cannot forget them."""
    for key, record in records.items():
        if (not isinstance(key, str) or ":" not in key
                or not isinstance(record, dict)
                or record.get("armed") not in {"true", "false"}):
            raise ValueError("Invalid profit-lock state")
        symbol, direction = key.rsplit(":", 1)
        peak = D(str(record.get("peak_net_profit")))
        gross_peak = D(str(record.get("peak_gross_profit", "0")))
        if (not symbol.endswith("USDT") or not symbol[:-4].isalnum()
                or direction not in {"LONG", "SHORT"}
                or not peak.is_finite() or peak < 0
                or not gross_peak.is_finite() or gross_peak < 0):
            raise ValueError("Invalid profit-lock state")
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({"schema_version": 1, "positions": records}, sort_keys=True)
    fd, temp_name = tempfile.mkstemp(prefix=path.name + ".", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, path)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def _confirmed_position_reversal(row, direction: str) -> bool:
    """Require a qualified opposite playbook and multi-timeframe confirmation."""
    confirmed, reason = confirmed_strategy_reversal(row, direction)
    if confirmed:
        print(f"POSITION THESIS INVALIDATED {getattr(row, 'symbol', 'UNKNOWN')}: {reason}")
    return confirmed


def run_position_management_cycle(
    public: BybitPublicClient,
    private: BybitDemoExecutionClient,
    owned_directions: dict[str, str],
    trailing_armed: set[str],
    position_state_path: Path,
    profit_lock_state: dict[str, dict[str, str]],
    profit_lock_state_path: Path,
    *,
    enable_orders: bool,
    strategy_context: dict[str, dict] | None = None,
    strategy_context_path: Path = DEFAULT_STRATEGY_CONTEXT,
) -> None:
    """Refresh positions and four-timeframe reversal evidence between entry scans."""
    context_state = strategy_context if strategy_context is not None else {}
    positions = private.get_positions()
    active_protective = private.get_active_protective_orders()
    protection_faults = audit_position_protection(positions, active_protective)

    # An unrelated/manual position must never prevent the bot from managing
    # its own independently protected positions. Keep the global entry gate
    # strict in run_cycle(), but scope this fast management gate to bot-owned
    # symbols so a manual position cannot freeze a bot-owned profit/risk exit.
    owned_protection_faults = [
        fault for fault in protection_faults
        if fault.split(" ", 1)[0] in owned_directions
    ]
    unowned_protection_faults = [
        fault for fault in protection_faults
        if fault.split(" ", 1)[0] not in owned_directions
    ]
    for fault in unowned_protection_faults:
        print(f"UNOWNED POSITION PROTECTION WARNING: {fault}")
    for fault in owned_protection_faults:
        symbol = fault.split(" ", 1)[0]
        owned_direction = owned_directions.get(symbol)
        expected_side = "Buy" if owned_direction == "LONG" else "Sell"
        matching = [
            position for position in positions
            if str(position.get("symbol", "")) == symbol
            and str(position.get("side", "")) == expected_side
            and D(str(position.get("size", "0"))).is_finite()
            and D(str(position.get("size", "0"))) > 0
        ]
        context = context_state.get(symbol, {})
        try:
            if len(matching) != 1:
                raise ValueError("live position ownership is ambiguous")
            position = matching[0]
            stop_loss = D(str(context.get("stop_loss", "0")))
            take_profit = D(str(context.get("take_profit", "0")))
            entry_price = D(str(position.get("avgPrice") or position.get("entryPrice") or "0"))
            private.set_position_protection(
                symbol=symbol, side=expected_side,
                position_idx=int(position.get("positionIdx", 0)),
                stop_loss=stop_loss, take_profit=take_profit,
                entry_price=entry_price,
            )
            refreshed_orders = private.get_active_protective_orders(symbol=symbol)
            remaining = audit_position_protection([position], refreshed_orders)
            if remaining:
                raise RuntimeError("; ".join(remaining))
            print(f"BOT-OWNED PROTECTION REPAIRED {symbol}: MarkPrice SL/TP re-audit PASS.")
        except (OSError, ValueError, RuntimeError, TypeError, ArithmeticError) as exc:
            print(f"BOT-OWNED PROTECTION REPAIR FAILED {symbol}: {exc}; entries and managed exits remain blocked.")
            return

    # Reconcile bot ownership against the exchange on every position tick. This
    # is essential during shutdown draining: exchange-side SL/TP may flatten a
    # position between scans, and stale ownership must not keep the process alive.
    live_symbols = {str(item.get("symbol", "")) for item in positions
                    if D(str(item.get("size", "0"))).is_finite()
                    and D(str(item.get("size", "0"))) > 0}
    changed = False
    for symbol in list(owned_directions):
        if symbol not in live_symbols:
            direction = owned_directions.pop(symbol)
            trailing_armed.discard(symbol)
            profit_lock_state.pop(f"{symbol}:{direction}", None)
            changed = True
            print(f"OWNED POSITION RECONCILED FLAT {symbol}: exchange reports no live size.")
    if changed:
        persist_position_state(position_state_path, owned_directions, trailing_armed)
        persist_profit_lock_state(profit_lock_state_path, profit_lock_state)
    learned_flat = reconcile_flat_strategy_context(private, context_state, live_symbols)
    if learned_flat:
        print(f"ONLINE LEARNING: reconciled {learned_flat} exchange-native closed-PnL records.")
        persist_strategy_context(strategy_context_path, context_state)
    unowned = [
        item for item in positions
        if str(item.get("symbol", "")) not in owned_directions
    ]
    for item in unowned:
        symbol = str(item.get("symbol", "UNKNOWN"))
        side = str(item.get("side", "UNKNOWN"))
        size = str(item.get("size", "?"))
        mark = str(item.get("markPrice", "?"))
        entry = str(item.get("avgPrice", item.get("entryPrice", "?")))
        gross = str(item.get("unrealisedPnl", item.get("unrealizedPnl", "?")))
        print(
            f"UNOWNED POSITION NOT MANAGED {symbol}: side={side} size={size} "
            f"entry={entry} mark={mark} exchange_unrealised_pnl={gross}; "
            "bot will not close a position it cannot prove it opened."
        )
    if not owned_directions:
        print("POSITION MANAGEMENT: no bot-owned live positions to manage.")
        return
    # Fetch fresh candles only for bot-owned symbols plus one liquid reference symbol.
    # limit=1 prevents a full 40-symbol scan on every position-management tick.
    rows = scan_bybit(public, limit=1, watch_symbols=set(owned_directions))
    faults = manage_fee_aware_profit_exits(
        private, positions, owned_directions, trailing_armed,
        position_state_path, dry_run=not enable_orders,
        profit_lock_state=profit_lock_state,
        profit_lock_state_path=profit_lock_state_path,
        rows=rows,
        strategy_context=context_state,
        strategy_context_path=strategy_context_path,
    )
    if faults:
        print("FAST POSITION CHECK FAULT: " + " | ".join(faults))
    else:
        print(f"FAST POSITION CHECK: refreshed {len(positions)} exchange positions; "
              f"fresh reversal evidence for {len(rows)} symbols; net-profit peaks updated.")


class DemoRiskLedger:
    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.data = self._load()
        self.session_start_equity: Decimal | None = None

    def _load(self):
        today = datetime.now(timezone.utc).date().isoformat()
        if not self.path.exists():
            return {"schema_version": 2, "equity_currency": "USDT",
                    "utc_date": today, "day_start_equity": None,
                    "peak_equity": None, "daily_baseline_verified": True}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            peak = D(str(data["peak_equity"]))
            if not peak.is_finite() or peak <= 0:
                raise ValueError("Invalid peak equity in Demo risk state")
            version = int(data.get("schema_version", 1))
            if version >= 2 and data.get("equity_currency") != "USDT":
                raise ValueError("Demo risk state equity currency is not USDT")
            same_utc_day = data.get("utc_date") == today
            legacy_peak_unverified = bool(
                data.get("legacy_peak_equity_usd") is not None
                and data.get("migration_note")
                and not data.get("daily_baseline_verified", False)
            )
            if version < 2 or legacy_peak_unverified:
                # Legacy state never proved the denomination of its peak.
                # Start drawdown tracking from live USDT equity instead.
                peak = None
            if same_utc_day and data.get("day_start_equity") is not None:
                start = D(str(data["day_start_equity"]))
                if not start.is_finite() or start <= 0:
                    raise ValueError("Invalid daily equity baseline in Demo risk state")
                if version >= 2 and peak is not None and peak < start:
                    raise ValueError("Invalid daily equity baseline in Demo risk state")
            else:
                start = None

            # Older state files did not record the currency of the daily
            # baseline. Since daily stopping is removed, retain it only when
            # its USDT denomination is already verified; otherwise start fresh.
            baseline_verified = bool(
                data.get(
                    "daily_baseline_verified",
                    version >= 2 and not data.get("migration_note"),
                )
            )
            if not baseline_verified:
                # Daily loss stopping is disabled. Do not reuse an unverified
                # legacy daily baseline as either a loss metric or drawdown peak.
                start = None
                peak = None
            if start is None and not same_utc_day:
                baseline_verified = True
            return {
                "schema_version": version,
                "equity_currency": data.get("equity_currency"),
                "utc_date": today,
                "day_start_equity": str(start) if start is not None else None,
                "peak_equity": str(peak) if peak is not None else None,
                "daily_baseline_verified": baseline_verified,
                **({"legacy_peak_equity_usd": data["legacy_peak_equity_usd"]}
                   if "legacy_peak_equity_usd" in data else {}),
                **({"migration_note": data["migration_note"]}
                   if "migration_note" in data else {}),
                **({"legacy_day_start_equity_unverified": str(start)}
                   if start is not None and not baseline_verified else {}),
            }
        except (OSError, ValueError, TypeError, KeyError) as exc:
            raise ValueError("Demo risk state is corrupt; refusing trading") from exc

    def _persist(self) -> None:
        payload = json.dumps(self.data, sort_keys=True)
        fd, temp_name = tempfile.mkstemp(prefix=self.path.name + ".", dir=str(self.path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp_name, self.path)
        finally:
            if os.path.exists(temp_name):
                os.unlink(temp_name)

    def update(
        self, equity: Decimal, *, account_equity_usd: Decimal | None = None
    ) -> tuple[Decimal, Decimal]:
        if not equity.is_finite() or equity <= 0:
            raise ValueError("Invalid Demo USDT equity; refusing execution")

        start = D(self.data["day_start_equity"]) if self.data["day_start_equity"] else equity
        peak = max(D(self.data["peak_equity"]), equity) if self.data["peak_equity"] else equity
        self.data.update(
            schema_version=2, equity_currency="USDT",
            daily_baseline_verified=True,
            day_start_equity=str(start), peak_equity=str(peak),
        )
        self._persist()
        if self.session_start_equity is None:
            self.session_start_equity = equity
        daily_loss = max(D("0"), (start - equity) / start * D("100"))
        drawdown = max(D("0"), (peak - equity) / peak * D("100"))
        return daily_loss, drawdown



def remaining_demo_order_budget(max_demo_orders: int, submitted_attempts: int) -> int | None:
    """Return remaining entry budget; zero configured attempts means unlimited."""
    if not 0 <= max_demo_orders <= 10:
        raise ValueError("max_demo_orders must be between 0 and 10 (0 means unlimited)")
    if submitted_attempts < 0:
        raise ValueError("submitted_attempts cannot be negative")
    return None if max_demo_orders == 0 else max(0, max_demo_orders - submitted_attempts)



def _aggregate_closed_pnl_orders(rows: list[dict]) -> list[dict]:
    """Aggregate Bybit closed-PnL fragments once per close order ID.

    Bybit history can contain multiple rows for one closing order. Exact
    duplicate rows are ignored; quantities and PnL are summed, while entry
    and exit prices are quantity-weighted. Invalid fragments are never used.
    """
    grouped: dict[str, dict] = {}
    seen_fragments: set[tuple[str, ...]] = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            order_id = str(row.get("orderId", "")).strip()
            quantity = D(str(row.get("closedSize", "0")))
            entry = D(str(row.get("avgEntryPrice", "0")))
            exit_price = D(str(row.get("avgExitPrice", "0")))
            pnl = D(str(row.get("closedPnl", "")))
            timestamp = int(row.get("updatedTime") or row.get("createdTime") or 0)
        except (ValueError, TypeError, ArithmeticError):
            continue
        if (not order_id or not all(value.is_finite() for value in
                (quantity, entry, exit_price, pnl))
                or quantity <= 0 or entry <= 0 or exit_price <= 0 or timestamp <= 0):
            continue
        fingerprint = (
            order_id, str(quantity), str(entry), str(exit_price),
            str(pnl), str(timestamp),
        )
        if fingerprint in seen_fragments:
            continue
        seen_fragments.add(fingerprint)
        item = grouped.setdefault(order_id, {
            "order_id": order_id, "quantity": D("0"),
            "entry_value": D("0"), "exit_value": D("0"),
            "closed_pnl": D("0"), "updated_time": 0,
        })
        item["quantity"] += quantity
        item["entry_value"] += quantity * entry
        item["exit_value"] += quantity * exit_price
        item["closed_pnl"] += pnl
        item["updated_time"] = max(item["updated_time"], timestamp)

    result = []
    for item in grouped.values():
        quantity = item["quantity"]
        if quantity <= 0:
            continue
        result.append({
            "order_id": item["order_id"],
            "quantity": quantity,
            "entry_price": item["entry_value"] / quantity,
            "exit_price": item["exit_value"] / quantity,
            "closed_pnl": item["closed_pnl"],
            "updated_time": item["updated_time"],
        })
    return sorted(result, key=lambda item: (item["updated_time"], item["order_id"]))


def reconcile_pending_learning_outcomes(private: BybitDemoExecutionClient) -> int:
    """Retry delayed Bybit closed-PnL history by exact close order ID."""
    pending = load_pending_closes(DEFAULT_PENDING_CLOSES)
    history_reader = getattr(private, "get_closed_pnl_history", None)
    if not callable(history_reader):
        if pending:
            print(
                "ONLINE LEARNING PENDING: private client does not expose "
                "closed-PnL history; queued outcomes are retained."
            )
        return len(pending)
    for item in list(pending):
        try:
            history = history_reader(symbol=item["symbol"], limit=50)
        except (AttributeError, OSError, ValueError, RuntimeError, TypeError) as exc:
            print(
                f"ONLINE LEARNING PENDING {item['symbol']}: "
                f"closed-PnL history unavailable: {exc}"
            )
            continue
        matching_rows = [
            row for row in history
            if isinstance(row, dict) and str(row.get("orderId", "")) == item["order_id"]
        ]
        aggregates = _aggregate_closed_pnl_orders(matching_rows)
        if not aggregates:
            continue
        outcome = aggregates[0]
        result = record_verified_outcome(
            DEFAULT_LEARNING_STATE,
            symbol=item["symbol"], direction=item["direction"],
            quantity=str(outcome["quantity"]), entry_price=str(outcome["entry_price"]),
            exit_price=str(outcome["exit_price"]), updated_time=str(outcome["updated_time"]),
            closed_pnl=str(outcome["closed_pnl"]), exit_reason=item["exit_reason"],
            close_order_id=item["order_id"],
        )
        model_result = None
        if item.get("strategy_name") and item.get("features"):
            entry_notional = outcome["quantity"] * outcome["entry_price"]
            # The pending journal's top-level direction is authoritative.
            # Older valid journal rows may have features without direction;
            # always enrich them before writing the directional model buckets.
            strategy_features = dict(item["features"])
            strategy_features["direction"] = item["direction"]
            model_result = record_verified_strategy_outcome(
                DEFAULT_STRATEGY_MODEL,
                trade_id=verified_trade_id(item["order_id"], item["symbol"]),
                strategy_name=item["strategy_name"],
                features=strategy_features,
                closed_pnl=str(outcome["closed_pnl"]),
                entry_notional=str(entry_notional),
            )
        remove_pending_close(DEFAULT_PENDING_CLOSES, item["order_id"])
        print(
            f"LEARNING OUTCOME {item['symbol']} {item['direction']}: "
            f"recorded={result['recorded']} duplicate={result['duplicate']} "
            f"net_closed_pnl={result['net_closed_pnl']} "
            f"consecutive_losses={result['consecutive_losses']} "
            f"strategy_model={model_result if model_result is not None else 'NO_STRATEGY_CONTEXT'} "
            f"close_order_id={item['order_id']}"
        )
    return len(load_pending_closes(DEFAULT_PENDING_CLOSES))


def reconcile_flat_strategy_context(
    private: BybitDemoExecutionClient,
    contexts: dict[str, dict],
    live_symbols: set[str],
    *,
    learning_path: Path = DEFAULT_LEARNING_STATE,
    model_path: Path = DEFAULT_STRATEGY_MODEL,
) -> int:
    """Learn from exchange-native TP/SL closes after the position is confirmed flat.

    Match by symbol, opposite closing side, entry price, and entry timestamp.
    Require exchange-reported closed size to cover the saved entry size;
    ambiguous or incomplete history is retained for a later retry.
    """
    learned = 0
    for symbol, context in list(contexts.items()):
        if symbol in live_symbols:
            continue
        required = ("entry_price", "entry_quantity", "opened_at_ms")
        if any(key not in context for key in required):
            continue
        entry_price = D(str(context["entry_price"]))
        entry_quantity = D(str(context["entry_quantity"]))
        opened_at = int(context["opened_at_ms"])
        if (not entry_price.is_finite() or entry_price <= 0
                or not entry_quantity.is_finite() or entry_quantity <= 0
                or opened_at <= 0):
            raise ValueError(f"Invalid saved entry identity for {symbol}")
        expected_close_side = "Sell" if context["direction"] == "LONG" else "Buy"
        try:
            history = private.get_closed_pnl_history(symbol=symbol, limit=50)
        except (AttributeError, OSError, ValueError, RuntimeError, TypeError) as exc:
            print(f"ONLINE LEARNING PENDING {symbol}: closed-PnL history unavailable: {exc}")
            continue
        matching_rows = []
        tolerance = max(entry_price * D("0.000001"), D("0.00000001"))
        for row in history:
            if not isinstance(row, dict) or str(row.get("side", "")) != expected_close_side:
                continue
            try:
                timestamp = int(row.get("updatedTime") or row.get("createdTime") or 0)
                row_entry = D(str(row.get("avgEntryPrice", "0")))
            except (ValueError, TypeError, ArithmeticError):
                continue
            if (timestamp < opened_at or not row_entry.is_finite()
                    or row_entry <= 0 or abs(row_entry - entry_price) > tolerance):
                continue
            matching_rows.append(row)
        unique = _aggregate_closed_pnl_orders(matching_rows)
        if not unique:
            continue
        total_closed = sum((item["quantity"] for item in unique), D("0"))
        if total_closed < entry_quantity - max(entry_quantity * D("0.005"), D("0.00000001")):
            continue
        try:
            for item in unique:
                record_verified_outcome(
                    learning_path, symbol=symbol, direction=context["direction"],
                    quantity=str(item["quantity"]), entry_price=str(item["entry_price"]),
                    exit_price=str(item["exit_price"]), updated_time=str(item["updated_time"]),
                    closed_pnl=str(item["closed_pnl"]),
                    exit_reason="EXCHANGE_REPORTED_PROTECTIVE_OR_EXTERNAL_CLOSE",
                    close_order_id=item["order_id"],
                )
                record_verified_strategy_outcome(
                    model_path,
                    trade_id=verified_trade_id(item["order_id"], symbol),
                    strategy_name=context["strategy_name"],
                    features=dict(context["features"], direction=context["direction"]),
                    closed_pnl=str(item["closed_pnl"]),
                    entry_notional=str(item["quantity"] * item["entry_price"]),
                )
                learned += 1
        except (OSError, ValueError, RuntimeError, TypeError, ArithmeticError) as exc:
            print(f"ONLINE LEARNING PENDING {symbol}: outcome persistence failed: {exc}")
            continue
        contexts.pop(symbol, None)
    return learned


def run_cycle(public: BybitPublicClient, private: BybitDemoExecutionClient,
              ledger: DemoRiskLedger, *, enable_orders: bool,
              max_new_orders: int | None = None,
              max_demo_notional_usdt: Decimal = D("100"),
              blocked_symbols: set[str] | None = None,
              owned_directions: dict[str, str] | None = None,
              trailing_armed: set[str] | None = None,
              position_state_path: Path = DEFAULT_POSITION_STATE,
              pending_entries: dict[str, dict[str, str]] | None = None,
              pending_entry_state_path: Path = DEFAULT_PENDING_ENTRY_STATE,
              profit_lock_state: dict[str, dict[str, str]] | None = None,
              profit_lock_state_path: Path = DEFAULT_PROFIT_LOCK_STATE,
              strategy_context: dict[str, dict] | None = None,
              strategy_context_path: Path = DEFAULT_STRATEGY_CONTEXT) -> int:
    if (not max_demo_notional_usdt.is_finite()
            or max_demo_notional_usdt <= D("0")
            or max_demo_notional_usdt > D("1000")):
        raise ValueError("max_demo_notional_usdt must be greater than 0 and at most 1000 USDT")
    instruments = {item.symbol: item for item in public.get_instruments()}
    owned_directions = owned_directions if owned_directions is not None else {}
    trailing_armed = trailing_armed if trailing_armed is not None else set()
    pending_entries = pending_entries if pending_entries is not None else {}
    profit_lock_state = profit_lock_state if profit_lock_state is not None else {}
    strategy_context = strategy_context if strategy_context is not None else {}
    scan_diagnostics: dict[str, int] = {}
    rows = scan_bybit(
        public, limit=40,
        watch_symbols=(set(owned_directions) | set(pending_entries)
                       | pending_shadow_symbols(DEFAULT_SHADOW_STATE)),
        diagnostics=scan_diagnostics,
    )
    for market_row in rows:
        try:
            shadow_result = resolve_shadow_candidates(
                DEFAULT_SHADOW_STATE, symbol=market_row.symbol,
                candles=market_row.candles_1m, now_ms=int(time.time() * 1000),
            )
            if shadow_result["resolved"]:
                print(f"SHADOW LEARNING {market_row.symbol}: "
                      f"resolved={shadow_result['resolved']} pending={shadow_result['pending']}")
        except (OSError, ValueError, TypeError, ArithmeticError) as exc:
            print(f"SHADOW LEARNING ERROR {market_row.symbol}: {exc}; "
                  "verified Demo journal remains separate.")
    try:
        optimization = optimize_shadow_strategies()
        if optimization["updated"]:
            print("AUTONOMOUS STRATEGY OPTIMIZER: walk-forward profile updated.")
            for item in optimization["strategies"]:
                print(
                    f"AUTO-OPTIMIZED {item['strategy']}: "
                    f"train={item['training_samples']} holdout={item['holdout_samples']} "
                    f"win_rate={item['holdout_win_rate_pct']:.2f}% "
                    f"avg_net={item['holdout_average_net_return_pct']:.4f}% "
                    f"PF={item['holdout_profit_factor']} "
                    f"Brier={item['holdout_brier_score']:.4f} "
                    f"ranking_adjustment={item['ranking_adjustment']:+d}"
                )
    except (OSError, ValueError, TypeError, ArithmeticError) as exc:
        print(f"AUTONOMOUS OPTIMIZER ERROR: {exc}; existing strategy profile is retained.")

    try:
        discovery = discover_strategies()
        if discovery["updated"]:
            print("AUTONOMOUS STRATEGY DISCOVERY: new parameterized playbook variants validated.")
            for item in discovery["families"]:
                print(
                    f"DISCOVERED {item['variant_id']}: train={item['training_samples']} "
                    f"holdout={item['holdout_samples']} "
                    f"avg_net={item['holdout_average_net_return_pct']:.4f}% "
                    f"PF={item['holdout_profit_factor']:.3f} "
                    f"genome={item['genome']}"
                )
    except (OSError, ValueError, TypeError, ArithmeticError) as exc:
        print(f"STRATEGY DISCOVERY ERROR: {exc}; previous discovery profile is retained.")

    signal_count = sum(row.signal is not None for row in rows)
    print(
        f"SCAN SUMMARY tickers={scan_diagnostics.get('tickers', 0)} "
        f"instrument_matches={scan_diagnostics.get('instrument_matches', 0)} "
        f"valid_books={scan_diagnostics.get('valid_books', 0)} "
        f"liquid_candidates={scan_diagnostics.get('liquid_candidates', 0)} "
        f"analyzed={len(rows)} qualified_signals={signal_count}"
    )
    for row in rows:
        if row.signal is None:
            reasons = ",".join(row.rejection) or "NO_SIGNAL_REASON_UNAVAILABLE"
            print(f"SCAN REJECT {row.symbol}: {reasons}")
    wallet = private.get_wallet_balance()
    positions = private.get_positions()
    open_orders = private.get_open_orders()
    active_protective = private.get_active_protective_orders()
    protection_faults = audit_position_protection(positions, active_protective)
    if protection_faults:
        print("PROTECTION FAULT: new entries blocked; existing positions were NOT modified.")
        for fault in protection_faults:
            print(f"UNPROTECTED POSITION: {fault}")
        return 0
    # Resolve durable order intents before scanning for fresh entries. Unknown
    # results remain pending; they are never mistaken for rejected orders.
    for pending_symbol, intent in list(pending_entries.items()):
        try:
            order = private.get_order_status_by_link_id(pending_symbol, intent["order_link_id"])
            status = str(order.get("orderStatus", "unknown"))
            filled_qty = D(str(order.get("cumExecQty", "0")))
            if not filled_qty.is_finite() or filled_qty < 0:
                raise ValueError("Invalid cumulative execution quantity")
            terminal_status = status in {
                "Filled", "Cancelled", "Rejected", "Deactivated",
                "PartiallyFilledCanceled",
            }
            if filled_qty > 0:
                owned_directions[pending_symbol] = intent["direction"]
                persist_position_state(position_state_path, owned_directions, trailing_armed)
                live = [p for p in positions if str(p.get("symbol", "")) == pending_symbol]
                # Position-list and order-history endpoints can briefly disagree.
                # Refresh once before deciding that a terminal fill is already flat.
                if not live:
                    live = private.get_positions(pending_symbol)
                    if live:
                        positions.extend(live)
                if not live:
                    if terminal_status:
                        owned_directions.pop(pending_symbol, None)
                        trailing_armed.discard(pending_symbol)
                        persist_position_state(position_state_path, owned_directions, trailing_armed)
                        pending_entries.pop(pending_symbol, None)
                        persist_pending_entry_state(pending_entry_state_path, pending_entries)
                        print(f"RECOVERED CLOSED ENTRY {pending_symbol}: status={status} "
                              f"executed={filled_qty}; no live position after refresh.")
                        continue
                    print(f"RECOVERY PENDING {pending_symbol}: execution found but position "
                          "is not visible; fresh entries blocked.")
                    return 0
                if intent.get("strategy_name") and intent.get("features"):
                    recovered_position = next(
                        (p for p in live if str(p.get("symbol", "")) == pending_symbol),
                        {},
                    )
                    strategy_context[pending_symbol] = {
                        "strategy_name": intent["strategy_name"],
                        "direction": intent["direction"],
                        "features": _strategy_features_from_mapping(intent["features"]),
                        "entry_price": str(recovered_position.get("avgPrice", intent.get("entry_price", "0"))),
                        "entry_quantity": str(recovered_position.get("size", intent.get("entry_quantity", filled_qty))),
                        "stop_loss": str(intent.get("stop_loss", "0")),
                        "take_profit": str(intent.get("take_profit", "0")),
                        "opened_at_ms": int(intent.get("created_at_ms", time.time() * 1000)),
                    }
                    persist_strategy_context(strategy_context_path, strategy_context)
                expected_side = "Buy" if intent["direction"] == "LONG" else "Sell"
                if any(str(position.get("side", "")) != expected_side for position in live):
                    print(f"RECOVERED ENTRY DIRECTION MISMATCH {pending_symbol}: "
                          "saved direction does not match live exchange position; entries blocked.")
                    return 0
                symbol_orders = private.get_active_protective_orders(symbol=pending_symbol)
                faults = audit_position_protection(live, symbol_orders)
                if faults:
                    print(f"RECOVERED ENTRY PROTECTION FAIL {pending_symbol}: {faults}")
                    return 0
                print(f"RECOVERED BOT ENTRY {pending_symbol} {intent['direction']} "
                      f"status={status} executed={filled_qty}; protection audit PASS")
            if terminal_status:
                pending_entries.pop(pending_symbol, None)
                persist_pending_entry_state(pending_entry_state_path, pending_entries)
            else:
                print(f"PENDING ENTRY RECONCILED {pending_symbol}: status={status}; "
                      "duplicate entry blocked until terminal status.")
        except (OSError, ValueError, RuntimeError, KeyError) as exc:
            print(f"ENTRY RECOVERY UNCERTAIN {pending_symbol}: {exc}; no new entries this cycle.")
            return 0

    if enable_orders:
        management_faults = manage_owned_demo_positions(
            private, positions, rows, instruments, owned_directions, trailing_armed,
        )
        persist_position_state(position_state_path, owned_directions, trailing_armed)
        if management_faults:
            print("POSITION MANAGEMENT FAULT: new entries blocked.")
            for fault in management_faults:
                print(f"POSITION MANAGEMENT: {fault}")
            return 0
        # Refresh after any closes so freed slots can be reused in this same cycle.
        positions = private.get_positions()
    else:
        print("PLAN-ONLY: trailing-stop changes and close orders are disabled; read-only net-profit checks remain enabled.")

    # Fee-aware PnL estimation is read-only and runs in plan-only mode too.
    # Only explicitly bot-owned positions are considered; dry_run never closes.
    profit_exit_faults = manage_fee_aware_profit_exits(
        private, positions, owned_directions, trailing_armed,
        position_state_path, dry_run=not enable_orders,
        profit_lock_state=profit_lock_state,
        profit_lock_state_path=profit_lock_state_path,
        rows=rows,
        strategy_context=strategy_context,
        strategy_context_path=strategy_context_path,
    )
    if profit_exit_faults:
        print("PROFIT EXIT FAULT: new entries blocked until close state is reconciled.")
        for fault in profit_exit_faults:
            print(f"PROFIT EXIT: {fault}")
        return 0
    try:
        pending_learning = reconcile_pending_learning_outcomes(private)
    except (OSError, ValueError, RuntimeError, TypeError) as exc:
        print(f"LEARNING RECONCILIATION ERROR: {exc}; new entries blocked.")
        return 0
    if pending_learning:
        print(f"LEARNING RECONCILIATION: {pending_learning} verified close outcome(s) still pending; "
              "new entries blocked until Bybit history confirms them.")
        return 0
    # USDT linear contracts must be sized from USDT equity, not the
    # account-wide USD-equivalent total (which may include other coins).
    usdt_equity = wallet["usdt_equity"]
    usdt_available = min(wallet["usdt_wallet_balance"], usdt_equity)
    daily_loss, drawdown = ledger.update(
        usdt_equity, account_equity_usd=wallet["account_equity_usd"]
    )
    # Risk is fixed below the hard ceiling; losses never trigger risk increases.
    config = replace(DEMO_RISK_CONFIG, recovery_multiplier=D("1"))
    print(
        f"POSITION RISK: base {config.risk_per_trade * D('100'):.2f}% per trade; "
        f"configured max leverage {config.max_leverage}x (learning/instrument capped); "
        f"max {config.max_open_positions} positions; "
        f"aggregate gross exposure <= {config.max_total_notional_equity_fraction:.2f}x USDT equity; "
        "daily loss and account drawdown are monitored but do not stop Demo entries; "
        "no martingale."
    )
    session_start = ledger.session_start_equity or usdt_equity
    session_pnl = usdt_equity - session_start
    session_pct = session_pnl / session_start * D("100")
    print(
        f"Account equity={wallet['account_equity_usd']} USD "
        f"wallet={wallet['account_wallet_balance_usd']} USD "
        f"available={wallet['account_available_balance_usd']} USD | "
        f"USDT equity={wallet['usdt_equity']} USDT "
        f"wallet={wallet['usdt_wallet_balance']} USDT "
        f"unrealised_pnl={wallet['usdt_unrealised_pnl']} USDT | "
        f"positions={len(positions)} daily_loss={daily_loss:.3f}% (monitor-only) "
        f"drawdown={drawdown:.3f}% "
        f"session_pnl={session_pnl:+.4f} USDT ({session_pct:+.3f}%)"
    )

    # Existing hedge-mode positions are not guessed around: require one-way mode.
    if any(int(p.get("positionIdx", 0)) != 0 for p in positions):
        print("HEDGE MODE DETECTED: refusing new entries until position mode is set to one-way.")
        return 0

    # Do not modify account positions here: positions may have been opened manually.
    # Exchange-side TP/SL is attached to every bot entry at order creation.

    # Do not create another entry while a prior order for the same contract is
    # still pending. This also makes restarts conservative after an accepted POST.
    blocked_symbols = blocked_symbols if blocked_symbols is not None else set()
    position_symbols = {str(p.get("symbol", "")) for p in positions}
    pending_symbols = {str(order.get("symbol", "")) for order in open_orders}
    durable_pending_symbols = set(pending_entries)
    active_symbols = position_symbols | pending_symbols | durable_pending_symbols | blocked_symbols
    pending_slots = len((pending_symbols | durable_pending_symbols) - position_symbols)
    reserved_slots = len(positions) + pending_slots
    total_open_notional = D("0")
    try:
        for position in positions:
            size = D(str(position.get("size", "0")))
            price = D(str(position.get("markPrice") or position.get("avgPrice") or "0"))
            if not size.is_finite() or not price.is_finite() or size < 0 or price < 0:
                raise ValueError("invalid live exposure fields")
            total_open_notional += size * price
        for order in open_orders:
            qty = D(str(order.get("qty", "0")))
            price = D(str(order.get("price", "0")))
            if not qty.is_finite() or not price.is_finite() or qty < 0 or price < 0:
                raise ValueError("invalid pending exposure fields")
            total_open_notional += (qty * price if price > 0 else usdt_equity * D("0.50"))
        # Durable intents not visible in realtime orders reserve one full per-trade cap.
        for symbol in durable_pending_symbols - pending_symbols:
            if symbol not in position_symbols:
                total_open_notional += usdt_equity * D("0.50")
    except (ValueError, TypeError):
        print("EXPOSURE AUDIT INVALID: new entries blocked.")
        return 0
    if open_orders:
        print(f"Pending entry orders={len(open_orders)} across {len(pending_symbols)} symbols; "
              "protective TP/SL orders are excluded.")
    if blocked_symbols:
        print(f"Session-blocked symbols={len(blocked_symbols)} after exchange rejections.")
    if reserved_slots >= config.max_open_positions:
        print("Position limit reserved by live positions/pending entries; no new entries this cycle.")
        return 0

    opened = 0
    order_attempts = 0
    if max_new_orders is not None and max_new_orders < 1:
        print("DEMO ORDER LIMIT: no entry attempts remain; existing positions remain managed.")
        return 0
    # Process strongest candidates first so position/order caps do not let
    # scanner iteration order decide which opportunities receive capital.
    rows = sorted(rows, key=_candidate_priority_key)
    for row in rows:
        if enable_orders and max_new_orders is not None and order_attempts >= max_new_orders:
            print(f"DEMO ORDER LIMIT REACHED: {order_attempts}/{max_new_orders} entry attempts; no more entries this cycle.")
            break
        if row.signal is None:
            continue
        instrument = instruments.get(row.symbol)
        if instrument is None or row.symbol in active_symbols:
            continue
        # Bybit's max leverage is risk-tier dependent. Include this symbol's
        # existing position and open-order value before sizing the next entry.
        try:
            risk_tiers = public.get_risk_limits(row.symbol)
            existing_symbol_notional = D("0")
            for position in positions:
                if str(position.get("symbol", "")) != row.symbol:
                    continue
                position_size = D(str(position.get("size", "0")))
                position_price = D(str(position.get("markPrice") or position.get("avgPrice") or "0"))
                if (not position_size.is_finite() or position_size < 0
                        or not position_price.is_finite() or position_price <= 0):
                    raise ValueError("invalid existing position exposure")
                existing_symbol_notional += position_size * position_price
            for order in open_orders:
                if str(order.get("symbol", "")) != row.symbol:
                    continue
                order_qty = D(str(order.get("qty", "0")))
                order_price = D(str(order.get("price", "0")))
                if (not order_qty.is_finite() or order_qty < 0
                        or not order_price.is_finite() or order_price < 0):
                    raise ValueError("invalid existing order exposure")
                existing_symbol_notional += (
                    order_qty * order_price if order_price > 0
                    else usdt_equity * D("0.50")
                )
        except (OSError, ValueError, RuntimeError, ArithmeticError) as exc:
            print(f"SKIP {row.symbol}: risk-tier preflight unavailable ({exc}); no order submitted.")
            continue
        try:
            learning_profile = adaptive_risk_profile(
                DEFAULT_LEARNING_STATE,
                symbol=row.symbol,
                direction=str(row.signal.direction).upper(),
                now_epoch_ms=int(time.time() * 1000),
            )
            regime_cap = _regime_leverage_cap(row)
            candidate_config = replace(
                config,
                risk_per_trade=config.risk_per_trade * D(learning_profile["risk_multiplier"]),
                max_leverage=min(
                    config.max_leverage,
                    int(learning_profile["max_leverage"]),
                    regime_cap if regime_cap is not None else config.max_leverage,
                ),
            )
        except (OSError, ValueError, TypeError, ArithmeticError) as exc:
            print(f"SKIP {row.symbol}: adaptive learning/risk state unavailable ({exc}); fail-closed.")
            continue
        if learning_profile.get("entry_blocked"):
            print(
                f"LEARNING COOLDOWN {row.symbol} {str(row.signal.direction).upper()}: "
                f"{learning_profile['reason']}; entry blocked for "
                f"{learning_profile.get('cooldown_minutes') or 'unknown'} minutes."
            )
            # A cooldown rejects execution, not observation. Build the same
            # bounded hypothetical setup and follow it in the shadow journal.
            cooldown_decision = build_bybit_decision(
                row, instrument, equity=usdt_equity,
                available_balance=usdt_available,
                open_positions=reserved_slots + opened,
                total_open_notional=total_open_notional,
                daily_loss_pct=daily_loss,
                drawdown_pct=drawdown,
                risk_limit_tiers=risk_tiers,
                existing_symbol_notional=existing_symbol_notional,
                max_notional_override=max_demo_notional_usdt,
                config=candidate_config,
            )
            cooldown_plan = cooldown_decision.plan
            if (cooldown_plan is not None and cooldown_plan.entry_price is not None
                    and cooldown_plan.stop_loss is not None
                    and cooldown_plan.take_profit is not None):
                try:
                    record_shadow_candidate(
                        DEFAULT_SHADOW_STATE, symbol=row.symbol,
                        direction=str(row.signal.direction).upper(),
                        strategy_name=cooldown_decision.strategy_name or "UNCLASSIFIED",
                        entry_price=str(cooldown_plan.entry_price),
                        stop_loss=str(cooldown_plan.stop_loss),
                        take_profit=str(cooldown_plan.take_profit),
                        created_at_ms=int(time.time() * 1000),
                        rejection_reason=learning_profile["reason"],
                        features=_strategy_discovery_features(row),
                    )
                except (OSError, ValueError, TypeError, ArithmeticError) as exc:
                    print(f"SHADOW CANDIDATE ERROR {row.symbol}: {exc}")
            continue
        print(
            f"LEARNING RISK {row.symbol} {str(row.signal.direction).upper()}: "
            f"sample={learning_profile['sample_size']} "
            f"loss_streak={learning_profile['consecutive_losses']} "
            f"risk_multiplier={learning_profile['risk_multiplier']} "
            f"max_leverage={candidate_config.max_leverage}x "
            f"regime_leverage_cap={regime_cap if regime_cap is not None else 'n/a'} "
            f"direction_sample={learning_profile.get('directional_sample_size', 0)} "
            f"direction_net={learning_profile.get('directional_recent_net_pnl', '0')} "
            f"direction_win_rate={learning_profile.get('directional_win_rate', '0')} "
            f"direction_profit_factor={learning_profile.get('directional_profit_factor', 'n/a')} "
            f"reason={learning_profile['reason']}"
        )
        decision = build_bybit_decision(
            row, instrument, equity=usdt_equity,
            available_balance=usdt_available,
            open_positions=reserved_slots + opened,
            total_open_notional=total_open_notional,
            daily_loss_pct=daily_loss,
            drawdown_pct=drawdown,
            risk_limit_tiers=risk_tiers,
            existing_symbol_notional=existing_symbol_notional,
            max_notional_override=max_demo_notional_usdt,
            config=candidate_config,
        )
        plan = decision.plan
        if not decision.status == "PLAN_READY" or plan is None:
            signal = row.signal
            diag = {
                item.split("=", 1)[0]: item.split("=", 1)[1]
                for item in (getattr(signal, "chart_diagnostics", ()) or ())
                if "=" in str(item)
            }
            print(
                f"SKIP {row.symbol}: {decision.reason} "
                f"direction={getattr(signal, 'direction', 'UNKNOWN')} "
                f"score={getattr(signal, 'score', 'UNKNOWN')} "
                f"regime={diag.get('REGIME_NAME', 'UNKNOWN')} "
                f"regime_atr_pct={diag.get('REGIME_ATR_PCT', 'UNKNOWN')} "
                f"regime_bias={diag.get('REGIME_BIAS', 'UNKNOWN')} "
                f"regime_conf={row.regime_confidence:.2f} "
                f"minute_atr_pct={row.atr_pct:.4f} "
                f"stop_distance_pct={((abs(plan.entry_price - plan.stop_loss) / plan.entry_price * D('100')) if plan is not None and plan.entry_price and plan.stop_loss else D('0')):.4f} "
                f"target_distance_pct={((abs(plan.take_profit - plan.entry_price) / plan.entry_price * D('100')) if plan is not None and plan.entry_price and plan.take_profit else D('0')):.4f} "
                f"chart={row.chart_alignment}/3"
            )
            if (plan is not None and plan.entry_price is not None
                    and plan.entry_price > D("0")
                    and plan.gross_reward_per_unit is not None
                    and plan.net_reward_per_unit is not None
                    and plan.all_in_stop_risk_per_unit is not None
                    and plan.target_cost_per_unit is not None
                    and plan.stop_fee_per_unit is not None
                    and plan.stop_slippage_per_unit is not None
                    and plan.target_fee_per_unit is not None
                    and plan.target_slippage_per_unit is not None
                    and plan.reward_risk is not None):
                scale = D("100") / plan.entry_price
                print(
                    f"REWARD-RISK {row.symbol}: "
                    f"gross_reward={plan.gross_reward_per_unit * scale:.4f}% "
                    f"target_fee={plan.target_fee_per_unit * scale:.4f}% "
                    f"target_slippage={plan.target_slippage_per_unit * scale:.4f}% "
                    f"net_reward={plan.net_reward_per_unit * scale:.4f}% "
                    f"stop_fee={plan.stop_fee_per_unit * scale:.4f}% "
                    f"stop_slippage={plan.stop_slippage_per_unit * scale:.4f}% "
                    f"all_in_stop_risk={plan.all_in_stop_risk_per_unit * scale:.4f}% "
                    f"net_RR={plan.reward_risk:.3f} "
                    f"minimum_RR={plan.minimum_reward_risk:.3f}"
                )
            if (plan is not None and plan.entry_price is not None
                    and plan.stop_loss is not None and plan.take_profit is not None
                    and decision.strategy_name):
                try:
                    shadow = record_shadow_candidate(
                        DEFAULT_SHADOW_STATE, symbol=row.symbol,
                        direction=str(row.signal.direction).upper(),
                        strategy_name=decision.strategy_name,
                        entry_price=str(plan.entry_price),
                        stop_loss=str(plan.stop_loss),
                        take_profit=str(plan.take_profit),
                        created_at_ms=int(time.time() * 1000),
                        rejection_reason=decision.reason or "ENTRY_REJECTED",
                        features=_strategy_discovery_features(row),
                    )
                    if shadow["recorded"]:
                        print(f"SHADOW CANDIDATE {row.symbol} "
                              f"{row.signal.direction}: reason={decision.reason}")
                except (OSError, ValueError, TypeError, ArithmeticError) as exc:
                    print(f"SHADOW CANDIDATE ERROR {row.symbol}: {exc}")
            continue
        tf = ",".join(
            f"{item.interval}:{item.percent_return:+.3f}%"
            for item in row.signal.timeframe_returns
        )
        print(f"PLAN {row.symbol} {plan.direction} strategy={decision.strategy_name} "
              f"strategy_score={decision.strategy_score}/100 "
              f"quality_points={row.signal.score} (not win_probability) "
              f"TF=[{tf}] volume={row.signal.volume_ratio:.2f}x "
              f"chart={row.chart_alignment}/3 regime_conf={row.regime_confidence:.2f} "
              f"reasons={','.join(row.signal.reasons)}")
        print(f"RISK {row.symbol} lev={plan.leverage}x qty={plan.quantity} "
              f"notional={plan.notional} margin={plan.margin_required} "
              f"all_in_risk={plan.risk_usdt} USDT "
              f"price_risk={plan.price_risk_usdt} "
              f"fee_slippage_reserve={plan.cost_reserve_usdt} "
              f"SL={plan.stop_loss} TP={plan.take_profit}")
        if not enable_orders:
            try:
                shadow = record_shadow_candidate(
                    DEFAULT_SHADOW_STATE, symbol=row.symbol,
                    direction=str(row.signal.direction).upper(),
                    strategy_name=decision.strategy_name or "UNCLASSIFIED",
                    entry_price=str(plan.entry_price),
                    stop_loss=str(plan.stop_loss),
                    take_profit=str(plan.take_profit),
                    created_at_ms=int(time.time() * 1000),
                    rejection_reason="PLAN_ONLY_NOT_EXECUTED",
                    features=_strategy_features(row),
                )
                if shadow["recorded"]:
                    print(f"SHADOW CANDIDATE {row.symbol}: plan-only signal tracked.")
            except (OSError, ValueError, TypeError, ArithmeticError) as exc:
                print(f"SHADOW CANDIDATE ERROR {row.symbol}: {exc}")
            continue
        if reserved_slots + opened >= config.max_open_positions:
            break
        # The instrument's published leverageFilter is enforced again by the client.
        try:
            private.set_leverage(row.symbol, int(plan.leverage), instrument.max_leverage)
            order_link_id = "beast-" + hashlib.sha256(
                f"{row.symbol}:{plan.direction}:{int(time.time_ns())}".encode("utf-8")
            ).hexdigest()[:24]
            entry_features = _strategy_features(row)
            entry_created_at_ms = int(time.time() * 1000)
            pending_entries[row.symbol] = {
                "direction": plan.direction, "order_link_id": order_link_id,
                "strategy_name": decision.strategy_name,
                "features": entry_features,
                "created_at_ms": entry_created_at_ms,
                "entry_price": str(plan.entry_price),
                "entry_quantity": str(plan.quantity),
                "stop_loss": str(plan.stop_loss),
                "take_profit": str(plan.take_profit),
            }
            # Save the unique link before POST so a lost response is reconcilable.
            persist_pending_entry_state(pending_entry_state_path, pending_entries)
            # Consume the run-level budget before POST: an ambiguous network
            # response must never permit a second entry attempt in this session.
            order_attempts += 1
            response = private.place_market_entry(
                symbol=row.symbol, side=plan.order_side, quantity=plan.quantity,
                stop_loss=plan.stop_loss, take_profit=plan.take_profit,
                order_link_id=order_link_id,
            )
        except BybitDemoExecutionError as exc:
            # Contract-specific exchange rejections are not retried every 30 seconds.
            if "Bybit retCode=" in str(exc):
                pending_entries.pop(row.symbol, None)
                persist_pending_entry_state(pending_entry_state_path, pending_entries)
                blocked_symbols.add(row.symbol)
                print(f"SYMBOL BLOCKED {row.symbol}: {exc}; no retry this session.")
                continue
            else:
                print(f"ENTRY NOT CONFIRMED {row.symbol}: {exc}; saved intent retained for reconciliation.")
                break
        opened += 1
        total_open_notional += plan.notional or D("0")
        active_symbols.add(row.symbol)
        order_id = str(response.get("orderId", ""))
        print(f"DEMO ORDER ACCEPTED {row.symbol}: orderId={order_id or 'accepted'}")
        if not order_id:
            print(f"POST-ENTRY AUDIT BLOCK {row.symbol}: exchange accepted without an order ID; "
                  "no further entries this cycle.")
            break
        try:
            status = private.get_order_status(row.symbol, order_id)
            order_status = str(status.get("orderStatus", "unknown"))
            filled_qty = D(str(status.get("cumExecQty", "0")))
            print(f"ORDER STATUS {row.symbol}: {order_status} "
                  f"filled_qty={filled_qty} avg_price={status.get('avgPrice', '0')}")
            if filled_qty > 0:
                # Persist ownership immediately after any confirmed execution,
                # including partial fills, before any follow-up API call can fail.
                owned_directions[row.symbol] = plan.direction
                strategy_context[row.symbol] = {
                    "strategy_name": decision.strategy_name,
                    "direction": plan.direction,
                    "features": entry_features,
                    "entry_price": str(plan.entry_price),
                    "entry_quantity": str(filled_qty),
                    "stop_loss": str(plan.stop_loss),
                    "take_profit": str(plan.take_profit),
                    "opened_at_ms": int(time.time() * 1000),
                }
                persist_position_state(position_state_path, owned_directions, trailing_armed)
                persist_strategy_context(strategy_context_path, strategy_context)
                live_positions = private.get_positions(row.symbol)
                if live_positions:
                    actual = next(
                        (p for p in live_positions
                         if str(p.get("symbol", "")) == row.symbol
                         and str(p.get("side", "")) == ("Buy" if plan.direction == "LONG" else "Sell")),
                        None,
                    )
                    if actual is not None:
                        strategy_context[row.symbol]["entry_price"] = str(actual.get("avgPrice", plan.entry_price))
                        strategy_context[row.symbol]["entry_quantity"] = str(actual.get("size", filled_qty))
                        persist_strategy_context(strategy_context_path, strategy_context)
                live_protective = private.get_active_protective_orders(symbol=row.symbol)
                post_fill_faults = audit_position_protection(live_positions, live_protective)
                if post_fill_faults:
                    print(f"POST-ENTRY PROTECTION AUDIT FAIL {row.symbol}: "
                          "new entries halted; inspect this position immediately.")
                    for fault in post_fill_faults:
                        print(f"POST-ENTRY PROTECTION FAULT: {fault}")
                    return opened
                if not live_positions:
                    print(f"POST-ENTRY AUDIT PENDING {row.symbol}: execution reported but position not visible yet; "
                          "ownership persisted; no further entries this cycle.")
                    break
                print(f"POST-ENTRY PROTECTION AUDIT PASS {row.symbol}: "
                      "live position has active MarkPrice SL and TP.")
                if order_status == "Filled":
                    pending_entries.pop(row.symbol, None)
                    persist_pending_entry_state(pending_entry_state_path, pending_entries)
                else:
                    print(f"PARTIAL EXECUTION {row.symbol}: status={order_status}; "
                          "ownership and protection recorded; pending intent retained.")
                    break
        except (OSError, ValueError, RuntimeError) as exc:
            print(f"ORDER/PROTECTION AUDIT UNCERTAIN {row.symbol}: {exc}; "
                  "no further entries this cycle.")
            break
    if not enable_orders:
        print("PLAN-ONLY cycle; no order was submitted.")
        return 0
    return order_attempts


def main() -> int:
    parser = argparse.ArgumentParser(description="Bybit Demo autonomous scanner and executor")
    parser.add_argument("--enable-demo-orders", action="store_true")
    parser.add_argument("--confirm-demo-only", action="store_true")
    parser.add_argument("--max-demo-orders", type=int, default=0,
                        help="Maximum Demo entry attempts for the entire run (0 = unlimited; safety position/exposure limits remain)")
    parser.add_argument("--max-demo-notional-usdt", type=D, default=D("100"),
                        help="Hard cap per Demo entry notional in USDT (default: 100; maximum: 1000)")
    parser.add_argument("--duration-seconds", type=int, default=0,
                        help="Entry scanning duration in seconds; 0 = continuous until Ctrl+C (open positions are drained safely)")
    parser.add_argument("--interval-seconds", type=int, default=30)
    parser.add_argument("--position-check-interval-seconds", type=int, default=1)
    parser.add_argument("--learning-report", action="store_true",
                        help="Show read-only performance breakdown from verified Demo learning journal")
    parser.add_argument("--history", action="store_true",
                        help="Read recent Demo order and execution history; never submits orders")
    parser.add_argument("--history-symbol", help="Optional USDT linear symbol, e.g. BTCUSDT")
    parser.add_argument("--history-limit", type=int, default=50)
    parser.add_argument("--state-file", type=Path, default=DEFAULT_STATE)
    parser.add_argument("--position-state-file", type=Path, default=DEFAULT_POSITION_STATE)
    parser.add_argument("--pending-entry-state-file", type=Path, default=DEFAULT_PENDING_ENTRY_STATE)
    parser.add_argument("--profit-lock-state-file", type=Path, default=DEFAULT_PROFIT_LOCK_STATE)
    args = parser.parse_args()
    if (args.duration_seconds < 0 or args.interval_seconds < 5
            or not 1 <= args.position_check_interval_seconds <= 30
            or not 0 <= args.max_demo_orders <= 10
            or not args.max_demo_notional_usdt.is_finite()
            or not D("0") < args.max_demo_notional_usdt <= D("1000")):
        parser.error("duration must be zero (continuous) or positive, full-scan interval at least 5 seconds, and position-check interval 1-30 seconds")
    if args.learning_report:
        if args.history or args.enable_demo_orders or args.confirm_demo_only:
            parser.error("--learning-report cannot be combined with history or order-execution flags")
        try:
            report = build_learning_report(DEFAULT_LEARNING_STATE)
            strategy_report = build_strategy_learning_report(DEFAULT_STRATEGY_MODEL)
        except (OSError, ValueError, TypeError) as exc:
            print(f"LEARNING REPORT ERROR: {exc}")
            return 1
        print("BYBIT DEMO LEARNING REPORT (LOCAL JOURNAL; READ ONLY)")
        print(f"Verified closed trades: {report['sample_size']}")
        if not report["sample_size"]:
            print("No verified learning outcomes recorded yet.")
        for item in report["groups"]:
            print(
                f"SYMBOL {item['symbol']} {item['direction']}: "
                f"n={item['sample_size']} wins={item['wins']} losses={item['losses']} "
                f"breakeven={item['breakeven']} win_rate={item['win_rate_pct']}% "
                f"net_closed_pnl={item['net_closed_pnl']} USDT "
                f"avg_win={item['average_win']} avg_loss={item['average_loss']}"
            )
        for item in report["exit_reasons"]:
            print(
                f"EXIT_REASON {item['exit_reason']}: n={item['sample_size']} "
                f"wins={item['wins']} losses={item['losses']} "
                f"win_rate={item['win_rate_pct']}% "
                f"net_closed_pnl={item['net_closed_pnl']} USDT"
            )
        print(
            f"VERIFIED STRATEGY MODEL: samples={strategy_report['sample_size']} "
            "(legacy trades without saved strategy context are excluded)"
        )
        for item in strategy_report["strategies"]:
            print(
                f"STRATEGY {item['strategy']}: n={item['samples']} "
                f"wins={item['wins']} losses={item['losses']} "
                f"win_rate={item['win_rate_pct']}% "
                f"normalized_net_reward={item['normalized_net_reward']:.8f}"
            )
        if not strategy_report["sample_size"]:
            print("No strategy-labelled verified closes yet; new labelled closes will train the model.")
        return 0
    if args.history:
        if args.enable_demo_orders or args.confirm_demo_only:
            parser.error("--history cannot be combined with order-execution flags")
        if not 1 <= args.history_limit <= 50:
            parser.error("--history-limit must be between 1 and 50")
        try:
            private = BybitDemoExecutionClient.from_env_file()
            orders = private.get_order_history(
                symbol=args.history_symbol, limit=args.history_limit)
            executions = private.get_execution_history(
                symbol=args.history_symbol, limit=args.history_limit)
            closed_pnl = private.get_closed_pnl_history(
                symbol=args.history_symbol, limit=args.history_limit)
            protective_history = private.get_protective_order_history(
                symbol=args.history_symbol, limit=args.history_limit)
            active_protective = private.get_active_protective_orders(
                symbol=args.history_symbol, limit=args.history_limit)
            positions = private.get_positions(symbol=args.history_symbol)
            wallet = private.get_wallet_balance()
            protection_faults = audit_position_protection(positions, active_protective)
            funding_transactions = private.get_funding_transaction_history(
                limit=args.history_limit)
            funding_history_error = None
        except (OSError, ValueError, RuntimeError) as exc:
            print(f"DEMO HISTORY ERROR: {type(exc).__name__}: {exc}")
            return 1
        except (OSError, ValueError, RuntimeError) as exc:
            print(f"DEMO HISTORY ERROR: {type(exc).__name__}: {exc}")
            return 1
        print("BYBIT DEMO HISTORY (READ ONLY)")
        print(f"Endpoint pinned to {private.base_url}; no orders or positions changed.")
        print(f"Orders returned: {len(orders)}")
        for row in orders:
            print(
                f"ORDER {row.get('symbol', '?')} {row.get('side', '?')} "
                f"status={row.get('orderStatus', '?')} "
                f"qty={row.get('qty', '?')} filled={row.get('cumExecQty', '?')} "
                f"avg_price={row.get('avgPrice', '?')} "
                f"orderId={row.get('orderId', '?')} "
                f"createdTime={row.get('createdTime', '?')}"
            )
        print(f"Executions returned: {len(executions)}")
        equity_for_audit = wallet.get("usdt_equity")
        if equity_for_audit is not None and equity_for_audit > 0:
            for row in orders:
                try:
                    filled = D(str(row.get("cumExecQty") or "0"))
                    average = D(str(row.get("avgPrice") or "0"))
                    if filled > 0 and average > 0:
                        order_notional = filled * average
                        equity_multiple = order_notional / equity_for_audit
                        if equity_multiple > D("0.50"):
                            print(
                                f"HISTORICAL EXPOSURE WARNING {row.get('symbol', '?')} "
                                f"orderId={row.get('orderId', '?')} "
                                f"notional={order_notional:.4f} USDT "
                                f"equity_multiple={equity_multiple:.2f}x; "
                                "historical attribution unknown"
                            )
                except (ValueError, TypeError, ArithmeticError):
                    continue
        for row in executions:
            print(
                f"EXECUTION {row.get('symbol', '?')} {row.get('side', '?')} "
                f"qty={row.get('execQty', '?')} price={row.get('execPrice', '?')} "
                f"fee={row.get('execFee', '?')} feeCurrency={row.get('feeCurrency', '?')} "
                f"realizedPnl={row.get('execPnl', '?')} "
                f"orderId={row.get('orderId', '?')} execTime={row.get('execTime', '?')}"
            )
        print(f"EXCHANGE CLOSED-PNL RECORDS: {len(closed_pnl)}")
        for row in closed_pnl:
            print(
                f"CLOSED_PNL {row.get('symbol', '?')} side={row.get('side', '?')} "
                f"qty={row.get('qty', '?')} closedSize={row.get('closedSize', '?')} "
                f"entry={row.get('avgEntryPrice', '?')} exit={row.get('avgExitPrice', '?')} "
                f"closedPnl={row.get('closedPnl', '?')} "
                f"openFee={row.get('openFee', '?')} closeFee={row.get('closeFee', '?')} "
                f"fundingFee={row.get('fundingFee', '?')} "
                f"createdTime={row.get('createdTime', '?')} "
                f"updatedTime={row.get('updatedTime', '?')}"
            )
        print(f"FUNDING / SETTLEMENT TRANSACTIONS: {len(funding_transactions)}")
        for row in funding_transactions:
            print(
                f"SETTLEMENT {row.get('symbol', '?')} "
                f"type={row.get('type', '?')} side={row.get('side', '?')} "
                f"funding={row.get('funding', '?')} fee={row.get('fee', '?')} "
                f"cashFlow={row.get('cashFlow', '?')} "
                f"transactionTime={row.get('transactionTime', '?')}"
            )
        print(f"PROTECTIVE TP/SL HISTORY: {len(protective_history)}")
        for row in protective_history:
            print(
                f"PROTECTIVE_HISTORY {row.get('symbol', '?')} "
                f"type={row.get('stopOrderType', row.get('orderType', '?'))} "
                f"status={row.get('orderStatus', '?')} "
                f"trigger={row.get('triggerPrice', '?')} "
                f"triggerBy={row.get('triggerBy', '?')} "
                f"qty={row.get('qty', '?')} filled={row.get('cumExecQty', '?')} "
                f"reduceOnly={row.get('reduceOnly', '?')} "
                f"closeOnTrigger={row.get('closeOnTrigger', '?')} "
                f"orderId={row.get('orderId', '?')} "
                f"createdTime={row.get('createdTime', '?')}"
            )
        print(f"OPEN POSITIONS: {len(positions)}")
        for row in positions:
            print(f"POSITION {row.get('symbol', '?')} {row.get('side', '?')} "
                  f"size={row.get('size', '?')} entry={row.get('avgPrice', row.get('entryPrice', '?'))} "
                  f"positionIdx={row.get('positionIdx', '?')}")
        print(f"ACTIVE PROTECTIVE TP/SL ORDERS: {len(active_protective)}")
        for row in active_protective:
            print(
                f"PROTECTIVE_ACTIVE {row.get('symbol', '?')} "
                f"type={row.get('stopOrderType', row.get('orderType', '?'))} "
                f"status={row.get('orderStatus', '?')} "
                f"trigger={row.get('triggerPrice', '?')} "
                f"triggerBy={row.get('triggerBy', '?')} "
                f"qty={row.get('qty', '?')} "
                f"orderId={row.get('orderId', '?')}"
            )
        if protection_faults:
            print("PROTECTION AUDIT: FAIL")
            for fault in protection_faults:
                print(f"UNPROTECTED POSITION: {fault}")
        else:
            print("PROTECTION AUDIT: PASS" if positions else "PROTECTION AUDIT: NO OPEN POSITIONS")
        return 0
    if args.history_symbol and not args.history:
        parser.error("--history-symbol requires --history")
    if args.history_limit != 50 and not args.history:
        parser.error("--history-limit requires --history")
    enabled = args.enable_demo_orders and args.confirm_demo_only
    if args.enable_demo_orders != args.confirm_demo_only:
        parser.error("order execution requires BOTH --enable-demo-orders and --confirm-demo-only")
    print("BYBIT DEMO AUTONOMOUS TRADING LOOP")
    print("Endpoint pinned to https://api-demo.bybit.com")
    print("Orders: ENABLED (Demo only)" if enabled else "Orders: DISABLED (plan-only)")
    print("Adaptive leverage: 0x / 10x / 15x / 20x / 30x / 50x / 80x / 100x, capped per contract")
    print("AGGRESSIVE DEMO RISK: 0.25% per trade; adaptive leverage up to 100x/instrument cap; max 10 positions; gross exposure <=2.0x equity; "
          "no daily loss or account drawdown entry stop; no martingale")
    print("Maximum Demo entry attempts: UNLIMITED" if args.max_demo_orders == 0 else f"Maximum Demo entry attempts for this run: {args.max_demo_orders}")
    print("Runtime: CONTINUOUS until Ctrl+C" if args.duration_seconds == 0 else f"Entry window: {args.duration_seconds} seconds")
    print(f"Hard per-entry Demo notional cap: {args.max_demo_notional_usdt} USDT")
    print("Every entry includes exchange-side MarkPrice SL/TP.")
    print(f"Open-position MarkPrice/profit-lock checks: every {args.position_check_interval_seconds}s; immediate close attempt on fresh positive estimated net PnL; full chart scan: every {args.interval_seconds}s.")
    print("Profit exit: close on every position check when fresh estimated net PnL is strictly positive after fee/slippage reserves; no fixed 0.20 USDT floor. Profit-lock retracement and confirmed reversal remain additional exits.")
    public = BybitPublicClient()
    private = BybitDemoExecutionClient.from_env_file()
    ledger = DemoRiskLedger(args.state_file)
    owned_directions, trailing_armed = load_position_state(args.position_state_file)
    pending_entries = load_pending_entry_state(args.pending_entry_state_file)
    profit_lock_state = load_profit_lock_state(args.profit_lock_state_file)
    strategy_context = load_strategy_context(DEFAULT_STRATEGY_CONTEXT)
    deadline = time.monotonic() + args.duration_seconds if args.duration_seconds > 0 else None
    cycles = 0
    demo_order_attempts = 0
    blocked_symbols: set[str] = set()
    next_full_scan = time.monotonic()
    try:
        while deadline is None or time.monotonic() < deadline:
            now = time.monotonic()
            if now >= next_full_scan:
                if enabled and args.max_demo_orders > 0 and demo_order_attempts >= args.max_demo_orders:
                    print(f"DEMO ORDER LIMIT REACHED: {demo_order_attempts}/{args.max_demo_orders}; continuing position management only.")
                    next_full_scan = time.monotonic() + args.interval_seconds
                else:
                    try:
                        attempted = run_cycle(public, private, ledger, enable_orders=enabled,
                              max_new_orders=(remaining_demo_order_budget(args.max_demo_orders, demo_order_attempts)
                                              if enabled and args.max_demo_orders > 0 else None),
                              max_demo_notional_usdt=args.max_demo_notional_usdt,
                              blocked_symbols=blocked_symbols,
                              owned_directions=owned_directions,
                              trailing_armed=trailing_armed,
                              position_state_path=args.position_state_file,
                              pending_entries=pending_entries,
                              pending_entry_state_path=args.pending_entry_state_file,
                              profit_lock_state=profit_lock_state,
                              profit_lock_state_path=args.profit_lock_state_file,
                              strategy_context=strategy_context,
                              strategy_context_path=DEFAULT_STRATEGY_CONTEXT)
                        demo_order_attempts += attempted
                    except (OSError, ValueError, RuntimeError) as exc:
                        # Fail closed for this cycle; never retry an ambiguous order POST.
                        print(f"CYCLE ERROR (no blind order retry): {type(exc).__name__}: {exc}")
                        # Pending-entry intent is durable; conservatively consume the
                        # one-order budget after any uncertain cycle failure.
                        if enabled and args.max_demo_orders > 0:
                            demo_order_attempts = args.max_demo_orders
                    cycles += 1
                    next_full_scan = time.monotonic() + args.interval_seconds
            else:
                try:
                    run_position_management_cycle(
                        public, private, owned_directions, trailing_armed,
                        args.position_state_file, profit_lock_state,
                        args.profit_lock_state_file, enable_orders=enabled,
                        strategy_context=strategy_context,
                        strategy_context_path=DEFAULT_STRATEGY_CONTEXT,
                    )
                except (OSError, ValueError, RuntimeError) as exc:
                    print(f"POSITION CHECK ERROR (no blind order retry): {type(exc).__name__}: {exc}")
            remaining = (deadline - time.monotonic()) if deadline is not None else float('inf')
            until_scan = max(0.0, next_full_scan - time.monotonic())
            if remaining > 0 and until_scan > 0:
                time.sleep(min(args.position_check_interval_seconds, until_scan, remaining))
    except KeyboardInterrupt:
        print("STOP REQUESTED: stopping new scans and entering safe position drain.")
    # The scan duration limits NEW entries, not the lifetime of open risk.
    # After the entry window closes, keep managing bot-owned positions until the
    # exchange confirms they are flat. Exchange-side MarkPrice SL/TP remains the
    # independent protection if the process is interrupted.
    if enabled and (owned_directions or pending_entries):
        print("ENTRY WINDOW ENDED: no new entries; reconciling pending orders and draining bot-owned positions.")
        while owned_directions or pending_entries:
            try:
                if pending_entries:
                    # Reconcile durable orderLinkId intents after ambiguous POSTs.
                    # A zero entry budget prevents any fresh order submission.
                    run_cycle(
                        public, private, ledger, enable_orders=True,
                        max_new_orders=0,
                        max_demo_notional_usdt=args.max_demo_notional_usdt,
                        blocked_symbols=blocked_symbols,
                        owned_directions=owned_directions,
                        trailing_armed=trailing_armed,
                        position_state_path=args.position_state_file,
                        pending_entries=pending_entries,
                        pending_entry_state_path=args.pending_entry_state_file,
                        profit_lock_state=profit_lock_state,
                        profit_lock_state_path=args.profit_lock_state_file,
                    )
                else:
                    run_position_management_cycle(
                        public, private, owned_directions, trailing_armed,
                        args.position_state_file, profit_lock_state,
                        args.profit_lock_state_file, enable_orders=True,
                    )
            except (OSError, ValueError, RuntimeError) as exc:
                print(f"SHUTDOWN RECONCILIATION ERROR: {type(exc).__name__}: {exc}; retrying safely.")
            if owned_directions or pending_entries:
                time.sleep(args.position_check_interval_seconds)
        print("SHUTDOWN DRAIN COMPLETE: no pending entries and all bot-owned positions confirmed flat.")
    print(f"Stopped cleanly after {cycles} entry cycles.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
