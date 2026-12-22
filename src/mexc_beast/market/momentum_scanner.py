from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from decimal import Decimal
from typing import Callable

from mexc_beast.exchange.mexc.public_client import MexcPublicAPIError
from mexc_beast.market.candles import (
    MOMENTUM_INTERVALS,
    CandleDataError,
    parse_mexc_klines,
)
from mexc_beast.market.scanner import ScanRow
from mexc_beast.strategies.multitimeframe import (
    MomentumSignal,
    evaluate_momentum,
)


@dataclass(frozen=True, slots=True)
class MomentumScanItem:
    symbol: str
    turnover_24h: Decimal
    spread_bps: Decimal
    signal: MomentumSignal | None
    rejection_reasons: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class MomentumScanResult:
    items: tuple[MomentumScanItem, ...]

    @property
    def signals(self) -> tuple[MomentumScanItem, ...]:
        return tuple(item for item in self.items if item.signal is not None)


def scan_momentum_candidates(
    rows: list[ScanRow],
    fetch_klines: Callable[[str, str], object],
    *,
    now_seconds: int,
    minimum_score: int = 75,
    minimum_volume_ratio: Decimal = Decimal("1.5"),
    max_symbols: int = 10,
    allow_three_timeframe_alignment: bool = False,
) -> MomentumScanResult:
    """Evaluate liquid MEXC contracts with a globally bounded candle worker pool.

    All symbol/timeframe requests share one fixed-size executor. This keeps
    network concurrency bounded while allowing the scan to progress across
    symbols instead of waiting for each symbol's four intervals in turn.
    Missing, stale, malformed, or inconsistent timeframe data rejects a symbol;
    no partial signal is emitted.
    """
    if not 1 <= max_symbols <= 20:
        raise ValueError("max_symbols must be between 1 and 20")
    if now_seconds <= 0:
        raise ValueError("now_seconds must be positive")
    selected = rows[:max_symbols]
    results: list[MomentumScanItem] = []

    # One shared pool bounds total in-flight HTTP requests across the
    # entire scan (not four new workers for each symbol).
    with ThreadPoolExecutor(max_workers=len(MOMENTUM_INTERVALS)) as executor:
        pending = {
            (row.symbol, interval): executor.submit(
                fetch_klines, row.symbol, interval
            )
            for row in selected
            for interval in MOMENTUM_INTERVALS
        }

        for row in selected:
            by_interval = {}
            rejection: tuple[str, ...] = ()
            # Read in stable timeframe order so results do not depend on which
            # network request happened to finish first.
            for interval in MOMENTUM_INTERVALS:
                try:
                    payload = pending[(row.symbol, interval)].result()
                    by_interval[interval] = parse_mexc_klines(
                        row.symbol, interval, payload
                    )
                except MexcPublicAPIError:
                    rejection = (f"{interval}_PUBLIC_API_ERROR",)
                    break
                except (CandleDataError, TypeError, ValueError):
                    rejection = (f"{interval}_INVALID_CANDLE_PAYLOAD",)
                    break

            if rejection:
                results.append(MomentumScanItem(
                    row.symbol, row.turnover_24h, row.spread_bps, None, rejection
                ))
                continue

            evaluation = evaluate_momentum(
                row.symbol,
                by_interval,
                now_seconds=now_seconds,
                minimum_score=minimum_score,
                minimum_volume_ratio=minimum_volume_ratio,
                allow_three_timeframe_alignment=allow_three_timeframe_alignment,
            )
            results.append(MomentumScanItem(
                row.symbol, row.turnover_24h, row.spread_bps,
                evaluation.signal, evaluation.rejection_reasons,
            ))

    results.sort(
        key=lambda item: (
            item.signal.score if item.signal is not None else -1,
            item.turnover_24h,
        ),
        reverse=True,
    )
    return MomentumScanResult(tuple(results))
