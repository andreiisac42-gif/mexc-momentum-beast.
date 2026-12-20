from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Literal

ZERO = Decimal("0")
BPS = Decimal("10000")


class PaperExecutionError(ValueError):
    """Raised when a paper execution request or market quote is invalid."""


def _positive(value: Decimal, name: str, *, allow_zero: bool = False) -> Decimal:
    if not isinstance(value, Decimal) or not value.is_finite():
        raise PaperExecutionError(f"{name} must be a finite Decimal")
    if value < ZERO or (not allow_zero and value == ZERO):
        raise PaperExecutionError(f"{name} must be {'non-negative' if allow_zero else 'positive'}")
    return value


@dataclass(frozen=True, slots=True)
class ExecutionQuote:
    """A read-only top-of-book quote.

    Depth values are USDT notional estimates supplied by the caller. They must
    already account for the MEXC contract multiplier; raw contract counts are
    not valid depth notionals.
    """
    symbol: str
    bid: Decimal
    ask: Decimal
    observed_at_ms: int
    bid_depth_notional: Decimal
    ask_depth_notional: Decimal
    synchronized: bool = True


@dataclass(frozen=True, slots=True)
class PaperExecutionConfig:
    taker_fee_bps: Decimal = Decimal("5")
    base_slippage_bps: Decimal = Decimal("1")
    impact_coefficient_bps: Decimal = Decimal("2")
    max_slippage_bps: Decimal = Decimal("25")
    stale_after_ms: int = 2_000


@dataclass(frozen=True, slots=True)
class PaperFill:
    symbol: str
    side: str
    quantity_base: Decimal
    reference_mid: Decimal
    fill_price: Decimal
    notional: Decimal
    fee: Decimal
    slippage_bps: Decimal
    observed_at_ms: int


def validate_execution_config(config: PaperExecutionConfig) -> None:
    _positive(config.taker_fee_bps, "taker_fee_bps", allow_zero=True)
    _positive(config.base_slippage_bps, "base_slippage_bps", allow_zero=True)
    _positive(config.impact_coefficient_bps, "impact_coefficient_bps", allow_zero=True)
    _positive(config.max_slippage_bps, "max_slippage_bps")
    if config.stale_after_ms < 1:
        raise PaperExecutionError("stale_after_ms must be positive")
    if config.base_slippage_bps > config.max_slippage_bps:
        raise PaperExecutionError("base slippage cannot exceed maximum slippage")


def simulate_market_fill(
    quote: ExecutionQuote,
    *,
    side: Literal["BUY", "SELL"] | str,
    quantity_base: Decimal,
    now_ms: int,
    config: PaperExecutionConfig = PaperExecutionConfig(),
) -> PaperFill:
    """Conservative taker fill model; never sends an exchange order.

    Fill price crosses the spread, then adds adverse base slippage and a
    bounded depth-sensitive impact term. BUY fills are worse when price rises;
    SELL fills are worse when price falls.
    """
    validate_execution_config(config)
    if side not in {"BUY", "SELL"}:
        raise PaperExecutionError("side must be BUY or SELL")
    _positive(quantity_base, "quantity_base")
    _positive(quote.bid, "bid")
    _positive(quote.ask, "ask")
    _positive(quote.bid_depth_notional, "bid_depth_notional")
    _positive(quote.ask_depth_notional, "ask_depth_notional")
    if not quote.symbol or quote.ask <= quote.bid:
        raise PaperExecutionError("quote must have a symbol and a positive uncrossed spread")
    if not quote.synchronized:
        raise PaperExecutionError("UNSYNCHRONIZED_MARKET_QUOTE")
    age = int(now_ms) - int(quote.observed_at_ms)
    if age < 0 or age > config.stale_after_ms:
        raise PaperExecutionError("STALE_MARKET_QUOTE")

    mid = (quote.bid + quote.ask) / Decimal("2")
    reference = quote.ask if side == "BUY" else quote.bid
    requested_notional = quantity_base * mid
    available_depth = quote.ask_depth_notional if side == "BUY" else quote.bid_depth_notional
    impact = config.impact_coefficient_bps * requested_notional / available_depth
    slippage = min(config.max_slippage_bps, config.base_slippage_bps + impact)
    adverse_factor = slippage / BPS
    fill_price = (
        reference * (Decimal("1") + adverse_factor)
        if side == "BUY"
        else reference * (Decimal("1") - adverse_factor)
    )
    if fill_price <= ZERO:
        raise PaperExecutionError("simulated fill price is not positive")
    notional = quantity_base * fill_price
    fee = notional * config.taker_fee_bps / BPS
    return PaperFill(
        symbol=quote.symbol,
        side=side,
        quantity_base=quantity_base,
        reference_mid=mid,
        fill_price=fill_price,
        notional=notional,
        fee=fee,
        slippage_bps=slippage,
        observed_at_ms=int(now_ms),
    )


def funding_cashflow(
    *,
    direction: Literal["LONG", "SHORT"] | str,
    position_notional: Decimal,
    funding_rate: Decimal,
) -> Decimal:
    """Return signed USDT cashflow: positive is received, negative is paid.

    Under the usual perpetual convention, positive funding is paid by longs
    and received by shorts. The caller must pass the rate for the exact
    funding settlement timestamp; this function does not forecast funding.
    """
    if direction not in {"LONG", "SHORT"}:
        raise PaperExecutionError("direction must be LONG or SHORT")
    _positive(position_notional, "position_notional", allow_zero=True)
    if not isinstance(funding_rate, Decimal) or not funding_rate.is_finite():
        raise PaperExecutionError("funding_rate must be a finite Decimal")
    signed = position_notional * funding_rate
    return -signed if direction == "LONG" else signed
