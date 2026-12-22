from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any


ZERO = Decimal("0")


class OrderBookError(ValueError):
    """Raised when an order-book snapshot is malformed or inconsistent."""


def _decimal(value: object, field_name: str) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise OrderBookError(f"Invalid {field_name}: {value!r}") from exc
    if not result.is_finite():
        raise OrderBookError(f"Non-finite {field_name}")
    return result


def _levels(raw: object, side: str) -> dict[Decimal, Decimal]:
    if not isinstance(raw, list):
        raise OrderBookError(f"{side} must be a list")
    result: dict[Decimal, Decimal] = {}
    for row in raw:
        if not isinstance(row, (list, tuple)) or len(row) < 2:
            raise OrderBookError(f"Malformed {side} level: {row!r}")
        price = _decimal(row[0], f"{side} price")
        quantity = _decimal(row[2] if len(row) >= 3 else row[1], f"{side} quantity")
        if price <= ZERO or quantity < ZERO:
            raise OrderBookError(f"Non-positive price or negative {side} quantity")
        if quantity > ZERO:
            result[price] = quantity
    return result


@dataclass(frozen=True, slots=True)
class BookUpdate:
    applied: bool
    reason: str
    version: int


@dataclass(slots=True)
class OrderBook:
    """Conservative local MEXC Futures book.

    A sequence gap invalidates the book. The caller must fetch a fresh REST
    snapshot before accepting further deltas.
    """

    symbol: str
    stale_after_ms: int = 3_000
    bids: dict[Decimal, Decimal] = field(default_factory=dict)
    asks: dict[Decimal, Decimal] = field(default_factory=dict)
    version: int | None = None
    exchange_timestamp_ms: int | None = None
    received_at_ms: int | None = None
    synchronized: bool = False
    invalid_reason: str | None = "NO_SNAPSHOT"

    def load_snapshot(self, payload: dict[str, Any], received_at_ms: int) -> None:
        data = payload.get("data", payload)
        if not isinstance(data, dict):
            raise OrderBookError("Snapshot data must be an object")
        payload_symbol = payload.get("symbol") or data.get("symbol")
        if payload_symbol and payload_symbol != self.symbol:
            raise OrderBookError(
                f"Snapshot symbol mismatch: expected {self.symbol}, got {payload_symbol}"
            )
        version = data.get("version")
        timestamp = data.get("timestamp") or data.get("ts") or data.get("cts")
        try:
            version = int(version)
            timestamp = int(timestamp)
        except (TypeError, ValueError) as exc:
            raise OrderBookError("Snapshot requires integer version and timestamp") from exc
        if version < 0 or timestamp <= 0:
            raise OrderBookError("Snapshot version/timestamp is out of range")
        bids = _levels(data.get("bids"), "bids")
        asks = _levels(data.get("asks"), "asks")
        self._validate_uncrossed(bids, asks)

        self.bids = bids
        self.asks = asks
        self.version = version
        self.exchange_timestamp_ms = timestamp
        self.received_at_ms = int(received_at_ms)
        self.synchronized = True
        self.invalid_reason = None

    def apply_delta(self, payload: dict[str, Any], received_at_ms: int) -> BookUpdate:
        if not self.synchronized or self.version is None:
            return self._invalidate("NO_VALID_SNAPSHOT")
        data = payload.get("data", payload)
        if not isinstance(data, dict):
            return self._invalidate("MALFORMED_DELTA")
        payload_symbol = payload.get("symbol") or data.get("symbol")
        if payload_symbol and payload_symbol != self.symbol:
            return self._invalidate("SYMBOL_MISMATCH")

        try:
            end = int(data.get("end", data.get("version")))
            begin_value = data.get("begin")
            begin = int(begin_value) if begin_value is not None else end
            timestamp_value = data.get("cts") or data.get("ts") or data.get("timestamp")
            timestamp = int(timestamp_value) if timestamp_value is not None else int(received_at_ms)
        except (TypeError, ValueError):
            return self._invalidate("MALFORMED_SEQUENCE")

        if end <= self.version:
            return BookUpdate(False, "DUPLICATE_OR_OLD", self.version)
        expected = self.version + 1
        if begin > expected or end < expected or end < begin:
            return self._invalidate(
                f"SEQUENCE_GAP expected_version={expected} range={begin}-{end}"
            )

        try:
            next_bids = dict(self.bids)
            next_asks = dict(self.asks)
            self._apply_side(next_bids, data.get("bids"), "bids")
            self._apply_side(next_asks, data.get("asks"), "asks")
            self._validate_uncrossed(next_bids, next_asks)
        except OrderBookError as exc:
            return self._invalidate(f"INVALID_DELTA: {exc}")

        self.bids = next_bids
        self.asks = next_asks
        self.version = end
        self.exchange_timestamp_ms = timestamp
        self.received_at_ms = int(received_at_ms)
        return BookUpdate(True, "APPLIED", end)

    @staticmethod
    def _apply_side(
        side_book: dict[Decimal, Decimal], raw: object, side_name: str
    ) -> None:
        if raw is None:
            return
        if not isinstance(raw, list):
            raise OrderBookError(f"{side_name} delta must be a list")
        for row in raw:
            if not isinstance(row, (list, tuple)) or len(row) < 2:
                raise OrderBookError(f"Malformed {side_name} delta level")
            price = _decimal(row[0], f"{side_name} price")
            quantity = _decimal(row[2] if len(row) >= 3 else row[1], f"{side_name} quantity")
            if price <= ZERO or quantity < ZERO:
                raise OrderBookError(f"Invalid {side_name} delta level")
            if quantity == ZERO:
                side_book.pop(price, None)
            else:
                side_book[price] = quantity

    @staticmethod
    def _validate_uncrossed(
        bids: dict[Decimal, Decimal], asks: dict[Decimal, Decimal]
    ) -> None:
        if bids and asks and max(bids) >= min(asks):
            raise OrderBookError("Crossed or locked order book")

    def _invalidate(self, reason: str) -> BookUpdate:
        self.synchronized = False
        self.invalid_reason = reason
        return BookUpdate(False, reason, self.version or 0)

    def is_fresh(self, now_ms: int) -> bool:
        return (
            self.synchronized
            and self.received_at_ms is not None
            and 0 <= int(now_ms) - self.received_at_ms <= self.stale_after_ms
        )

    @property
    def best_bid(self) -> tuple[Decimal, Decimal] | None:
        if not self.bids:
            return None
        price = max(self.bids)
        return price, self.bids[price]

    @property
    def best_ask(self) -> tuple[Decimal, Decimal] | None:
        if not self.asks:
            return None
        price = min(self.asks)
        return price, self.asks[price]

    @property
    def mid_price(self) -> Decimal | None:
        bid, ask = self.best_bid, self.best_ask
        if bid is None or ask is None:
            return None
        return (bid[0] + ask[0]) / Decimal("2")
