from __future__ import annotations

from dataclasses import dataclass
import re
from decimal import Decimal, InvalidOperation


ZERO = Decimal("0")
ONE = Decimal("1")
BPS = Decimal("10000")
MEXC_SYMBOL_RE = re.compile(r"^[A-Z0-9]{2,30}_[A-Z0-9]{2,20}$")


def as_decimal(value: object) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return ZERO
    return result if result.is_finite() else ZERO


def is_active_usdt_perpetual(contract: dict) -> bool:
    """Keep enabled USDT-settled perpetuals; do not hide symbols by popularity."""
    try:
        state = int(contract.get("state", -1))
        future_type = int(contract.get("futureType", -1))
        pair_type = int(contract.get("type", 1))
    except (TypeError, ValueError):
        return False
    return (
        state == 0
        and future_type == 1
        and pair_type != 2
        and str(contract.get("quoteCoin", "")).upper() == "USDT"
        and str(contract.get("settleCoin", "")).upper() == "USDT"
        and bool(MEXC_SYMBOL_RE.fullmatch(str(contract.get("symbol", "")).strip().upper()))
    )


@dataclass(frozen=True, slots=True)
class ScanRow:
    symbol: str
    last_price: Decimal
    bid: Decimal
    ask: Decimal
    turnover_24h: Decimal
    spread_bps: Decimal
    funding_rate: Decimal
    open_interest: Decimal
    change_24h: Decimal
    is_hot: bool
    is_new: bool


def build_scan_rows(contracts: list[dict], tickers: list[dict]) -> list[ScanRow]:
    ticker_by_symbol = {
        str(item.get("symbol", "")).strip().upper(): item
        for item in tickers
        if item.get("symbol")
        and MEXC_SYMBOL_RE.fullmatch(str(item.get("symbol", "")).strip().upper())
    }
    rows: list[ScanRow] = []
    for contract in contracts:
        if not is_active_usdt_perpetual(contract):
            continue
        symbol = str(contract["symbol"]).strip().upper()
        ticker = ticker_by_symbol.get(symbol)
        if ticker is None:
            continue

        last = as_decimal(ticker.get("lastPrice"))
        bid = as_decimal(ticker.get("bid1"))
        ask = as_decimal(ticker.get("ask1"))
        turnover = as_decimal(ticker.get("amount24"))
        if min(last, bid, ask, turnover) <= ZERO or bid > ask:
            continue

        mid = (bid + ask) / Decimal("2")
        spread = (ask - bid) / mid * BPS
        rows.append(
            ScanRow(
                symbol=symbol,
                last_price=last,
                bid=bid,
                ask=ask,
                turnover_24h=turnover,
                spread_bps=spread,
                funding_rate=as_decimal(ticker.get("fundingRate")),
                open_interest=as_decimal(ticker.get("holdVol")),
                change_24h=as_decimal(ticker.get("riseFallRate")),
                is_hot=bool(contract.get("isHot", False)),
                is_new=bool(contract.get("isNew", False)),
            )
        )
    return sorted(rows, key=lambda row: row.turnover_24h, reverse=True)


def filter_scan_rows(
    rows: list[ScanRow],
    min_turnover: Decimal,
    max_spread_bps: Decimal,
) -> list[ScanRow]:
    if min_turnover < ZERO or max_spread_bps <= ZERO:
        raise ValueError("Turnover must be non-negative and max spread must be positive")
    return [
        row for row in rows
        if row.turnover_24h >= min_turnover and row.spread_bps <= max_spread_bps
    ]


def rank_momentum_universe(rows: list[ScanRow], limit: int) -> list[ScanRow]:
    """Select a liquid but momentum-aware universe instead of turnover-only top-N.

    Percentile ranks keep the score scale stable across small and large universes.
    Turnover remains the dominant factor; large 24h movers and exchange hot/new
    flags help surface contracts where short-lived opportunities may be forming.
    """
    if not 1 <= limit <= 100:
        raise ValueError("limit must be between 1 and 100")
    if not rows:
        return []
    count = len(rows)
    liquidity = sorted(rows, key=lambda row: row.turnover_24h, reverse=True)
    momentum = sorted(rows, key=lambda row: abs(row.change_24h), reverse=True)
    liquidity_rank = {row.symbol: index for index, row in enumerate(liquidity)}
    momentum_rank = {row.symbol: index for index, row in enumerate(momentum)}
    denominator = Decimal(max(1, count - 1))
    def score(row: ScanRow) -> Decimal:
        liquidity_score = ONE - Decimal(liquidity_rank[row.symbol]) / denominator
        momentum_score = ONE - Decimal(momentum_rank[row.symbol]) / denominator
        activity_bonus = Decimal("1") if row.is_hot or row.is_new else ZERO
        return (liquidity_score * Decimal("0.40")
                + momentum_score * Decimal("0.45")
                + activity_bonus * Decimal("0.15"))
    return sorted(rows, key=lambda row: (score(row), row.turnover_24h), reverse=True)[:limit]
