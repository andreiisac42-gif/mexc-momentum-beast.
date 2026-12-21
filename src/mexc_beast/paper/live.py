from __future__ import annotations

import time
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from typing import Any, Callable

from mexc_beast.exchange.mexc.contract_specs import ContractSpecError, MexcContractSpec
from mexc_beast.exchange.mexc.public_client import MexcPublicAPIError
from mexc_beast.market.momentum_scanner import scan_momentum_candidates
from mexc_beast.market.order_book import OrderBook, OrderBookError
from mexc_beast.market.order_flow import OrderFlowError, calculate_order_flow
from mexc_beast.market.scanner import (
    build_scan_rows, filter_scan_rows, is_active_usdt_perpetual, rank_momentum_universe,
)
from mexc_beast.paper.engine import (
    PaperEntryDecision, PaperExitExecution, PaperTradingEngine, build_execution_quote,
)
from mexc_beast.paper.execution import PaperExecutionError
from mexc_beast.paper.portfolio import PortfolioError

_FUNDING_LAST_CHECKED: dict[str, float] = {}
_SAFE_PROFILE_ANNOUNCED = False


@dataclass(frozen=True, slots=True)
class PaperCycleResult:
    active_contracts: int
    liquid_candidates: int
    analysed_symbols: int
    momentum_signals: int
    exit_decisions: tuple[PaperExitExecution, ...]
    decisions: tuple[tuple[str, PaperEntryDecision], ...]
    scan_rejections: tuple[tuple[str, tuple[str, ...]], ...] = ()


def _apply_aggressive_safety_profile(engine: PaperTradingEngine) -> None:
    """Replace the old high-leverage preset with bounded paper-research risk."""
    global _SAFE_PROFILE_ANNOUNCED
    portfolio = engine.portfolio
    engine.config = replace(
        engine.config,
        position_equity_fraction=Decimal("0.05"),
        maximum_spread_bps=min(engine.config.maximum_spread_bps, Decimal("10")),
        minimum_abs_imbalance=max(engine.config.minimum_abs_imbalance, Decimal("0.12")),
        recovery_sizing=False,
        recovery_multiplier=Decimal("1"),
        maximum_recovery_steps=0,
        max_trade_risk_fraction=Decimal("0.0025"),
        max_recovery_risk_fraction=Decimal("0.0025"),
        minimum_auto_leverage=Decimal("1"),
    )
    portfolio.config = replace(
        portfolio.config,
        # Keep PAPER leverage consistent with the bounded Demo strategy.
        # Position risk budgets and circuit breakers remain the loss controls.
        max_leverage=min(portfolio.config.max_leverage, Decimal("100")),
        max_positions=max(portfolio.config.max_positions, 10),
        max_position_notional=min(
            portfolio.config.max_position_notional, portfolio.equity * Decimal("0.10")
        ),
        max_gross_exposure=min(
            portfolio.config.max_gross_exposure, portfolio.equity * Decimal("2.0")
        ),
        max_daily_loss_pct=min(portfolio.config.max_daily_loss_pct, Decimal("5")),
        max_drawdown_pct=min(portfolio.config.max_drawdown_pct, Decimal("5")),
    )
    if not _SAFE_PROFILE_ANNOUNCED:
        print(
            "BOUNDED AUTO PAPER PROFILE ACTIVE: leverage<=100x (quality-tiered), "
            "no recovery/martingale, risk<=0.25% equity/trade, max 10 positions, "
            "gross exposure<=2.0x, daily loss stop<=5%, drawdown stop<=5%."
        )
        _SAFE_PROFILE_ANNOUNCED = True


def _apply_funding_history(client: Any, engine: PaperTradingEngine, symbol: str,
                           *, now_ms: int) -> None:
    with engine._lock:
        position = next((p for p in engine.portfolio.positions.values() if p.symbol == symbol), None)
    if position is None:
        return
    payload = client.get_funding_rate_history(symbol, page_num=1, page_size=1000)
    if not isinstance(payload, dict):
        raise PaperExecutionError("INVALID_FUNDING_HISTORY_PAYLOAD")
    records = payload.get("resultList")
    if not isinstance(records, list):
        raise PaperExecutionError("INVALID_FUNDING_HISTORY_RESULT")
    try:
        total_count = int(payload.get("totalCount", len(records)))
    except (TypeError, ValueError) as exc:
        raise PaperExecutionError("INVALID_FUNDING_HISTORY_COUNT") from exc
    if total_count < len(records):
        raise PaperExecutionError("INVALID_FUNDING_HISTORY_COUNT")
    parsed = []
    for item in records:
        if not isinstance(item, dict) or str(item.get("symbol", "")).upper() != symbol:
            raise PaperExecutionError("FUNDING_HISTORY_SYMBOL_MISMATCH")
        try:
            settle_time = int(item["settleTime"])
            rate = Decimal(str(item["fundingRate"]))
        except (InvalidOperation, KeyError, TypeError, ValueError) as exc:
            raise PaperExecutionError("INVALID_FUNDING_HISTORY_ROW") from exc
        if settle_time < 1 or not rate.is_finite():
            raise PaperExecutionError("INVALID_FUNDING_HISTORY_ROW")
        parsed.append((settle_time, rate))
    cutoff = position.last_funding_settle_ms or position.opened_at_ms
    oldest = min((timestamp for timestamp, _ in parsed), default=None)
    if total_count > len(parsed) and (oldest is None or oldest > cutoff):
        raise PaperExecutionError("FUNDING_HISTORY_INCOMPLETE")
    for settle_time, rate in sorted(parsed):
        if settle_time <= cutoff or settle_time > now_ms:
            continue
        with engine._lock:
            if position.position_id not in engine.portfolio.positions:
                return
            engine.portfolio.apply_funding(
                symbol, rate, settlement_time_ms=settle_time, now_ms=now_ms,
            )
        cutoff = settle_time


def run_paper_cycle(
    client: Any,
    engine: PaperTradingEngine,
    *,
    now_ms: int,
    min_turnover: Decimal = Decimal("100000"),
    max_spread_bps: Decimal = Decimal("30"),
    minimum_volume_ratio: Decimal = Decimal("1.5"),
    max_symbols: int = 10,
    aggressive_mode: bool = False,
    manage_existing_positions: bool = True,
    funding_poll_interval_seconds: float = 0.0,
    book_provider: Callable[[str, int], OrderBook | None] | None = None,
) -> PaperCycleResult:
    """Run one bounded public MEXC scan, settle funding, manage exits, then enter.

    Existing positions are normally marked and evaluated before new entries.
    When a continuous position monitor owns exits, manage_existing_positions=False
    prevents duplicate REST depth polling; funding history is independently throttled.
    No orders are sent.
    """
    if not 1 <= max_symbols <= 20:
        raise ValueError("max_symbols must be between 1 and 20")
    if aggressive_mode:
        _apply_aggressive_safety_profile(engine)
        min_turnover = max(min_turnover, Decimal("100000"))
        max_spread_bps = min(max_spread_bps, Decimal("10"))
        # Search a broad liquid universe each cycle; candle requests remain
        # bounded by the shared worker pool and public-client cache.
        max_symbols = min(max_symbols, 20)

    contracts = client.get_contracts()
    tickers = client.get_tickers()
    active = sum(1 for row in contracts if is_active_usdt_perpetual(row))
    rows = filter_scan_rows(build_scan_rows(contracts, tickers), min_turnover, max_spread_bps)
    specs = {
        str(row.get("symbol", "")).upper(): row
        for row in contracts if isinstance(row, dict) and row.get("symbol")
    }

    exit_data_errors: list[PaperExitExecution] = []
    exit_results: list[PaperExitExecution] = []
    with engine._lock:
        positions_to_manage = list(engine.portfolio.positions.values())
    for position in positions_to_manage:
        raw_spec = specs.get(position.symbol)
        if raw_spec is None:
            exit_data_errors.append(PaperExitExecution(position.position_id, "EXIT_DATA_UNAVAILABLE:MEXC_CONTRACT_SPEC_NOT_FOUND"))
            continue
        try:
            contract_spec = MexcContractSpec.from_payload(raw_spec)
        except ContractSpecError as exc:
            exit_data_errors.append(PaperExitExecution(
                position.position_id, f"EXIT_DATA_UNAVAILABLE:{type(exc).__name__}:{exc}",
            ))
            continue

        try:
            funding_now_ms = max(now_ms, int(time.time() * 1000))
            last_funding_check = _FUNDING_LAST_CHECKED.get(position.position_id, 0.0)
            if time.monotonic() - last_funding_check >= funding_poll_interval_seconds:
                _apply_funding_history(client, engine, position.symbol, now_ms=funding_now_ms)
                _FUNDING_LAST_CHECKED[position.position_id] = time.monotonic()
        except (MexcPublicAPIError, PaperExecutionError, PortfolioError) as exc:
            _FUNDING_LAST_CHECKED[position.position_id] = (
                time.monotonic() - max(0.0, funding_poll_interval_seconds - 10.0)
            )
            exit_data_errors.append(PaperExitExecution(
                position.position_id, f"FUNDING_DATA_UNAVAILABLE:{type(exc).__name__}:{exc}",
            ))

        if not manage_existing_positions:
            continue

        try:
            snapshot = client.get_order_book_depth(position.symbol, limit=1000)
            quote_now_ms = max(now_ms, int(time.time() * 1000))
            book = OrderBook(position.symbol)
            book.load_snapshot(snapshot, received_at_ms=quote_now_ms)
            quote = build_execution_quote(book, contract_spec, now_ms=quote_now_ms)
            engine.portfolio.mark_prices(
                {position.symbol: (quote.bid + quote.ask) / Decimal("2")},
                now_ms=quote_now_ms,
            )
            exit_results.extend(engine.manage_exits(
                {position.symbol: quote},
                now_ms=quote_now_ms,
                position_ids={position.position_id},
            ))
        except (MexcPublicAPIError, ContractSpecError, OrderBookError, PaperExecutionError, PortfolioError) as exc:
            exit_data_errors.append(PaperExitExecution(
                position.position_id, f"EXIT_DATA_UNAVAILABLE:{type(exc).__name__}:{exc}",
            ))

    exit_results = exit_data_errors + exit_results

    if engine.portfolio.halted or exit_data_errors:
        return PaperCycleResult(active, len(rows), 0, 0, tuple(exit_results), ())

    selected = rank_momentum_universe(rows, max_symbols)
    scan_started_ms = max(now_ms, int(time.time() * 1000))
    scan = scan_momentum_candidates(
        selected,
        lambda symbol, interval: client.get_klines(symbol, interval),
        now_seconds=(client.server_now_seconds() if hasattr(client, "server_now_seconds") else scan_started_ms // 1000),
        minimum_score=engine.config.minimum_score,
        minimum_volume_ratio=minimum_volume_ratio,
        max_symbols=max_symbols,
        allow_three_timeframe_alignment=aggressive_mode,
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
                raise ContractSpecError("MEXC_CONTRACT_SPEC_NOT_FOUND")
            contract_spec = MexcContractSpec.from_payload(raw_spec)
            quote_now_ms = max(scan_finished_ms, int(time.time() * 1000))
            book = book_provider(item.symbol, quote_now_ms) if book_provider is not None else None
            if book is None or not book.is_fresh(quote_now_ms):
                snapshot = client.get_order_book_depth(item.symbol, limit=1000)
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
        exit_decisions=tuple(exit_results), decisions=tuple(decisions),
        scan_rejections=tuple(
            (item.symbol, item.rejection_reasons)
            for item in scan.items if item.signal is None
        ),
    )
