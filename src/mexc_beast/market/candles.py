from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable


INTERVAL_SECONDS = {
    "Min1": 60,
    "Min5": 300,
    "Min15": 900,
    "Min30": 1800,
    "Min60": 3600,
    "Hour4": 14400,
    "Hour8": 28800,
    "Day1": 86400,
    "Week1": 604800,
}
MOMENTUM_INTERVALS = ("Min1", "Min5", "Min15", "Min60")


class CandleDataError(ValueError):
    """Raised when an exchange candle payload is malformed."""


@dataclass(frozen=True, slots=True)
class Candle:
    symbol: str
    interval: str
    timestamp: int
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    amount: Decimal | None = None

    @property
    def close_timestamp(self) -> int:
        return self.timestamp + INTERVAL_SECONDS[self.interval]


@dataclass(frozen=True, slots=True)
class CandleQuality:
    valid: bool
    count: int
    closed_count: int
    gaps: int
    duplicates: int
    out_of_order: int
    incomplete: int
    stale: bool
    issues: tuple[str, ...]


def _decimal(value: object, field: str) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise CandleDataError(f"Invalid candle {field}: {value!r}") from exc
    if not result.is_finite():
        raise CandleDataError(f"Non-finite candle {field}")
    return result


def parse_mexc_klines(symbol: str, interval: str, payload: object) -> list[Candle]:
    """Parse MEXC's columnar K-line response without silently sorting it."""
    if interval not in INTERVAL_SECONDS:
        raise CandleDataError(f"Unsupported interval: {interval}")
    if not symbol or any(ch not in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_" for ch in symbol):
        raise CandleDataError("Invalid MEXC contract symbol")
    data: Any = payload.get("data", payload) if isinstance(payload, dict) else payload
    if not isinstance(data, dict):
        raise CandleDataError("K-line data must be an object")
    fields = ("time", "open", "high", "low", "close", "vol")
    columns = {name: data.get(name) for name in fields}
    if any(not isinstance(value, list) for value in columns.values()):
        raise CandleDataError("K-line response is missing one or more array fields")
    lengths = {len(value) for value in columns.values()}
    if len(lengths) != 1:
        raise CandleDataError("K-line columns have inconsistent lengths")
    amount_values = data.get("amount")
    if amount_values is not None and (
        not isinstance(amount_values, list) or len(amount_values) != len(columns["time"])
    ):
        raise CandleDataError("K-line amount column has inconsistent length")

    result: list[Candle] = []
    for index in range(len(columns["time"])):
        try:
            timestamp = int(columns["time"][index])
        except (TypeError, ValueError) as exc:
            raise CandleDataError(f"Invalid candle timestamp at row {index}") from exc
        if timestamp <= 0:
            raise CandleDataError(f"Invalid candle timestamp at row {index}")
        opened = _decimal(columns["open"][index], "open")
        high = _decimal(columns["high"][index], "high")
        low = _decimal(columns["low"][index], "low")
        close = _decimal(columns["close"][index], "close")
        volume = _decimal(columns["vol"][index], "volume")
        amount = _decimal(amount_values[index], "amount") if amount_values is not None else None
        if min(opened, high, low, close) <= 0 or volume < 0 or (amount is not None and amount < 0):
            raise CandleDataError(f"Non-positive OHLC or negative volume at row {index}")
        if high < max(opened, close, low) or low > min(opened, close, high):
            raise CandleDataError(f"Inconsistent OHLC range at row {index}")
        result.append(Candle(symbol, interval, timestamp, opened, high, low, close, volume, amount))
    return result


def assess_candle_quality(
    candles: Iterable[Candle], *, now_seconds: int, max_age_seconds: int = 180,
    require_closed: bool = True,
) -> CandleQuality:
    rows = list(candles)
    issues: list[str] = []
    if not rows:
        return CandleQuality(False, 0, 0, 0, 0, 0, 0, True, ("NO_CANDLES",))
    interval = rows[0].interval
    if any(row.interval != interval or row.symbol != rows[0].symbol for row in rows):
        issues.append("MIXED_SYMBOL_OR_INTERVAL")
    step = INTERVAL_SECONDS[interval]
    if any(row.timestamp % step != 0 for row in rows):
        issues.append("MISALIGNED_CANDLES")
    duplicates = out_of_order = gaps = 0
    for previous, current in zip(rows, rows[1:]):
        delta = current.timestamp - previous.timestamp
        if delta == 0:
            duplicates += 1
        elif delta < 0:
            out_of_order += 1
        elif delta > step:
            gaps += max(1, (delta + step - 1) // step - 1)
    if duplicates:
        issues.append("DUPLICATE_CANDLES")
    if out_of_order:
        issues.append("OUT_OF_ORDER_CANDLES")
    if gaps:
        issues.append("CANDLE_GAPS")
    if any(row.timestamp > now_seconds for row in rows):
        issues.append("FUTURE_CANDLES")
    incomplete = sum(1 for row in rows if row.close_timestamp > now_seconds)
    closed = [row for row in rows if row.close_timestamp <= now_seconds]
    if require_closed and incomplete:
        issues.append("INCOMPLETE_LAST_CANDLE")
    stale = not closed or now_seconds - closed[-1].close_timestamp > max_age_seconds
    if stale:
        issues.append("STALE_CANDLES")
    valid = not issues
    return CandleQuality(valid, len(rows), len(closed), gaps, duplicates, out_of_order,
                         incomplete, stale, tuple(issues))


def resample_candles(candles: Iterable[Candle], target_interval: str) -> list[Candle]:
    """Aggregate contiguous one-minute candles into complete larger bars only."""
    if target_interval not in {"Min5", "Min15", "Min30", "Min60"}:
        raise CandleDataError("Target interval must be Min5, Min15, Min30 or Min60")
    rows = list(candles)
    if any(row.interval != "Min1" for row in rows):
        raise CandleDataError("Resampling requires Min1 source candles")
    if not rows:
        return []
    target = INTERVAL_SECONDS[target_interval]
    groups: dict[int, list[Candle]] = {}
    for row in rows:
        bucket = row.timestamp - row.timestamp % target
        groups.setdefault(bucket, []).append(row)
    result: list[Candle] = []
    for bucket, group in sorted(groups.items()):
        group.sort(key=lambda row: row.timestamp)
        expected = target // 60
        if len(group) != expected or [r.timestamp for r in group] != list(range(bucket, bucket + target, 60)):
            continue
        result.append(Candle(
            group[0].symbol, target_interval, bucket, group[0].open,
            max(row.high for row in group), min(row.low for row in group),
            group[-1].close, sum((row.volume for row in group), Decimal("0")),
            sum((row.amount or Decimal("0") for row in group), Decimal("0"))
            if any(row.amount is not None for row in group) else None,
        ))
    return result
