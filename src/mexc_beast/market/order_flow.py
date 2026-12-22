from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

from mexc_beast.market.order_book import OrderBook

ZERO = Decimal("0")
ONE = Decimal("1")
HUNDRED = Decimal("100")
BPS = Decimal("10000")


class OrderFlowError(ValueError):
    """Raised when order-flow settings or book data are invalid."""


@dataclass(frozen=True, slots=True)
class OrderFlowMetrics:
    symbol: str
    levels_used: int
    bid_depth_quantity: Decimal
    ask_depth_quantity: Decimal
    imbalance: Decimal
    spread_bps: Decimal
    mid_price: Decimal
    microprice: Decimal
    microprice_edge_bps: Decimal
    received_at_ms: int


@dataclass(frozen=True, slots=True)
class OrderFlowDecision:
    confirmed: bool
    reason: str
    direction: str
    imbalance: Decimal | None = None
    spread_bps: Decimal | None = None


def calculate_order_flow(
    book: OrderBook,
    *,
    now_ms: int,
    levels: int = 10,
) -> OrderFlowMetrics:
    """Calculate conservative top-of-book depth pressure from a fresh local book.

    MEXC depth quantities are contract quantities. The imbalance is dimensionless;
    absolute depth must not be interpreted as base-asset or USDT notional without
    applying the contract multiplier from the exchange contract specification.
    """
    if levels < 1 or levels > 100:
        raise OrderFlowError("levels must be between 1 and 100")
    if not book.is_fresh(now_ms):
        raise OrderFlowError("STALE_OR_UNSYNCHRONIZED_ORDER_BOOK")
    bid = book.best_bid
    ask = book.best_ask
    if bid is None or ask is None or book.mid_price is None:
        raise OrderFlowError("INCOMPLETE_ORDER_BOOK")
    bid_price, bid_quantity = bid
    ask_price, ask_quantity = ask
    if bid_price <= ZERO or ask_price <= bid_price:
        raise OrderFlowError("INVALID_OR_CROSSED_ORDER_BOOK")

    bid_levels = sorted(book.bids.items(), key=lambda item: item[0], reverse=True)[:levels]
    ask_levels = sorted(book.asks.items(), key=lambda item: item[0])[:levels]
    if not bid_levels or not ask_levels:
        raise OrderFlowError("INCOMPLETE_ORDER_BOOK")

    # Nearer levels receive greater weight. Both sides use identical weights.
    weighted_bid = sum(
        (quantity / Decimal(index + 1) for index, (_, quantity) in enumerate(bid_levels)),
        ZERO,
    )
    weighted_ask = sum(
        (quantity / Decimal(index + 1) for index, (_, quantity) in enumerate(ask_levels)),
        ZERO,
    )
    total_weighted = weighted_bid + weighted_ask
    if total_weighted <= ZERO:
        raise OrderFlowError("EMPTY_ORDER_BOOK_DEPTH")

    imbalance = (weighted_bid - weighted_ask) / total_weighted
    mid = (bid_price + ask_price) / Decimal("2")
    spread_bps = (ask_price - bid_price) / mid * BPS
    top_total = bid_quantity + ask_quantity
    if top_total <= ZERO:
        raise OrderFlowError("EMPTY_TOP_OF_BOOK")
    microprice = (
        ask_price * bid_quantity + bid_price * ask_quantity
    ) / top_total
    microprice_edge_bps = (microprice - mid) / mid * BPS

    return OrderFlowMetrics(
        symbol=book.symbol,
        levels_used=min(len(bid_levels), len(ask_levels)),
        bid_depth_quantity=weighted_bid,
        ask_depth_quantity=weighted_ask,
        imbalance=imbalance,
        spread_bps=spread_bps,
        mid_price=mid,
        microprice=microprice,
        microprice_edge_bps=microprice_edge_bps,
        received_at_ms=int(book.received_at_ms),
    )


def confirm_momentum_with_order_flow(
    direction: Literal["LONG", "SHORT"] | str,
    metrics: OrderFlowMetrics,
    *,
    minimum_abs_imbalance: Decimal = Decimal("0.10"),
    maximum_spread_bps: Decimal = Decimal("30"),
    minimum_depth_quantity: Decimal = ZERO,
) -> OrderFlowDecision:
    """Require fresh-book pressure to agree with a research momentum direction."""
    if direction not in {"LONG", "SHORT"}:
        raise OrderFlowError("direction must be LONG or SHORT")
    for name, value in (
        ("minimum_abs_imbalance", minimum_abs_imbalance),
        ("maximum_spread_bps", maximum_spread_bps),
        ("minimum_depth_quantity", minimum_depth_quantity),
    ):
        if not value.is_finite():
            raise OrderFlowError(f"{name} must be finite")
    if not ZERO < minimum_abs_imbalance <= ONE:
        raise OrderFlowError("minimum_abs_imbalance must be in (0, 1]")
    if maximum_spread_bps <= ZERO:
        raise OrderFlowError("maximum_spread_bps must be positive")
    if minimum_depth_quantity < ZERO:
        raise OrderFlowError("minimum_depth_quantity cannot be negative")

    total_depth = metrics.bid_depth_quantity + metrics.ask_depth_quantity
    if total_depth < minimum_depth_quantity:
        return OrderFlowDecision(False, "INSUFFICIENT_BOOK_DEPTH", direction,
                                 metrics.imbalance, metrics.spread_bps)
    if metrics.spread_bps > maximum_spread_bps:
        return OrderFlowDecision(False, "SPREAD_ABOVE_LIMIT", direction,
                                 metrics.imbalance, metrics.spread_bps)

    aligned = (
        metrics.imbalance >= minimum_abs_imbalance
        if direction == "LONG"
        else metrics.imbalance <= -minimum_abs_imbalance
    )
    if not aligned:
        return OrderFlowDecision(False, "ORDER_FLOW_NOT_ALIGNED", direction,
                                 metrics.imbalance, metrics.spread_bps)
    return OrderFlowDecision(True, "ORDER_FLOW_CONFIRMED", direction,
                             metrics.imbalance, metrics.spread_bps)
