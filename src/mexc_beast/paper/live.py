from __future__ import annotations

import time
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from mexc_beast.exchange.mexc.contract_specs import ContractSpecError, MexcContractSpec
from mexc_beast.exchange.mexc.public_client import MexcPublicAPIError
from mexc_beast.market.momentum_scanner import scan_momentum_candidates
from mexc_beast.market.order_book import OrderBook, OrderBookError
from mexc_beast.market.order_flow import OrderFlowError, calculate_order_flow
from mexc_beast.market.scanner import build_scan_rows, filter_scan_rows, is_active_usdt_perpetual
from mexc_beast.paper.execution import PaperExecutionError
from mexc_beast.paper.engine import (
    PaperEntryDecision, PaperExitExecution, PaperTradingEngine, build_execution_quote,
)


@dataclass(frozen=True, slots=True)
class PaperCycleResult:
    active_contracts: int
    liquid_candidates: int
    analysed_symbols: int
    momentum_signals: int
    exit_decisions: tuple[PaperExitExecution, ...]
    decisions: tuple[tuple[str, PaperEntryDecision], ...]


def run_paper_cycle(
    client: Any,
    engine: PaperTradingEngine,
    *,
    now_ms: int,
    min_turnover: Decimal = Decimal("100000"),
    max_spread_bps: Decimal = Decimal("30"),
    minimum_volume_ratio: Decimal = Decimal("1.5"),
    max_symbols: int = 10,
) -> PaperCycleResult:
    """Run one bounded public MEXC scan, manage exits, then consider paper entries.

    Existing positions are marked and evaluated before new entries. This cycle
    uses public REST snapshots; it never submits exchange orders.
    """
    if not 1 <= max_symbols <= 20:
        raise ValueError("max_symbols must be between 1 and 20")
    contracts = client.get_contracts()
    tickers = client.get_tickers()
    active = sum(1 for row in contracts if is_active_usdt_perpetual(row))
    rows = filter_scan_rows(build_scan_rows(contracts, tickers), min_turnover, max_spread_bps)
    specs = {
        str(row.get("symbol", "")).upper(): row
        for row in contracts if isinstance(row, dict) and row.get("symbol")
    }

    exit_quotes = {}
    exit_data_errors: list[PaperExitExecution] = []
    for position in list(engine.portfolio.positions.values()):
        try:
            raw_spec = specs.get(position.symbol)
            if raw_spec is None:
                raise ValueError("MEXC_CONTRACT_SPEC_NOT_FOUND")
            contract_spec = MexcContractSpec.from_payload(raw_spec)
            snapshot = client.get_order_book_depth(position.symbol, limit=1000)
            quote_now_ms = max(now_ms, int(time.time() * 1000))
            book = OrderBook(position.symbol)
            book.load_snapshot(snapshot, received_at_ms=quote_now_ms)
            exit_quotes[position.symbol] = build_execution_quote(
                book, contract_spec, now_ms=quote_now_ms,
            )
        except (MexcPublicAPIError, ContractSpecError, OrderBookError, PaperExecutionError) as exc:
            exit_data_errors.append(PaperExitExecution(
                position.position_id, f"EXIT_DATA_UNAVAILABLE:{type(exc).__name__}:{exc}",
            ))
    exit_now_ms = max(now_ms, int(time.time() * 1000))
    for position in list(engine.portfolio.positions.values()):
        quote = exit_quotes.get(position.symbol)
        if quote is not None and (not quote.synchronized or exit_now_ms - quote.observed_at_ms > engine.portfolio.config.execution.stale_after_ms):
            exit_data_errors.append(PaperExitExecution(position.position_id, "EXIT_DATA_UNAVAILABLE:STALE_EXIT_QUOTE"))
            exit_quotes.pop(position.symbol, None)
    exits = engine.manage_exits(exit_quotes, now_ms=exit_now_ms) if exit_quotes else ()
    exit_results = tuple(exit_data_errors) + tuple(exits)

    if engine.portfolio.halted or exit_data_errors:
        # Never add exposure while any existing position lacks a fresh exit quote.
        return PaperCycleResult(active, len(rows), 0, 0, exit_results, ())

    selected = rows[:max_symbols]
    scan_started_ms = max(now_ms, int(time.time() * 1000))
    scan = scan_momentum_candidates(
        selected,
        lambda symbol, interval: client.get_klines(symbol, interval),
        now_seconds=scan_started_ms // 1000,
        minimum_score=engine.config.minimum_score,
        minimum_volume_ratio=minimum_volume_ratio,
        max_symbols=max_symbols,
    )
    scan_finished_ms = max(scan_started_ms, int(time.time() * 1000))
    if scan_finished_ms - scan_started_ms > 60_000:
        stale = tuple((item.symbol, PaperEntryDecision(False, "STALE_MOMENTUM_SCAN"))
                      for item in scan.signals)
        return PaperCycleResult(active, len(rows), len(scan.items), len(scan.signals),
                                exit_results, stale)

    decisions: list[tuple[str, PaperEntryDecision]] = []
    for item in scan.signals:
        try:
            raw_spec = specs.get(item.symbol)
            if raw_spec is None:
                raise ValueError("MEXC_CONTRACT_SPEC_NOT_FOUND")
            contract_spec = MexcContractSpec.from_payload(raw_spec)
            snapshot = client.get_order_book_depth(item.symbol, limit=1000)
            quote_now_ms = max(scan_finished_ms, int(time.time() * 1000))
            book = OrderBook(item.symbol)
            book.load_snapshot(snapshot, received_at_ms=quote_now_ms)
            metrics = calculate_order_flow(book, now_ms=quote_now_ms)
            quote = build_execution_quote(book, contract_spec, now_ms=quote_now_ms)
            decision = engine.evaluate_entry(
                item.signal, metrics, quote, contract_spec=contract_spec, now_ms=quote_now_ms,
            )
        except (MexcPublicAPIError, ContractSpecError, OrderBookError, OrderFlowError, PaperExecutionError) as exc:
            decision = PaperEntryDecision(False, f"MARKET_INPUT_REJECTED:{type(exc).__name__}:{exc}")
        decisions.append((item.symbol, decision))
    return PaperCycleResult(
        active_contracts=active, liquid_candidates=len(rows),
        analysed_symbols=len(scan.items), momentum_signals=len(scan.signals),
        exit_decisions=exit_results, decisions=tuple(decisions),
    )
