from decimal import Decimal
import json
from pathlib import Path
import argparse
from dataclasses import replace
import sys
import time
import threading
from datetime import datetime, timezone

from mexc_beast import __version__
from mexc_beast.core.config import load_config
from mexc_beast.exchange.mexc.contract_specs import MexcContractSpec
from mexc_beast.exchange.mexc.depth_stream import MexcDepthBookFeed, MexcDepthStream, MexcStreamError
from mexc_beast.exchange.mexc.public_client import (
    MexcPublicAPIError,
    MexcPublicClient,
)
from mexc_beast.market.candles import (
    INTERVAL_SECONDS,
    MOMENTUM_INTERVALS,
    assess_candle_quality,
    parse_mexc_klines,
    Candle,
)
from mexc_beast.market.momentum_scanner import scan_momentum_candidates
from mexc_beast.market.order_book import OrderBook
from mexc_beast.paper.engine import PaperEngineConfig, PaperTradingEngine, build_execution_quote
from mexc_beast.paper.live import run_paper_cycle
from mexc_beast.paper.position_monitor import MexcPositionMonitor
from mexc_beast.paper.market_data_journal import MarketDataJournal
from mexc_beast.paper.allocation import equity_scaled_portfolio_config
from mexc_beast.paper.exits import ExitPolicy
from mexc_beast.paper.portfolio import PaperPortfolio, PortfolioConfig
from mexc_beast.bybit_strategy_learning import build_strategy_learning_report
from mexc_beast.ai_research import research_market, research_live_bybit
from mexc_beast.safe_repair import generate_repair_patch, validate_repair_patch
from mexc_beast.research.backtest import ReplaySignal
from mexc_beast.strategy_validation import default_replay_candidate_grid, nested_walk_forward_search
from mexc_beast.market.scanner import (
    build_scan_rows,
    filter_scan_rows,
    is_active_usdt_perpetual,
    rank_momentum_universe,
)


def run_market_scan(config, min_turnover: Decimal, max_spread_bps: Decimal, limit: int) -> int:
    client = MexcPublicClient(config.base_url, config.timeout)
    contracts = client.get_contracts()
    tickers = client.get_tickers()
    active_count = sum(1 for item in contracts if is_active_usdt_perpetual(item))
    rows = build_scan_rows(contracts, tickers)
    qualified = filter_scan_rows(rows, min_turnover, max_spread_bps)

    print("MEXC FUTURES PUBLIC MARKET SCAN")
    print(f"Active USDT perpetual contracts: {active_count}")
    print(f"Contracts with valid ticker/book: {len(rows)}")
    print(f"Passed liquidity/spread filters: {len(qualified)}")
    print(f"Filters: turnover >= {min_turnover} USDT; spread <= {max_spread_bps} bps")
    print("Mode: READ-ONLY / PAPER; no orders are sent")
    if not qualified:
        print("No contracts passed the current filters.")
        return 0

    print()
    print(f"{'SYMBOL':<18} {'LAST':>14} {'24H TURNOVER':>16} {'SPREAD BPS':>11} {'FUNDING':>11} {'24H CHANGE':>11}")
    for row in qualified[:limit]:
        print(
            f"{row.symbol:<18} {row.last_price:>14.8g} "
            f"{row.turnover_24h:>16.2f} {row.spread_bps:>11.2f} "
            f"{row.funding_rate * 100:>10.4f}% {row.change_24h * 100:>10.2f}%"
        )
    return 0


def run_momentum_scan(config, min_turnover: Decimal, max_spread_bps: Decimal,
                      limit: int, minimum_volume_ratio: Decimal) -> int:
    client = MexcPublicClient(config.base_url, config.timeout)
    contracts = client.get_contracts()
    tickers = client.get_tickers()
    active_count = sum(1 for item in contracts if is_active_usdt_perpetual(item))
    rows = filter_scan_rows(
        build_scan_rows(contracts, tickers), min_turnover, max_spread_bps
    )
    selected = rows[:limit]
    print("MEXC FUTURES MULTI-TIMEFRAME MOMENTUM SCAN")
    print(f"Active USDT perpetual contracts: {active_count}")
    print(f"Passed liquidity/spread filters: {len(rows)}")
    print(f"Analysing top turnover contracts: {len(selected)} (limit {limit})")
    print(f"Signal threshold: {config.minimum_signal_score}/100; Min1 volume ratio: {minimum_volume_ratio}")
    print("Timeframes: Min1 / Min5 / Min15 / Min60; closed candles only")
    print("Mode: READ-ONLY / RESEARCH; no orders are sent")
    if not selected:
        print("No contracts passed the current liquidity/spread filters.")
        return 0

    result = scan_momentum_candidates(
        selected,
        lambda symbol, interval: client.get_klines(symbol, interval),
        now_seconds=int(time.time()),
        minimum_score=config.minimum_signal_score,
        minimum_volume_ratio=minimum_volume_ratio,
        max_symbols=limit,
    )
    print()
    print(f"{'SYMBOL':<18} {'SIDE':<6} {'SCORE':>5} {'VOL RATIO':>10} {'TURNOVER':>14} {'SPREAD BPS':>11}  REASONS")
    for item in result.items:
        if item.signal is None:
            reason = ",".join(item.rejection_reasons) or "NO_SIGNAL"
            print(f"{item.symbol:<18} {'--':<6} {'--':>5} {'--':>10} {item.turnover_24h:>14.0f} {item.spread_bps:>11.2f}  REJECTED: {reason}")
            continue
        signal = item.signal
        print(
            f"{item.symbol:<18} {signal.direction:<6} {signal.score:>5} "
            f"{signal.volume_ratio:>10.2f} {item.turnover_24h:>14.0f} "
            f"{item.spread_bps:>11.2f}  {','.join(signal.reasons)}"
        )
    print()
    print(f"Valid research signals: {len(result.signals)} / {len(result.items)}")
    print("Signals are not trade orders and are not evidence of profitability.")
    return 0


def run_market_data(config, symbol: str) -> int:
    client = MexcPublicClient(config.base_url, config.timeout)
    now = int(time.time())
    print("MEXC FUTURES MULTI-TIMEFRAME MARKET DATA")
    print(f"Symbol: {symbol}")
    print("Source: public REST K-lines; closed candles are used for analysis")
    print("Mode: READ-ONLY / PAPER; no orders are sent")
    print(f"{'INTERVAL':<10} {'ROWS':>6} {'CLOSED':>7} {'GAPS':>6} {'DUP':>5} {'ORDER':>6} {'LATEST CLOSED (UTC)':>22}  STATUS")
    failed = False
    for interval in MOMENTUM_INTERVALS:
        raw = client.get_klines(symbol, interval)
        candles = parse_mexc_klines(symbol, interval, raw)
        max_age = max(INTERVAL_SECONDS[interval] * 2, 180)
        quality = assess_candle_quality(
            candles, now_seconds=now, max_age_seconds=max_age, require_closed=False
        )
        closed = [row for row in candles if row.close_timestamp <= now]
        latest = (
            datetime.fromtimestamp(closed[-1].timestamp, timezone.utc).strftime("%Y-%m-%d %H:%M")
            if closed else "none"
        )
        status = "OK" if quality.valid else ",".join(quality.issues)
        failed = failed or not quality.valid or not closed
        print(
            f"{interval:<10} {quality.count:>6} {quality.closed_count:>7} "
            f"{quality.gaps:>6} {quality.duplicates:>5} {quality.out_of_order:>6} "
            f"{latest:>22}  {status}"
        )
    return 1 if failed else 0


def load_paper_portfolio(path: Path, initial_balance: Decimal, config) -> PaperPortfolio:
    if path.exists():
        return PaperPortfolio.load(path)
    portfolio_config = PortfolioConfig(
        max_positions=config.max_positions,
        max_leverage=Decimal(config.max_leverage),
        max_position_notional=initial_balance * Decimal("0.15"),
        max_gross_exposure=initial_balance * config.total_exposure,
        max_daily_loss_pct=config.daily_loss * Decimal("100"),
        max_drawdown_pct=Decimal("10"),
    )
    return PaperPortfolio(initial_balance, config=portfolio_config)


def run_paper_scan(config, args) -> int:
    state_path = Path(args.paper_state)
    portfolio = load_paper_portfolio(state_path, args.paper_balance, config)
    engine = PaperTradingEngine(portfolio, PaperEngineConfig(
        minimum_score=config.minimum_signal_score,
        minimum_volume_ratio=args.min_volume_ratio,
        position_equity_fraction=Decimal("0.10"),
        leverage=Decimal(config.max_leverage),
        maximum_spread_bps=args.max_spread_bps,
    ))
    client = MexcPublicClient(config.base_url, config.timeout)
    result = run_paper_cycle(
        client, engine, now_ms=int(time.time() * 1000),
        min_turnover=args.min_turnover, max_spread_bps=args.max_spread_bps,
        minimum_volume_ratio=args.min_volume_ratio, max_symbols=args.limit,
    )
    portfolio.save(state_path)
    print("MEXC FUTURES PAPER SCAN")
    print("Mode: PAPER ONLY / PUBLIC REST; no exchange orders are sent")
    print(f"Active contracts: {result.active_contracts}; liquid: {result.liquid_candidates}; analysed: {result.analysed_symbols}")
    print(f"Momentum signals: {result.momentum_signals}; exit decisions: {len(result.exit_decisions)}; entry decisions: {len(result.decisions)}")
    for exit_result in result.exit_decisions:
        if exit_result.trade:
            print(f"{exit_result.position_id:<12} EXIT {exit_result.reason} netPnL={exit_result.trade.net_pnl:.4f} USDT")
        else:
            print(f"{exit_result.position_id:<12} EXIT PENDING {exit_result.reason}")
    for symbol, decision in result.decisions:
        if decision.accepted and decision.position:
            print(f"{symbol:<18} OPENED {decision.position.direction:<5} id={decision.position.position_id} notional={decision.position.entry_notional:.4f} USDT")
        else:
            print(f"{symbol:<18} REJECTED {decision.reason}")
    print(f"Equity: {portfolio.equity:.4f} USDT | cash: {portfolio.cash_balance:.4f} | used margin: {portfolio.used_margin:.4f} | unrealized PnL: {portfolio.unrealized_pnl:.4f}")
    print(f"Open positions: {len(portfolio.positions)} | circuit breaker: {'HALTED: ' + str(portfolio.halt_reason) if portfolio.halted else 'OK'}")
    print(f"State: {state_path}")
    return 0



def _ranked_entry_symbols(rows) -> list[str]:
    """Extract normalized symbols from ranked ScanRow objects."""
    return [str(row.symbol).upper() for row in rows]


def run_paper_loop(config, args, *, aggressive: bool = False) -> int:
    if aggressive and args.paper_state == "reports/paper_portfolio.json":
        args.paper_state = "reports/aggressive_paper.json"
    state_path = Path(args.paper_state)
    portfolio = load_paper_portfolio(state_path, args.paper_balance, config)
    if aggressive:
        portfolio.config = replace(
            portfolio.config,
            max_leverage=Decimal("500"),
            max_positions=max(portfolio.config.max_positions, 10),
            max_position_notional=args.paper_balance * Decimal("0.20"),
            max_gross_exposure=args.paper_balance * Decimal("2.0"),
            max_daily_loss_pct=min(portfolio.config.max_daily_loss_pct, Decimal("5")),
            max_drawdown_pct=min(portfolio.config.max_drawdown_pct, Decimal("10")),
        )
    engine = PaperTradingEngine(portfolio, PaperEngineConfig(
        minimum_score=70 if aggressive else config.minimum_signal_score,
        minimum_volume_ratio=Decimal("1.2") if aggressive else args.min_volume_ratio,
        position_equity_fraction=Decimal("0.15") if aggressive else Decimal("0.10"),
        leverage=Decimal(config.max_leverage),
        maximum_spread_bps=min(args.max_spread_bps, Decimal("20")) if aggressive else args.max_spread_bps,
        minimum_abs_imbalance=Decimal("0.03") if aggressive else Decimal("0.10"),
        auto_leverage=aggressive,
        # Loss recovery is tracked as a reporting objective, never as a reason
        # to increase the next trade's risk (no martingale / loss chasing).
        recovery_sizing=False,
        recovery_multiplier=Decimal("1"),
        maximum_recovery_steps=0,
        maximum_recovery_total_multiplier=Decimal("1"),
        max_trade_risk_fraction=Decimal("0.0025"),
        max_recovery_risk_fraction=Decimal("0.0025"),
        aggressive_order_flow=aggressive,
        # Three-of-four timeframe agreement is accepted in aggressive mode;
        # 100x-500x tiers still require exceptional confluence in leverage.py.
        require_full_timeframe_alignment=False,
        # Aggressive mode accepts an early setup with one chart vote,
        # while two independent extra indicators must still confirm it.
        minimum_chart_alignment=1 if aggressive else 0,
        minimum_extra_indicator_votes=2 if aggressive else 0,
        long_rsi_min=Decimal("35") if aggressive else Decimal("40"),
        long_rsi_max=Decimal("78") if aggressive else Decimal("68"),
        short_rsi_min=Decimal("22") if aggressive else Decimal("32"),
        short_rsi_max=Decimal("65") if aggressive else Decimal("60"),
        minimum_auto_leverage=Decimal("1"),
    ))
    client = MexcPublicClient(config.base_url, config.timeout)
    monitor_stop = threading.Event()
    aggressive_exit_policy = ExitPolicy(
        emergency_loss_pct=Decimal("1.5"),
        trailing_activation_pct=Decimal("0.22"),
        trailing_distance_pct=Decimal("0.10"),
        max_holding_ms=180 * 1000,
        trailing_enabled=True,
        take_profit_pct=Decimal("0.45"),
        time_exit_enabled=True,
    )
    journal = (
        MarketDataJournal(
            args.journal_path,
            max_bytes=args.journal_max_bytes,
            max_files=args.journal_max_files,
        )
        if args.journal_path else None
    )
    monitor = MexcPositionMonitor(
        client, engine, state_path,
        journal=journal,
        stale_after_ms=engine.config.maximum_book_age_ms,
        exit_policy=aggressive_exit_policy if aggressive else ExitPolicy(),
        on_message=lambda message: print(f"  {message}"),
    )
    monitor_thread = threading.Thread(
        target=monitor.run, args=(monitor_stop,),
        name="mexc-paper-position-monitor", daemon=True,
    )
    monitor_thread.start()
    entry_feed = MexcDepthBookFeed(
        client, stale_after_ms=engine.config.maximum_book_age_ms,
        on_book_update=(lambda book: journal.record_book(book, source='websocket')) if journal else None,
    )
    deadline = time.monotonic() + args.duration_seconds
    cycles = 0
    had_error = False
    print("MEXC FUTURES AGGRESSIVE PAPER LOOP" if aggressive else "MEXC FUTURES CONTINUOUS PAPER LOOP")
    print("Mode: PUBLIC MEXC DATA / PAPER ONLY; no API keys and no exchange orders")
    if aggressive:
        print("ENTRY GATES: score>=70, volume>=1.2x, 3-of-4 timeframes, chart/indicator confluence and directional order-flow checks")
        print("CHART INPUTS: EMA, MACD, RSI, ATR, VWAP, Bollinger, Stochastic, DMI, CCI, OBV and breakout structure")
        print("EFFECTIVE PAPER RISK: AUTO leverage 1x-500x by signal quality, no recovery/martingale, risk<=0.25% equity/trade")
        print("PORTFOLIO LIMITS: max 10 positions, gross exposure<=2.0x equity, daily loss<=5%, drawdown<=10%")
        print("MARKET EXITS: net-positive take-profit/trailing plus hard 180s maximum holding time")
        print("POSITION MONITOR: independent exits with paced REST fallback; paper-only, no exchange orders")
    try:
        while time.monotonic() < deadline:
            try:
                cycle_started = time.monotonic()
                if aggressive:
                    # Recalculate allocation ceilings from current equity each cycle:
                    # profits can scale the next position budget up; drawdown scales it down.
                    portfolio.config = equity_scaled_portfolio_config(
                        portfolio.config,
                        portfolio.equity,
                        max_position_equity_fraction=Decimal("0.20"),
                        max_gross_exposure_equity_multiple=Decimal("2.0"),
                    )
                # Maintain one continuous depth feed for the ranked entry universe.
                # If a symbol has no fresh synchronized WS book, run_paper_cycle uses REST.
                universe_contracts = client.get_contracts()
                universe_tickers = client.get_tickers()
                universe_rows = filter_scan_rows(
                    build_scan_rows(universe_contracts, universe_tickers),
                    min(args.min_turnover, Decimal('25000')) if aggressive else args.min_turnover,
                    min(args.max_spread_bps, Decimal('20')) if aggressive else args.max_spread_bps,
                )
                entry_symbols = _ranked_entry_symbols(
                    rank_momentum_universe(universe_rows, 20 if aggressive else args.limit)
                )
                entry_feed.set_symbols(entry_symbols)
                result = run_paper_cycle(
                    client, engine, now_ms=int(time.time() * 1000),
                    min_turnover=min(args.min_turnover, Decimal("25000")) if aggressive else args.min_turnover,
                    max_spread_bps=min(args.max_spread_bps, Decimal("20")) if aggressive else args.max_spread_bps,
                    minimum_volume_ratio=Decimal("1.2") if aggressive else args.min_volume_ratio,
                    max_symbols=20 if aggressive else args.limit,
                    aggressive_mode=aggressive,
                    manage_existing_positions=False,
                    funding_poll_interval_seconds=60.0,
                    book_provider=lambda symbol, now_ms: entry_feed.get_book(symbol, now_ms=now_ms),
                )
                opened_count = sum(1 for _, decision in result.decisions if decision.accepted)
                cycle_elapsed = time.monotonic() - cycle_started
                print(f"Cycle {cycles + 1}: elapsed={cycle_elapsed:.1f}s signals={result.momentum_signals}, exits={len(result.exit_decisions)}, entries_opened={opened_count}, entry_attempts={len(result.decisions)}, open={len(portfolio.positions)}, equity={portfolio.equity:.4f} USDT")
                for exit_result in result.exit_decisions:
                    if exit_result.trade:
                        lev = f"{exit_result.trade.leverage}x" if exit_result.trade.leverage is not None else "UNKNOWN (legacy)"
                        print(f"  EXIT {exit_result.position_id} {exit_result.trade.symbol} {exit_result.trade.direction} leverage={lev} net={exit_result.trade.net_pnl:.4f} USDT")
                    elif "UNAVAILABLE" in exit_result.reason or "PENDING" in exit_result.reason:
                        print(f"  EXIT WARNING {exit_result.position_id} {exit_result.reason}")
                for symbol, reasons in result.scan_rejections:
                    print(f"  SCAN REJECTED {symbol}: {','.join(reasons) or 'NO_SIGNAL'}")
                for symbol, decision in result.decisions:
                    if decision.accepted and decision.position:
                        p = decision.position
                        print(f"  OPENED {symbol} {p.direction} id={p.position_id} leverage={p.leverage}x notional={p.entry_notional:.4f} margin={p.margin_used:.4f} entry={p.entry_price}")
                        print(f"    ANALYSIS {decision.reason}")
                    else:
                        print(f"  {symbol} REJECTED {decision.reason}")
                for p in portfolio.positions.values():
                    print(f"  POSITION {p.position_id} {p.symbol} {p.direction} lev={p.leverage}x entry={p.entry_price} mark={p.mark_price} uPnL={p.unrealized_pnl:.4f} USDT")
            except (MexcPublicAPIError, OSError, ValueError) as exc:
                had_error = True
                print(f"Cycle {cycles + 1} ERROR: {exc}", file=sys.stderr)
            finally:
                with engine._lock:
                    portfolio.save(state_path)
            cycles += 1
            remaining = deadline - time.monotonic()
            if remaining > 0:
                scan_pause = min(args.interval_seconds, 2.0) if aggressive else args.interval_seconds
                time.sleep(min(scan_pause, remaining))
    finally:
        entry_feed.close()
        monitor_stop.set()
        monitor_thread.join(timeout=6.0)
        with engine._lock:
            portfolio.save(state_path)
    print("POSITION MONITOR stopped; final paper state saved")
    print(f"Completed cycles: {cycles}; equity={portfolio.equity:.4f} USDT; open positions={len(portfolio.positions)}")
    print(f"State: {state_path}")
    return 1 if had_error else 0

def run_market_replay(args) -> int:
    base = Path(args.journal_path)
    paths = [
        Path(str(base) + f'.{index}')
        for index in range(args.journal_max_files - 1, 0, -1)
        if Path(str(base) + f'.{index}').exists()
    ]
    if base.exists():
        paths.append(base)
    if not paths:
        print('Market-data journal does not exist.')
        return 1
    last_timestamp: dict[str, int] = {}
    source_counts: dict[str, int] = {}
    symbols: set[str] = set()
    records = 0
    for record in MarketDataJournal.replay(paths):
        symbol = record['symbol']
        timestamp = int(record['received_at_ms'])
        if timestamp < last_timestamp.get(symbol, 0):
            raise ValueError(f'journal timestamp moved backwards for {symbol}')
        last_timestamp[symbol] = timestamp
        symbols.add(symbol)
        source = record.get('source', 'unknown')
        source_counts[source] = source_counts.get(source, 0) + 1
        records += 1
    print('MEXC MARKET-DATA JOURNAL REPLAY / VALIDATION')
    print(f'Records: {records}; symbols: {len(symbols)}; segments: {len(paths)}')
    print('Sources: ' + ', '.join(f'{key}={value}' for key, value in sorted(source_counts.items())))
    print('Replay validation: OK (chronological per symbol; snapshots are self-contained)')
    return 0


def run_paper_status(config, args) -> int:
    state_path = Path(args.paper_state)
    if not state_path.exists():
        print("Paper portfolio state does not exist yet. Run paper-scan first.")
        return 1
    portfolio = PaperPortfolio.load(state_path)
    print("MEXC FUTURES PAPER PORTFOLIO")
    print(f"Equity: {portfolio.equity:.4f} USDT | cash: {portfolio.cash_balance:.4f} | available: {portfolio.available_balance:.4f}")
    print(f"Realized net PnL: {portfolio.realized_net_pnl:.4f} | unrealized PnL: {portfolio.unrealized_pnl:.4f}")
    print(f"Gross exposure: {portfolio.gross_exposure:.4f} | used margin: {portfolio.used_margin:.4f}")
    print(f"Circuit breaker: {'HALTED: ' + str(portfolio.halt_reason) if portfolio.halted else 'OK'}")
    for position in portfolio.positions.values():
        print(f"{position.position_id} {position.symbol} {position.direction} leverage={position.leverage}x margin={position.margin_used:.4f} qty_base={position.quantity_base} entry={position.entry_price} mark={position.mark_price} uPnL={position.unrealized_pnl:.4f}")
    print(f"Closed trades: {len(portfolio.closed_trades)}")
    return 0


def run_paper_report(args) -> int:
    state_path = Path(args.paper_state)
    if not state_path.exists():
        print("Paper portfolio state does not exist.")
        return 1
    portfolio = PaperPortfolio.load(state_path)
    trades = portfolio.closed_trades
    wins = sum(1 for trade in trades if trade.net_pnl > 0)
    losses = sum(1 for trade in trades if trade.net_pnl < 0)
    known = [trade.leverage for trade in trades if trade.leverage is not None]
    average = sum(known, Decimal("0")) / Decimal(len(known)) if known else None
    print("MEXC FUTURES PAPER TRADE REPORT")
    print("Mode: PAPER ONLY / no exchange orders")
    print(f"Closed trades: {len(trades)} | wins: {wins} | losses: {losses} | flat: {len(trades) - wins - losses}")
    print(f"Realized net PnL: {portfolio.realized_net_pnl:.4f} USDT")
    average_text = f"{average}x" if average is not None else "n/a"
    print(f"Leverage audit: known={len(known)} legacy_unknown={len(trades) - len(known)} average={average_text}")
    if known:
        print(f"Leverage range: min={min(known)}x max={max(known)}x")
    print("TRADE HISTORY")
    for trade in trades:
        leverage = f"{trade.leverage}x" if trade.leverage is not None else "UNKNOWN (legacy)"
        margin = f"{trade.margin_used:.4f}" if trade.margin_used is not None else "n/a"
        result = "WIN" if trade.net_pnl > 0 else "LOSS" if trade.net_pnl < 0 else "FLAT"
        print(f"{trade.position_id} {trade.symbol} {trade.direction} lev={leverage} margin={margin} entry={trade.entry_price} exit={trade.exit_price} net={trade.net_pnl:.4f} USDT {result}")
    print(f"Open positions: {len(portfolio.positions)} | unrealized PnL: {portfolio.unrealized_pnl:.4f} USDT")
    for position in portfolio.positions.values():
        print(f"OPEN {position.position_id} {position.symbol} {position.direction} lev={position.leverage}x margin={position.margin_used:.4f} entry={position.entry_price} mark={position.mark_price} uPnL={position.unrealized_pnl:.4f}")
    print(f"State: {state_path}")
    return 0


def run_paper_close(config, args) -> int:
    state_path = Path(args.paper_state)
    if not state_path.exists():
        raise ValueError("Paper portfolio state does not exist")
    portfolio = PaperPortfolio.load(state_path)
    selected = list(portfolio.positions.values()) if args.command == "paper-close-all" else [portfolio.positions.get(args.position_id)]
    if any(item is None for item in selected):
        raise ValueError("Paper position id not found")
    if not selected:
        print("No open paper positions.")
        return 0
    client = MexcPublicClient(config.base_url, config.timeout)
    contracts = {str(item.get("symbol", "")).upper(): item for item in client.get_contracts()}
    now_ms = int(time.time() * 1000)
    for position in selected:
        raw_spec = contracts.get(position.symbol)
        if raw_spec is None:
            raise ValueError(f"MEXC contract specification missing for {position.symbol}")
        spec = MexcContractSpec.from_payload(raw_spec)
        snapshot = client.get_order_book_depth(position.symbol, limit=1000)
        book = OrderBook(position.symbol)
        book.load_snapshot(snapshot, received_at_ms=int(time.time() * 1000))
        quote = build_execution_quote(book, spec, now_ms=int(time.time() * 1000))
        trade = portfolio.close_position(position.position_id, quote, now_ms=int(time.time() * 1000))
        portfolio.save(state_path)
        print(f"CLOSED {trade.position_id} {trade.symbol} {trade.direction} leverage={trade.leverage}x margin={trade.margin_used:.4f} netPnL={trade.net_pnl:.4f} USDT")
    portfolio.save(state_path)
    print(f"Equity: {portfolio.equity:.4f} USDT | open positions: {len(portfolio.positions)}")
    return 0




def run_strategy_report(args) -> int:
    report = build_strategy_learning_report(Path(args.strategy_model))
    print("BYBIT DEMO ONLINE STRATEGY LEARNING REPORT")
    print("Source: exchange-verified closed Demo trades only")
    print(f"Global samples: {report['sample_size']}")
    print(f"Regime-specific samples: {report['regime_sample_size']}")
    print("STRATEGY SUMMARY")
    if not report["strategies"]:
        print("No verified strategy outcomes recorded yet.")
    for item in report["strategies"]:
        print(
            f"{item['strategy']}: samples={item['samples']} wins={item['wins']} "
            f"losses={item['losses']} flat={item['breakeven']} "
            f"win_rate={item['win_rate_pct']:.2f}% "
            f"normalized_net_reward={item['normalized_net_reward']:.6f}"
        )
    print("STRATEGY BY MARKET REGIME")
    if not report["regimes"]:
        print("No regime-specific outcomes recorded yet.")
    for item in report["regimes"]:
        print(
            f"{item['strategy']} @ {item['regime']}: samples={item['samples']} "
            f"wins={item['wins']} losses={item['losses']} flat={item['breakeven']} "
            f"win_rate={item['win_rate_pct']:.2f}% "
            f"normalized_net_reward={item['normalized_net_reward']:.6f}"
        )
    return 0

def run_strategy_optimize(args) -> int:
    if not 2 <= args.replay_folds <= 10 or args.minimum_replay_trades < 1:
        raise ValueError("replay folds must be 2-10 and minimum trades must be positive")
    source = Path(args.replay_data)
    if source.stat().st_size > 25_000_000:
        raise ValueError("Historical replay dataset exceeds 25 MB")
    payload = json.loads(source.read_text(encoding="utf-8"))
    if not isinstance(payload, dict) or not isinstance(payload.get("candles"), list) or not isinstance(payload.get("signals"), list):
        raise ValueError("Replay dataset must contain candles and signals arrays")
    candles = []
    for row in payload["candles"]:
        if not isinstance(row, dict):
            raise ValueError("Invalid candle row")
        candles.append(Candle(
            symbol=str(row["symbol"]), interval=str(row["interval"]),
            timestamp=int(row["timestamp"]),
            open=Decimal(str(row["open"])), high=Decimal(str(row["high"])),
            low=Decimal(str(row["low"])), close=Decimal(str(row["close"])),
            volume=Decimal(str(row["volume"])),
            amount=Decimal(str(row["amount"])) if row.get("amount") is not None else None,
        ))
    signals = []
    for row in payload["signals"]:
        if not isinstance(row, dict):
            raise ValueError("Invalid replay signal row")
        signals.append(ReplaySignal(
            timestamp=int(row["timestamp"]),
            direction=str(row["direction"]).upper(),
            score=int(row["score"]),
        ))
    result = nested_walk_forward_search(
        candles, signals, default_replay_candidate_grid(),
        folds=args.replay_folds, minimum_trades=args.minimum_replay_trades,
    )
    output = Path(args.optimizer_report)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(result, indent=2, default=str), encoding="utf-8")
    print("NESTED WALK-FORWARD STRATEGY OPTIMIZATION")
    print(f"Status: {result['status']}")
    print(f"Candidate configurations: {result['training_candidates']}")
    print("Partitions: chronological 60% development / 20% validation / 20% untouched holdout")
    print(f"Automatic promotion: {result['automatic_promotion']}")
    print(f"Report: {output}")
    return 0 if result["status"] == "ELIGIBLE_FOR_REVIEW" else 1


def run_paper_reset_breaker(args) -> int:
    state_path = Path(args.paper_state)
    if not state_path.exists():
        raise ValueError("Paper portfolio state does not exist")
    portfolio = PaperPortfolio.load(state_path)
    portfolio.reset_circuit_breaker(acknowledge_risk=args.acknowledge_risk)
    portfolio.save(state_path)
    print("Paper circuit breaker manually reset; explicit risk acknowledgement accepted.")
    print(f"Equity: {portfolio.equity:.4f} USDT | open positions: {len(portfolio.positions)}")
    return 0

def run_ai_research(args) -> int:
    context_path = Path(args.research_context)
    performance = build_strategy_learning_report(Path(args.strategy_model))
    if args.live_bybit:
        result = research_live_bybit(performance=performance, limit=args.limit)
    else:
        context = json.loads(context_path.read_text(encoding="utf-8"))
        result = research_market(context, performance=performance)
    output = Path(args.ai_output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
    print("AI MARKET RESEARCH — RESEARCH ONLY")
    print(result["summary"])
    for item in result["proposals"]:
        print(f"{item['strategy']}: {item['reason']} | parameters={item['parameters']}")
    for risk in result["risks"]:
        print(f"RISK: {risk}")
    print(f"Report: {output}")
    print("No orders or execution settings were changed.")
    return 0


def run_ai_repair_generate(args) -> int:
    failure_log = Path(args.failure_log).read_text(encoding="utf-8")
    patch = generate_repair_patch(failure_log)
    patch_path = Path(args.repair_patch)
    patch_path.parent.mkdir(parents=True, exist_ok=True)
    patch_path.write_text(patch, encoding="utf-8")
    print(f"AI repair patch generated for isolated validation: {patch_path}")
    print("No code was executed or applied in this generation job.")
    return 0


def run_ai_repair_validate(args) -> int:
    patch = Path(args.repair_patch).read_text(encoding="utf-8")
    result = validate_repair_patch(patch)
    print("AI REPAIR CANDIDATE — SECRET-FREE ISOLATED CI VALIDATION PASSED")
    print(json.dumps(result, indent=2))
    print("The active checkout was not modified or deployed.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(prog="mexc-beast")
    parser.add_argument(
        "command", choices=("status", "config-check", "market-scan", "momentum-scan", "market-data", "market-replay", "ws-soak", "paper-scan", "paper-loop", "aggressive-paper-loop", "paper-status", "paper-report", "paper-close", "paper-close-all", "paper-reset-breaker", "strategy-report", "strategy-optimize", "ai-research", "ai-repair-generate", "ai-repair-validate")
    )
    parser.add_argument("--config", default="config/default.toml")
    parser.add_argument("--min-turnover", type=Decimal, default=Decimal("100000"))
    parser.add_argument("--max-spread-bps", type=Decimal, default=Decimal("30"))
    parser.add_argument("--min-volume-ratio", type=Decimal, default=Decimal("1.5"))
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--symbol", default="BTC_USDT", help="MEXC Futures contract symbol for market-data")
    parser.add_argument("--symbols", default="BTC_USDT", help="Comma-separated MEXC Futures symbols")
    parser.add_argument("--duration-seconds", type=float, default=60.0)
    parser.add_argument("--interval-seconds", type=float, default=15.0)
    parser.add_argument("--max-reconnects", type=int, default=5)
    parser.add_argument("--paper-state", default="reports/paper_portfolio.json")
    parser.add_argument("--strategy-model", default="reports/bybit_strategy_model.json")
    parser.add_argument("--research-context", default="reports/market_context.json")
    parser.add_argument("--live-bybit", action="store_true", help="Build fresh public Bybit Demo market context before AI research")
    parser.add_argument("--failure-log", default="reports/test_failures.txt")
    parser.add_argument("--ai-output", default="reports/ai_research.json")
    parser.add_argument("--repair-patch", default="reports/ai_repair_candidate.patch")
    parser.add_argument("--replay-data", default="reports/historical_replay.json")
    parser.add_argument("--optimizer-report", default="reports/strategy_optimizer.json")
    parser.add_argument("--replay-folds", type=int, default=4)
    parser.add_argument("--minimum-replay-trades", type=int, default=20)
    parser.add_argument("--journal-path", default="", help="Optional bounded JSONL order-book journal for paper-loop")
    parser.add_argument("--journal-max-bytes", type=int, default=5_000_000)
    parser.add_argument("--journal-max-files", type=int, default=4)
    parser.add_argument("--paper-balance", type=Decimal, default=Decimal("1000"))
    parser.add_argument("--position-id", default="")
    parser.add_argument("--acknowledge-risk", action="store_true")
    args = parser.parse_args()

    if args.limit < 1 or args.limit > 100:
        parser.error("--limit must be between 1 and 100")
    if args.command in {"momentum-scan", "paper-scan", "paper-loop", "aggressive-paper-loop"} and args.limit > 20:
        parser.error("--limit must be between 1 and 20")
    if not args.min_volume_ratio.is_finite() or args.min_volume_ratio <= 0:
        parser.error("--min-volume-ratio must be positive and finite")
    if not args.paper_balance.is_finite() or args.paper_balance <= 0:
        parser.error("--paper-balance must be positive and finite")
    if args.command == "paper-close" and not args.position_id:
        parser.error("paper-close requires --position-id")
    if args.duration_seconds <= 0 or args.interval_seconds <= 0:
        parser.error("--duration-seconds and --interval-seconds must be positive")
    if args.max_reconnects < 0:
        parser.error("--max-reconnects cannot be negative")

    try:
        config = load_config(Path(args.config))
        if args.command == "strategy-optimize":
            return run_strategy_optimize(args)
        elif args.command == "ai-research":
            return run_ai_research(args)
        elif args.command == "ai-repair-generate":
            return run_ai_repair_generate(args)
        elif args.command == "ai-repair-validate":
            return run_ai_repair_validate(args)
        elif args.command == "status":
            print(f"{config.app_name} v{__version__}")
            print(f"Mode: {config.mode}")
            print("Exchange: MEXC Futures")
            print("Live trading: DISABLED")
            print("Stage: public market data / paper-only")
        elif args.command == "config-check":
            print("Configuration OK")
            print(f"Max leverage: {config.max_leverage}")
        elif args.command == "market-scan":
            return run_market_scan(
                config, args.min_turnover, args.max_spread_bps, args.limit
            )
        elif args.command == "momentum-scan":
            return run_momentum_scan(
                config, args.min_turnover, args.max_spread_bps,
                args.limit, args.min_volume_ratio,
            )
        elif args.command == "market-data":
            return run_market_data(config, args.symbol.strip().upper())
        elif args.command == "market-replay":
            if not args.journal_path:
                parser.error("market-replay requires --journal-path")
            return run_market_replay(args)
        elif args.command == "paper-scan":
            return run_paper_scan(config, args)
        elif args.command == "paper-loop":
            return run_paper_loop(config, args)
        elif args.command == "aggressive-paper-loop":
            return run_paper_loop(config, args, aggressive=True)
        elif args.command == "paper-status":
            return run_paper_status(config, args)
        elif args.command == "paper-report":
            return run_paper_report(args)
        elif args.command == "strategy-report":
            return run_strategy_report(args)
        elif args.command in {"paper-close", "paper-close-all"}:
            return run_paper_close(config, args)
        elif args.command == "paper-reset-breaker":
            return run_paper_reset_breaker(args)
        else:
            symbols = [item.strip().upper() for item in args.symbols.split(",") if item.strip()]
            stream = MexcDepthStream(
                client=MexcPublicClient(config.base_url, config.timeout),
                symbols=symbols,
                stale_after_ms=int(config.max_age * 1000),
            )
            stats = stream.run(
                duration_seconds=args.duration_seconds,
                max_reconnects=args.max_reconnects,
            )
            print("MEXC FUTURES PUBLIC DEPTH WEBSOCKET SOAK")
            print("Mode: READ-ONLY / PAPER; no orders are sent")
            print(json.dumps(stats.summary(), indent=2))
            return 0 if not stats.errors and all(
                item["synchronized"] and item["fresh"]
                for item in stats.summary()["books"].values()
            ) else 1
    except (MexcPublicAPIError, MexcStreamError, OSError, ValueError, RuntimeError, KeyError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())