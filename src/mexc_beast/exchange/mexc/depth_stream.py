from __future__ import annotations

import json
import queue
import random
import re
import threading
import time
from dataclasses import dataclass, field, replace
from typing import Any, Callable

from mexc_beast.exchange.mexc.public_client import MexcPublicClient
from mexc_beast.market.order_book import OrderBook

DEFAULT_WS_URL = "wss://contract.mexc.com/edge"
_SYMBOL_RE = re.compile(r"^[A-Z0-9]{2,30}_[A-Z0-9]{2,20}$")


class MexcStreamError(RuntimeError):
    """Raised when the public MEXC depth stream cannot be maintained."""


@dataclass(slots=True)
class StreamStats:
    symbols: list[str]
    messages_received: int = 0
    depth_updates_applied: int = 0
    duplicate_updates_ignored: int = 0
    book_resyncs: int = 0
    reconnects: int = 0
    malformed_messages: int = 0
    queue_overflows: int = 0
    errors: list[str] = field(default_factory=list)
    books: dict[str, OrderBook] = field(default_factory=dict)

    def summary(self) -> dict[str, Any]:
        return {
            "symbols": self.symbols,
            "messages_received": self.messages_received,
            "depth_updates_applied": self.depth_updates_applied,
            "duplicate_updates_ignored": self.duplicate_updates_ignored,
            "book_resyncs": self.book_resyncs,
            "reconnects": self.reconnects,
            "malformed_messages": self.malformed_messages,
            "queue_overflows": self.queue_overflows,
            "errors": self.errors[-10:],
            "books": {
                symbol: {
                    "synchronized": book.synchronized,
                    "version": book.version,
                    "fresh": book.is_fresh(int(time.time() * 1000)),
                    "best_bid": str(book.best_bid[0]) if book.best_bid else None,
                    "best_ask": str(book.best_ask[0]) if book.best_ask else None,
                    "invalid_reason": book.invalid_reason,
                }
                for symbol, book in self.books.items()
            },
        }


class MexcDepthStream:
    """Read-only MEXC Futures depth stream with bounded buffering and fail-closed books."""

    def __init__(
        self,
        client: MexcPublicClient,
        symbols: list[str],
        ws_url: str = DEFAULT_WS_URL,
        stale_after_ms: int = 3_000,
        queue_size: int = 5_000,
        heartbeat_seconds: float = 15.0,
        connect_timeout_seconds: float = 10.0,
        reconnect_base_seconds: float = 1.0,
        reconnect_max_seconds: float = 30.0,
    ) -> None:
        normalized = list(dict.fromkeys(symbol.strip().upper() for symbol in symbols))
        if not normalized or any(not _SYMBOL_RE.fullmatch(s) for s in normalized):
            raise ValueError("Provide one or more valid MEXC symbols, e.g. BTC_USDT")
        if len(normalized) > 20:
            raise ValueError("At most 20 symbols may be streamed in one connection")
        if queue_size < 1:
            raise ValueError("queue_size must be positive")
        self.client = client
        self.symbols = normalized
        self.ws_url = ws_url
        self.stale_after_ms = stale_after_ms
        self.queue_size = queue_size
        self.heartbeat_seconds = heartbeat_seconds
        self.connect_timeout_seconds = connect_timeout_seconds
        self.reconnect_base_seconds = reconnect_base_seconds
        self.reconnect_max_seconds = reconnect_max_seconds

    def run(
        self,
        duration_seconds: float,
        max_reconnects: int = 5,
        *,
        on_book_update: Callable[[OrderBook], None] | None = None,
        stop_event: threading.Event | None = None,
    ) -> StreamStats:
        if duration_seconds <= 0:
            raise ValueError("duration_seconds must be positive")
        if max_reconnects < 0:
            raise ValueError("max_reconnects cannot be negative")
        try:
            import websocket
        except ImportError as exc:
            raise MexcStreamError(
                "Missing websocket-client dependency; run: python -m pip install -e ."
            ) from exc

        stats = StreamStats(symbols=self.symbols)
        deadline = time.monotonic() + duration_seconds
        reconnect_attempt = 0

        while time.monotonic() < deadline and not (stop_event and stop_event.is_set()):
            incoming: queue.Queue[str] = queue.Queue(maxsize=self.queue_size)
            opened = threading.Event()
            closed = threading.Event()
            overflowed = threading.Event()
            callback_errors: list[str] = []

            def on_open(ws: Any) -> None:
                try:
                    for symbol in self.symbols:
                        ws.send(json.dumps({
                            "method": "sub.depth",
                            "param": {"symbol": symbol, "compress": False},
                        }))
                    opened.set()
                except Exception as exc:  # callback boundary
                    callback_errors.append(f"subscribe: {exc}")
                    closed.set()
                    ws.close()

            def on_message(ws: Any, message: Any) -> None:
                try:
                    if isinstance(message, bytes):
                        message = message.decode("utf-8")
                    incoming.put_nowait(str(message))
                except queue.Full:
                    overflowed.set()
                    closed.set()
                    ws.close()
                except (UnicodeDecodeError, TypeError, ValueError) as exc:
                    callback_errors.append(f"message decode: {exc}")

            def on_error(ws: Any, error: Any) -> None:
                callback_errors.append(str(error))
                closed.set()

            def on_close(ws: Any, status_code: Any, message: Any) -> None:
                closed.set()

            app = websocket.WebSocketApp(
                self.ws_url,
                on_open=on_open,
                on_message=on_message,
                on_error=on_error,
                on_close=on_close,
            )
            worker = threading.Thread(
                target=lambda: app.run_forever(ping_interval=0),
                name="mexc-depth-ws",
                daemon=True,
            )
            worker.start()

            open_deadline = time.monotonic() + self.connect_timeout_seconds
            while (not opened.is_set() and time.monotonic() < open_deadline
                   and not (stop_event and stop_event.is_set())):
                opened.wait(0.25)
            if not opened.is_set() or (stop_event and stop_event.is_set()):
                app.close()
                worker.join(timeout=2)
                if stop_event and stop_event.is_set():
                    break
                stats.errors.extend(callback_errors or ["WebSocket open timeout"])
                if not self._can_reconnect(reconnect_attempt, max_reconnects, deadline):
                    break
                reconnect_attempt += 1
                stats.reconnects += 1
                self._backoff(reconnect_attempt, deadline, stop_event)
                continue

            # Subscribe first, then snapshot. Updates arriving during REST snapshot
            # retrieval remain buffered and are reconciled against the snapshot version.
            try:
                for index, symbol in enumerate(self.symbols):
                    snapshot = self.client.get_order_book_depth(symbol, limit=1000)
                    book = OrderBook(symbol, stale_after_ms=self.stale_after_ms)
                    book.load_snapshot(snapshot, received_at_ms=int(time.time() * 1000))
                    stats.books[symbol] = book
                    if on_book_update is not None:
                        try:
                            on_book_update(book)
                        except Exception as exc:
                            stats.errors.append(f"{symbol} book callback failed: {exc}")
                    if index + 1 < len(self.symbols):
                        if stop_event is not None:
                            stop_event.wait(1.10)
                        else:
                            time.sleep(1.10)  # conservative pacing; shared client limiter is authoritative
            except Exception as exc:
                stats.errors.append(f"snapshot initialization: {exc}")
                app.close()
                worker.join(timeout=2)
                if not self._can_reconnect(reconnect_attempt, max_reconnects, deadline):
                    break
                reconnect_attempt += 1
                stats.reconnects += 1
                self._backoff(reconnect_attempt, deadline, stop_event)
                continue

            last_heartbeat = time.monotonic()
            last_depth_message = time.monotonic()
            connection_failed = False

            while (time.monotonic() < deadline and not closed.is_set()
                   and not (stop_event and stop_event.is_set())):
                now = time.monotonic()
                if now - last_heartbeat >= self.heartbeat_seconds:
                    try:
                        app.send(json.dumps({"method": "ping"}))
                    except Exception as exc:
                        stats.errors.append(f"heartbeat: {exc}")
                        connection_failed = True
                        break
                    last_heartbeat = now

                if now - last_depth_message > self.stale_after_ms / 1000:
                    stats.errors.append("depth stream freshness timeout")
                    connection_failed = True
                    break

                try:
                    raw = incoming.get(timeout=0.25)
                except queue.Empty:
                    continue

                stats.messages_received += 1
                try:
                    payload = json.loads(raw)
                except (json.JSONDecodeError, TypeError):
                    stats.malformed_messages += 1
                    continue
                if not isinstance(payload, dict):
                    stats.malformed_messages += 1
                    continue
                channel = payload.get("channel")
                if channel == "pong" or channel in ("rs.sub.depth", "rs.error"):
                    if channel == "rs.error":
                        stats.errors.append(f"subscription error: {payload.get('data')}")
                    continue
                if channel != "push.depth":
                    continue

                symbol = payload.get("symbol")
                if symbol not in stats.books:
                    stats.malformed_messages += 1
                    continue
                last_depth_message = time.monotonic()
                book = stats.books[symbol]
                received_ms = int(time.time() * 1000)
                result = book.apply_delta(payload, received_at_ms=received_ms)
                if result.applied:
                    stats.depth_updates_applied += 1
                    if on_book_update is not None:
                        try:
                            on_book_update(book)
                        except Exception as exc:
                            stats.errors.append(f"{symbol} book callback failed: {exc}")
                elif result.reason == "DUPLICATE_OR_OLD":
                    stats.duplicate_updates_ignored += 1
                else:
                    # A gap or malformed update invalidates the local book. Rebuild
                    # from a fresh snapshot; never expose the invalid book as usable.
                    stats.book_resyncs += 1
                    try:
                        snapshot = self.client.get_order_book_depth(symbol, limit=1000)
                        book.load_snapshot(snapshot, received_at_ms=int(time.time() * 1000))
                        if on_book_update is not None:
                            try:
                                on_book_update(book)
                            except Exception as callback_exc:
                                stats.errors.append(f"{symbol} resync callback failed: {callback_exc}")
                    except Exception as exc:
                        stats.errors.append(f"{symbol} resnapshot failed: {exc}")
                        connection_failed = True
                        break

            if overflowed.is_set():
                stats.queue_overflows += 1
                stats.errors.append("bounded message queue overflow; reconnect required")
                connection_failed = True
            stats.errors.extend(callback_errors)
            app.close()
            worker.join(timeout=2)

            if time.monotonic() >= deadline or (stop_event and stop_event.is_set()):
                break
            if not connection_failed and closed.is_set():
                stats.errors.append("WebSocket connection closed")
            if not self._can_reconnect(reconnect_attempt, max_reconnects, deadline):
                break
            reconnect_attempt += 1
            stats.reconnects += 1
            self._backoff(reconnect_attempt, deadline, stop_event)

        return stats

    @staticmethod
    def _can_reconnect(attempts: int, maximum: int, deadline: float) -> bool:
        return attempts < maximum and time.monotonic() < deadline

    def _backoff(self, attempt: int, deadline: float, stop_event: threading.Event | None = None) -> None:
        ceiling = min(
            self.reconnect_max_seconds,
            self.reconnect_base_seconds * (2 ** max(0, attempt - 1)),
        )
        delay = random.uniform(ceiling * 0.5, ceiling)
        wait_for = min(delay, max(0.0, deadline - time.monotonic()))
        if stop_event is not None:
            stop_event.wait(wait_for)
        else:
            time.sleep(wait_for)


class MexcDepthBookFeed:
    """Restartable read-only depth feed exposing detached fresh book snapshots."""

    def __init__(self, client: MexcPublicClient, *, stale_after_ms: int = 2_000,
                 on_book_update: Callable[[OrderBook], None] | None = None) -> None:
        if stale_after_ms < 250:
            raise ValueError("stale_after_ms must be at least 250")
        self.client = client
        self.stale_after_ms = stale_after_ms
        self.on_book_update = on_book_update
        self._lock = threading.RLock()
        self._books: dict[str, OrderBook] = {}
        self._symbols: tuple[str, ...] = ()
        self._stop: threading.Event | None = None
        self._thread: threading.Thread | None = None
        self._last_error: str | None = None

    @property
    def symbols(self) -> tuple[str, ...]:
        with self._lock:
            return self._symbols

    @property
    def last_error(self) -> str | None:
        with self._lock:
            return self._last_error

    def _store_book(self, book: OrderBook) -> None:
        snapshot = replace(book, bids=dict(book.bids), asks=dict(book.asks))
        with self._lock:
            self._books[book.symbol] = snapshot
        if self.on_book_update is not None:
            try:
                self.on_book_update(snapshot)
            except Exception as exc:  # callback boundary; never invalidate a valid book
                with self._lock:
                    self._last_error = f"book callback failed: {type(exc).__name__}: {exc}"

    def get_book(self, symbol: str, *, now_ms: int | None = None) -> OrderBook | None:
        timestamp = int(time.time() * 1000) if now_ms is None else int(now_ms)
        with self._lock:
            book = self._books.get(symbol.upper())
            if book is None or not book.is_fresh(timestamp):
                return None
            return replace(book, bids=dict(book.bids), asks=dict(book.asks))

    def set_symbols(self, symbols: list[str]) -> None:
        normalized = tuple(dict.fromkeys(item.strip().upper() for item in symbols))
        if not normalized:
            self.close()
            return
        stream = MexcDepthStream(self.client, list(normalized),
            stale_after_ms=self.stale_after_ms, heartbeat_seconds=10.0,
            connect_timeout_seconds=5.0, reconnect_base_seconds=0.5,
            reconnect_max_seconds=8.0)
        with self._lock:
            if normalized == self._symbols and self._thread is not None and self._thread.is_alive():
                return
            old_stop, old_thread = self._stop, self._thread
            if old_stop is not None:
                old_stop.set()
        if old_thread is not None:
            old_thread.join(timeout=5.0)
            if old_thread.is_alive():
                raise MexcStreamError("previous depth feed did not stop; refusing parallel streams")
        stop = threading.Event()
        def run() -> None:
            try:
                stats = stream.run(duration_seconds=86_400.0, max_reconnects=10_000,
                    on_book_update=self._store_book, stop_event=stop)
                with self._lock:
                    if stats.errors:
                        self._last_error = '; '.join(stats.errors[-3:])
            except Exception as exc:
                with self._lock:
                    self._last_error = f'{type(exc).__name__}: {exc}'
        thread = threading.Thread(target=run, name='mexc-paper-entry-depth-ws', daemon=True)
        with self._lock:
            for symbol in set(self._symbols) - set(normalized):
                self._books.pop(symbol, None)
            self._symbols = normalized
            self._stop = stop
            self._thread = thread
            self._last_error = None
        thread.start()

    def close(self, timeout_seconds: float = 5.0) -> None:
        with self._lock:
            stop, thread = self._stop, self._thread
            if stop is not None:
                stop.set()
        if thread is not None:
            thread.join(timeout=timeout_seconds)
        with self._lock:
            if thread is None or not thread.is_alive():
                self._thread = None
                self._stop = None
                self._symbols = ()
                self._books.clear()
