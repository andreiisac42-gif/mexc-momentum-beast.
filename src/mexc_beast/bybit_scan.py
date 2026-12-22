from __future__ import annotations

import argparse
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Callable

from mexc_beast.exchange.bybit_public import BybitPublicAPIError, BybitPublicClient
from mexc_beast.market.candles import Candle
from mexc_beast.strategies.multitimeframe import MomentumSignal, evaluate_momentum

INTERVALS = {"1": "Min1", "5": "Min5", "15": "Min15", "60": "Min60"}


@dataclass(frozen=True, slots=True)
class BybitSignalRow:
    symbol: str
    last_price: Decimal
    turnover_24h: Decimal
    spread_bps: Decimal
    signal: MomentumSignal | None
    rejection: tuple[str, ...]
    atr_pct: Decimal | None = None
    regime_confidence: Decimal = Decimal("0")
    chart_alignment: int = 0
    mark_price: Decimal | None = None
    candles_1m: tuple[Candle, ...] = ()


def _signal_context(signal: MomentumSignal | None, candles: list[Candle]) -> tuple[Decimal | None, Decimal, int]:
    """Extract measured volatility and strategy context; unknown data stays conservative."""
    if signal is None or len(candles) < 15:
        return None, Decimal("0"), 0
    ranges = []
    for index in range(max(1, len(candles) - 14), len(candles)):
        row, previous = candles[index], candles[index - 1]
        ranges.append(max(row.high - row.low, abs(row.high - previous.close),
                          abs(row.low - previous.close)))
    last = candles[-1].close
    atr_pct = (sum(ranges, Decimal("0")) / Decimal(len(ranges))) / last * Decimal("100")
    diagnostics = signal.chart_diagnostics
    alignment = 0
    confidence = Decimal("0")
    for item in diagnostics:
        if item.startswith("CHART_ALIGNMENT_") and "_OF_" in item:
            try:
                alignment = int(item.split("_")[2])
            except (ValueError, IndexError):
                alignment = 0
        elif item.startswith("REGIME_CONFIDENCE="):
            try:
                confidence = Decimal(item.split("=", 1)[1])
                if not confidence.is_finite() or not 0 <= confidence <= 1:
                    confidence = Decimal("0")
            except Exception:
                confidence = Decimal("0")
    return atr_pct, confidence, alignment


def _decimal(value: object) -> Decimal:
    try:
        result = Decimal(str(value))
        return result if result.is_finite() else Decimal("0")
    except Exception:
        return Decimal("0")


def scan_bybit(
    client: BybitPublicClient,
    *,
    limit: int = 10,
    minimum_turnover: Decimal = Decimal("1000000"),
    maximum_spread_bps: Decimal = Decimal("12"),
    minimum_score: int = 75,
    minimum_volume_ratio: Decimal = Decimal("1.0"),
    now_seconds: int | None = None,
    fetch_klines: Callable | None = None,
    watch_symbols: set[str] | None = None,
    diagnostics: dict[str, int] | None = None,
) -> tuple[BybitSignalRow, ...]:
    """Scan liquid USDT linear contracts using the existing four-timeframe strategy."""
    if not 1 <= limit <= 40:
        raise ValueError("limit must be between 1 and 40")
    now = int(time.time()) if now_seconds is None else int(now_seconds)
    instruments = {item.symbol: item for item in client.get_instruments()}
    tickers = client.get_tickers()
    instrument_matches = 0
    valid_books = 0
    liquid_candidates = 0
    watched = {str(symbol).upper() for symbol in (watch_symbols or set())}
    candidates = []
    for ticker in tickers:
        symbol = str(ticker.get("symbol", "")).upper()
        if symbol not in instruments:
            continue
        instrument_matches += 1
        last = _decimal(ticker.get("lastPrice"))
        mark = _decimal(ticker.get("markPrice"))
        bid, ask = _decimal(ticker.get("bid1Price")), _decimal(ticker.get("ask1Price"))
        turnover = _decimal(ticker.get("turnover24h"))
        if min(last, bid, ask, turnover) <= 0 or bid >= ask:
            continue
        valid_books += 1
        spread = (ask - bid) / ((ask + bid) / 2) * Decimal("10000")
        if ((turnover >= minimum_turnover and spread <= maximum_spread_bps)
                or symbol in watched):
            liquid_candidates += 1
            candidates.append((symbol, last, turnover, spread, mark))
    candidates.sort(key=lambda item: (item[2], -item[3]), reverse=True)
    selected_by_symbol = {item[0]: item for item in candidates[:limit]}
    # Keep open bot-owned positions in the market-data set even when they fall
    # outside the liquidity-ranked entry universe.
    for item in candidates:
        if item[0] in watched:
            selected_by_symbol[item[0]] = item
    selected = list(selected_by_symbol.values())
    if diagnostics is not None:
        diagnostics.update(
            tickers=len(tickers),
            instrument_matches=instrument_matches,
            valid_books=valid_books,
            liquid_candidates=liquid_candidates,
            analyzed=len(selected),
        )
    loader = fetch_klines or client.get_klines
    jobs = {}
    with ThreadPoolExecutor(max_workers=4) as pool:
        for symbol, *_ in selected:
            for bybit_interval in INTERVALS:
                jobs[(symbol, bybit_interval)] = pool.submit(
                    loader, symbol, bybit_interval, 120
                )
        output = []
        for symbol, last, turnover, spread, mark in selected:
            candle_map = {}
            rejected = ()
            try:
                for source_interval, target_interval in INTERVALS.items():
                    rows = jobs[(symbol, source_interval)].result()
                    candle_map[target_interval] = [
                        Candle(
                            symbol=symbol.replace("USDT", "_USDT"),
                            interval=target_interval,
                            timestamp=int(row.timestamp_ms // 1000),
                            open=row.open, high=row.high, low=row.low,
                            close=row.close, volume=row.volume, amount=row.turnover,
                        )
                        for row in rows
                    ]
                evaluation = evaluate_momentum(
                    symbol.replace("USDT", "_USDT"), candle_map,
                    now_seconds=now, minimum_score=min(minimum_score, 70),
                    minimum_volume_ratio=minimum_volume_ratio,
                    allow_three_timeframe_alignment=True,
                    allow_strong_min1_pullback=True,
                    allow_majority_countertrend=True,
                    allow_balanced_timeframe_exploration=True,
                )
                signal = replace(evaluation.signal, symbol=symbol) if evaluation.signal else None
                rejected = evaluation.rejection_reasons
                atr_pct, regime_confidence, chart_alignment = _signal_context(
                    signal, candle_map.get("Min1", [])
                )
            except Exception as exc:
                signal = None
                atr_pct, regime_confidence, chart_alignment = None, Decimal("0"), 0
                rejected = (f"MARKET_DATA_ERROR:{type(exc).__name__}",)
            output.append(BybitSignalRow(
                symbol, last, turnover, spread, signal, rejected,
                atr_pct, regime_confidence, chart_alignment, mark if mark > 0 else None,
                tuple(candle_map.get("Min1", ())),
            ))
    return tuple(sorted(output, key=lambda row: (
        row.signal.score if row.signal else -1, row.turnover_24h
    ), reverse=True))


def main() -> int:
    parser = argparse.ArgumentParser(description="Bybit Demo four-timeframe LONG/SHORT scanner")
    parser.add_argument("--limit", type=int, default=40)
    parser.add_argument("--min-turnover", type=Decimal, default=Decimal("1000000"))
    parser.add_argument("--max-spread-bps", type=Decimal, default=Decimal("12"))
    parser.add_argument("--minimum-score", type=int, default=75)
    parser.add_argument("--minimum-volume-ratio", type=Decimal, default=Decimal("1.5"))
    args = parser.parse_args()
    client = BybitPublicClient()  # Official Bybit Demo public market-data host.
    rows = scan_bybit(
        client, limit=args.limit, minimum_turnover=args.min_turnover,
        maximum_spread_bps=args.max_spread_bps, minimum_score=args.minimum_score,
        minimum_volume_ratio=args.minimum_volume_ratio,
    )
    print("BYBIT DEMO MARKET SCAN — PUBLIC DATA ONLY / NO ORDERS")
    print(f"Candidates: {len(rows)}")
    for row in rows:
        if row.signal:
            print(f"{row.symbol} {row.signal.direction} score={row.signal.score} "
                  f"price={row.last_price} turnover24h={row.turnover_24h:.0f} "
                  f"spread={row.spread_bps:.2f}bps volume={row.signal.volume_ratio:.2f}x "
                  f"ATR={row.atr_pct if row.atr_pct is not None else 'UNKNOWN'}% "
                  f"regime_conf={row.regime_confidence:.2f} chart={row.chart_alignment}/3")
        else:
            print(f"{row.symbol} NO_SIGNAL ({','.join(row.rejection)})")
    count = sum(row.signal is not None for row in rows)
    print(f"Qualified signals: {count}; execution: DISABLED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
