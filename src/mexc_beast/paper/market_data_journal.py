from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from decimal import Decimal, InvalidOperation
from typing import Any, Iterator

from mexc_beast.market.order_book import OrderBook


class MarketDataJournalError(ValueError):
    """Raised when a market-data journal record or configuration is invalid."""


class MarketDataJournal:
    """Bounded JSONL journal of synchronized public order-book snapshots.

    Each record is a self-contained snapshot, so replay never depends on a
    missing earlier delta. Rotation is bounded by both file count and bytes.
    The journal is observational: a write failure must not alter trading logic.
    """

    def __init__(
        self,
        path: str | Path,
        *,
        max_bytes: int = 5_000_000,
        max_files: int = 4,
        levels: int = 20,
        min_interval_ms: int = 250,
    ) -> None:
        if max_bytes < 1024:
            raise ValueError("max_bytes must be at least 1024")
        if not 1 <= max_files <= 20:
            raise ValueError("max_files must be between 1 and 20")
        if not 1 <= levels <= 100:
            raise ValueError("levels must be between 1 and 100")
        if min_interval_ms < 0:
            raise ValueError("min_interval_ms cannot be negative")
        self.path = Path(path)
        self.max_bytes = int(max_bytes)
        self.max_files = int(max_files)
        self.levels = int(levels)
        self.min_interval_ms = int(min_interval_ms)
        self._last_record_ms: dict[str, int] = {}
        self._lock = threading.RLock()

    def record_book(self, book: OrderBook, *, source: str) -> None:
        if source not in {"websocket", "rest"}:
            raise MarketDataJournalError("source must be websocket or rest")
        if not book.synchronized or book.version is None:
            raise MarketDataJournalError("cannot journal an unsynchronized order book")
        if book.received_at_ms is None or book.exchange_timestamp_ms is None:
            raise MarketDataJournalError("order book timestamps are required")
        bids = sorted(book.bids.items(), reverse=True)[: self.levels]
        asks = sorted(book.asks.items())[: self.levels]
        record = {
            "schema": 1,
            "type": "order_book_snapshot",
            "source": source,
            "symbol": book.symbol,
            "version": book.version,
            "exchange_timestamp_ms": book.exchange_timestamp_ms,
            "received_at_ms": book.received_at_ms,
            "bids": [[str(price), str(size)] for price, size in bids],
            "asks": [[str(price), str(size)] for price, size in asks],
        }
        try:
            encoded = (
                json.dumps(record, separators=(",", ":"), sort_keys=True, allow_nan=False)
                + "\n"
            ).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise MarketDataJournalError("market-data record is not serializable") from exc
        if len(encoded) > self.max_bytes:
            raise MarketDataJournalError("single journal record exceeds max_bytes")
        with self._lock:
            previous = self._last_record_ms.get(book.symbol)
            if previous is not None and book.received_at_ms - previous < self.min_interval_ms:
                return
            self.path.parent.mkdir(parents=True, exist_ok=True)
            current_size = self.path.stat().st_size if self.path.exists() else 0
            if current_size + len(encoded) > self.max_bytes:
                self._rotate()
            # One unbuffered append keeps the callback short; a truncated final
            # line after a process crash is safely ignored by iter_records().
            with self.path.open("ab", buffering=0) as handle:
                handle.write(encoded)
            self._last_record_ms[book.symbol] = book.received_at_ms

    def _rotate(self) -> None:
        if self.max_files == 1:
            if self.path.exists():
                self.path.unlink()
            return
        oldest = self.path.with_name(self.path.name + f".{self.max_files - 1}")
        if oldest.exists():
            oldest.unlink()
        for index in range(self.max_files - 2, 0, -1):
            source = self.path.with_name(self.path.name + f".{index}")
            target = self.path.with_name(self.path.name + f".{index + 1}")
            if source.exists():
                os.replace(source, target)
        if self.path.exists():
            os.replace(self.path, self.path.with_name(self.path.name + ".1"))

    @staticmethod
    def iter_records(path: str | Path) -> Iterator[dict[str, Any]]:
        """Read one journal segment; ignore only a truncated final line."""
        source = Path(path)
        if not source.exists():
            return
        with source.open("rb") as handle:
            lines = handle.readlines()
        for index, raw in enumerate(lines):
            if not raw.endswith(b"\n") and index == len(lines) - 1:
                break
            try:
                record = json.loads(raw)
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise MarketDataJournalError(
                    f"invalid journal record at line {index + 1}"
                ) from exc
            if (
                not isinstance(record, dict)
                or record.get("schema") != 1
                or record.get("type") != "order_book_snapshot"
                or not isinstance(record.get("symbol"), str)
                or not record.get("symbol")
                or record.get("source") not in {"websocket", "rest"}
                or not isinstance(record.get("bids"), list)
                or not isinstance(record.get("asks"), list)
            ):
                raise MarketDataJournalError(
                    f"unsupported journal record at line {index + 1}"
                )
            try:
                version = int(record["version"])
                received_at_ms = int(record["received_at_ms"])
                exchange_timestamp_ms = int(record["exchange_timestamp_ms"])
            except (KeyError, TypeError, ValueError) as exc:
                raise MarketDataJournalError(
                    f"invalid journal timestamps/version at line {index + 1}"
                ) from exc
            if version < 0 or received_at_ms <= 0 or exchange_timestamp_ms <= 0:
                raise MarketDataJournalError(
                    f"journal timestamps/version out of range at line {index + 1}"
                )
            for side in ("bids", "asks"):
                for level in record[side]:
                    if not isinstance(level, list) or len(level) != 2:
                        raise MarketDataJournalError(
                            f"invalid {side} level at line {index + 1}"
                        )
                    try:
                        price, quantity = (Decimal(str(value)) for value in level)
                    except (InvalidOperation, TypeError, ValueError) as exc:
                        raise MarketDataJournalError(
                            f"invalid {side} decimal at line {index + 1}"
                        ) from exc
                    if not price.is_finite() or not quantity.is_finite() or price <= 0 or quantity < 0:
                        raise MarketDataJournalError(
                            f"{side} level out of range at line {index + 1}"
                        )
            yield record

    @classmethod
    def replay(cls, paths: list[str | Path]) -> Iterator[dict[str, Any]]:
        """Yield validated records in the caller-supplied chronological order."""
        for path in paths:
            yield from cls.iter_records(path)
