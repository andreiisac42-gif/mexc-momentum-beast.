from __future__ import annotations

import threading
import time
from decimal import Decimal
from pathlib import Path
from typing import Callable

from mexc_beast.exchange.mexc.contract_specs import ContractSpecError, MexcContractSpec
from mexc_beast.exchange.mexc.depth_stream import MexcDepthStream, MexcStreamError
from mexc_beast.exchange.mexc.public_client import MexcPublicAPIError
from mexc_beast.market.candles import parse_mexc_klines
from mexc_beast.market.order_book import OrderBook, OrderBookError
from mexc_beast.paper.engine import PaperTradingEngine, build_execution_quote
from mexc_beast.paper.exits import ExitPolicy, evaluate_exit
from mexc_beast.paper.execution import PaperExecutionError
from mexc_beast.paper.portfolio import PortfolioError
from mexc_beast.paper.market_data_journal import MarketDataJournal, MarketDataJournalError
from mexc_beast.strategies.multitimeframe import evaluate_chart_reversal


class MexcPositionMonitor:
    """Continuously manage open paper positions from public depth updates.

    WebSocket depth is the primary source. A throttled REST snapshot fallback
    keeps exit evaluation alive when a symbol's stream is stale or disconnected.
    This component never submits exchange orders.
    """

    def __init__(
        self,
        client,
        engine: PaperTradingEngine,
        state_path: str | Path,
        *,
        stale_after_ms: int = 2_000,
        fallback_interval_seconds: float = 1.2,
        exit_policy: ExitPolicy = ExitPolicy(),
        hold_report_interval_seconds: float = 15.0,
        chart_refresh_interval_seconds: float = 15.0,
        on_message: Callable[[str], None] | None = None,
        journal: MarketDataJournal | None = None,
    ) -> None:
        if stale_after_ms < 250:
            raise ValueError("stale_after_ms must be at least 250")
        if fallback_interval_seconds <= 0:
            raise ValueError("fallback_interval_seconds must be positive")
        if hold_report_interval_seconds <= 0:
            raise ValueError("hold_report_interval_seconds must be positive")
        if chart_refresh_interval_seconds <= 0:
            raise ValueError("chart_refresh_interval_seconds must be positive")
        exit_policy.validate()
        self.client = client
        self.engine = engine
        self.state_path = Path(state_path)
        self.stale_after_ms = stale_after_ms
        self.fallback_interval_seconds = fallback_interval_seconds
        self.exit_policy = exit_policy
        self.hold_report_interval_seconds = hold_report_interval_seconds
        self.chart_refresh_interval_seconds = chart_refresh_interval_seconds
        self.on_message = on_message or (lambda message: None)
        self.journal = journal
        self._last_update_ms: dict[str, int] = {}
        self._last_fallback: dict[str, float] = {}
        self._last_hold_report: dict[str, float] = {}
        self._last_chart_check: dict[str, float] = {}
        self._chart_opposite: dict[str, bool] = {}
        self._chart_opposite_count: dict[str, int] = {}
        self._chart_position_ids: dict[str, str] = {}
        self._last_chart_refresh = 0.0
        self._specs: dict[str, MexcContractSpec] = {}
        self._lock = threading.RLock()
        self._last_save = 0.0
        self._fallback_cursor = 0

    def _manage_book(self, book: OrderBook) -> None:
        symbol = book.symbol
        now_ms = int(time.time() * 1000)
        with self._lock, self.engine._lock:
            position = next(
                (item for item in self.engine.portfolio.positions.values()
                 if item.symbol == symbol),
                None,
            )
            if position is None:
                return
            if self._chart_position_ids.get(symbol) != position.position_id:
                self._chart_position_ids[symbol] = position.position_id
                self._chart_opposite[symbol] = False
                self._chart_opposite_count[symbol] = 0
            spec = self._specs.get(symbol)
            if spec is None:
                self.on_message(f"MONITOR {symbol}: contract specification unavailable")
                return
            try:
                quote = build_execution_quote(book, spec, now_ms=now_ms)
                exits = self.engine.manage_exits(
                    {symbol: quote}, now_ms=now_ms,
                    policy=self.exit_policy,
                    opposite_signals={symbol: self._chart_opposite.get(symbol, False)},
                    position_ids={position.position_id},
                )
            except (ContractSpecError, OrderBookError, PaperExecutionError, PortfolioError) as exc:
                self.on_message(f"MONITOR {position.position_id} {symbol}: quote/exit error: {exc}")
                return
            first_update = symbol not in self._last_update_ms
            self._last_update_ms[symbol] = now_ms
            if first_update:
                self.on_message(f"POSITION MONITOR READY {symbol}: synchronized fresh depth book")
            for result in exits:
                if result.trade is not None:
                    self.engine.portfolio.save(self.state_path)
                    self.on_message(
                        f"MONITOR EXIT {result.position_id} {result.reason} "
                        f"leverage={result.trade.leverage}x "
                        f"margin={result.trade.margin_used:.4f} "
                        f"net={result.trade.net_pnl:.4f} USDT"
                    )
                elif result.reason != "HOLD":
                    self.on_message(f"MONITOR EXIT PENDING {result.position_id}: {result.reason}")
            if not exits:
                decision = evaluate_exit(position, now_ms=now_ms, policy=self.exit_policy)
                last_report = self._last_hold_report.get(position.position_id, 0.0)
                if time.monotonic() - last_report >= self.hold_report_interval_seconds:
                    pnl_pct = (
                        position.unrealized_pnl / position.entry_notional * Decimal("100")
                        if position.entry_notional else Decimal("0")
                    )
                    age_seconds = max(0, now_ms - position.opened_at_ms) // 1000
                    self.on_message(
                        f"MONITOR HOLD {position.position_id} {symbol}: {decision.reason} "
                        f"uPnL={position.unrealized_pnl:.4f} USDT "
                        f"move={pnl_pct:.3f}% age={age_seconds}s"
                    )
                    self._last_hold_report[position.position_id] = time.monotonic()

    def _refresh_chart_signal(self, symbol: str) -> None:
        """Refresh one-minute chart reversal state outside the WebSocket callback."""
        with self.engine._lock:
            position = next(
                (item for item in self.engine.portfolio.positions.values()
                 if item.symbol == symbol),
                None,
            )
        if position is None:
            self._chart_opposite[symbol] = False
            self._chart_opposite_count[symbol] = 0
            self._chart_position_ids.pop(symbol, None)
            return
        if self._chart_position_ids.get(symbol) != position.position_id:
            self._chart_opposite_count[symbol] = 0
            self._chart_opposite[symbol] = False
        self._chart_position_ids[symbol] = position.position_id
        try:
            payload = self.client.get_klines(symbol, "Min1")
            candles = parse_mexc_klines(symbol, "Min1", payload)
            opposite = evaluate_chart_reversal(
                symbol, candles, now_seconds=int(time.time()),
                position_direction=position.direction,
            )
            if opposite:
                self._chart_opposite_count[symbol] = self._chart_opposite_count.get(symbol, 0) + 1
            else:
                self._chart_opposite_count[symbol] = 0
            self._chart_opposite[symbol] = self._chart_opposite_count[symbol] >= 2
            if self._chart_opposite[symbol]:
                self.on_message(
                    f"CHART REVERSAL CONFIRMED {position.position_id} {symbol}: "
                    f"two consecutive fresh Min1 EMA/MACD/VWAP checks oppose {position.direction}"
                )
            elif opposite:
                self.on_message(
                    f"CHART REVERSAL WATCH {position.position_id} {symbol}: "
                    "awaiting second consecutive confirmation"
                )
        except (MexcPublicAPIError, ValueError, TypeError) as exc:
            self._chart_opposite_count[symbol] = 0
            self._chart_opposite[symbol] = False
            self.on_message(f"CHART CHECK UNAVAILABLE {symbol}: {exc}")

    def _record_and_manage_book(self, book: OrderBook, *, source: str) -> None:
        if self.journal is not None:
            try:
                self.journal.record_book(book, source=source)
            except (OSError, MarketDataJournalError, ValueError) as exc:
                self.on_message(f"MARKET JOURNAL WRITE FAILED {book.symbol}: {exc}")
        self._manage_book(book)

    def _rest_fallback(self, symbol: str) -> None:
        try:
            snapshot = self.client.get_order_book_depth(symbol, limit=1000)
            received_ms = int(time.time() * 1000)
            book = OrderBook(symbol, stale_after_ms=self.stale_after_ms)
            book.load_snapshot(snapshot, received_at_ms=received_ms)
            self._record_and_manage_book(book, source="rest")
        except (MexcPublicAPIError, OrderBookError, ValueError) as exc:
            self.on_message(f"MONITOR REST FALLBACK {symbol}: {exc}")

    def _run_stream(self, stream: MexcDepthStream, stop_event: threading.Event) -> None:
        try:
            stream.run(
                duration_seconds=86_400.0,
                max_reconnects=10_000,
                on_book_update=lambda book: self._record_and_manage_book(book, source="websocket"),
                stop_event=stop_event,
            )
        except Exception as exc:
            self.on_message(f"POSITION MONITOR WebSocket worker failed: {exc}")

    def run(self, stop_event: threading.Event) -> None:
        """Run until stopped; restart the stream when the open-symbol set changes."""
        active_symbols: tuple[str, ...] = ()
        stream_stop: threading.Event | None = None
        stream_thread: threading.Thread | None = None

        while not stop_event.is_set():
            with self.engine._lock:
                symbols = tuple(sorted({p.symbol for p in self.engine.portfolio.positions.values()}))
            if symbols != active_symbols or (stream_thread is not None and not stream_thread.is_alive()):
                if stream_stop is not None:
                    stream_stop.set()
                if stream_thread is not None:
                    stream_thread.join(timeout=2.0)
                stream_stop = None
                stream_thread = None
                active_symbols = ()

                if symbols:
                    try:
                        contracts = self.client.get_contracts()
                        raw_specs = {
                            str(row.get("symbol", "")).upper(): row
                            for row in contracts if isinstance(row, dict)
                        }
                        self._specs = {
                            symbol: MexcContractSpec.from_payload(raw_specs[symbol])
                            for symbol in symbols if symbol in raw_specs
                        }
                        missing = set(symbols) - set(self._specs)
                        for symbol in sorted(missing):
                            self.on_message(f"MONITOR {symbol}: MEXC contract specification missing")
                        stream = MexcDepthStream(
                            self.client, list(symbols),
                            stale_after_ms=self.stale_after_ms,
                            heartbeat_seconds=10.0,
                            connect_timeout_seconds=5.0,
                            reconnect_base_seconds=0.5,
                            reconnect_max_seconds=8.0,
                        )
                        stream_stop = threading.Event()
                        stream_thread = threading.Thread(
                            target=self._run_stream,
                            args=(stream, stream_stop),
                            name="mexc-paper-position-ws",
                            daemon=True,
                        )
                        stream_thread.start()
                        active_symbols = symbols
                        # Give the paced WS snapshot bootstrap time to initialize
                        # all books before REST fallback is allowed to compete.
                        fallback_started = time.monotonic() + max(20.0, len(symbols) * 1.2)
                        for symbol in symbols:
                            self._last_fallback[symbol] = fallback_started
                        self.on_message(
                            "POSITION MONITOR WebSocket worker launched; awaiting per-symbol book synchronization: "
                            + ", ".join(symbols)
                        )
                    except (MexcPublicAPIError, ContractSpecError, MexcStreamError, ValueError) as exc:
                        self.on_message(f"POSITION MONITOR WebSocket setup failed: {exc}")
                        active_symbols = ()

            now = time.monotonic()
            due_chart_symbol = next(
                (symbol for symbol in symbols
                 if now - self._last_chart_check.get(symbol, 0.0)
                 >= self.chart_refresh_interval_seconds),
                None,
            )
            # Pace chart REST calls independently from depth fallback; at most
            # one candle request per second across all monitored positions.
            if due_chart_symbol is not None and now - self._last_chart_refresh >= 1.0:
                self._last_chart_check[due_chart_symbol] = now
                self._last_chart_refresh = now
                self._refresh_chart_signal(due_chart_symbol)

            stale_symbols = [
                symbol for symbol in symbols
                if now >= self._last_fallback.get(symbol, float("inf"))
                and int(time.time() * 1000) - self._last_update_ms.get(symbol, 0)
                > self.stale_after_ms
            ]
            if stale_symbols:
                # Exactly one fallback request at a time. Rotate across stale
                # positions so a dead stream cannot create a 12-request burst.
                symbol = stale_symbols[self._fallback_cursor % len(stale_symbols)]
                self._fallback_cursor += 1
                self._last_fallback[symbol] = now + self.fallback_interval_seconds
                try:
                    self._rest_fallback(symbol)
                except Exception as exc:
                    self.on_message(f"MONITOR fallback worker failed for {symbol}: {exc}")

            if now - self._last_save >= 5.0:
                with self._lock, self.engine._lock:
                    self.engine.portfolio.save(self.state_path)
                self._last_save = now
            stop_event.wait(0.25)

        if stream_stop is not None:
            stream_stop.set()
        if stream_thread is not None:
            stream_thread.join(timeout=3.0)
        with self._lock, self.engine._lock:
            self.engine.portfolio.save(self.state_path)
