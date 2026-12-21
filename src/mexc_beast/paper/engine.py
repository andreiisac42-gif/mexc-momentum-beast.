from __future__ import annotations

from dataclasses import dataclass
from functools import wraps
import threading
from decimal import Decimal
from typing import Mapping

from mexc_beast.exchange.mexc.contract_specs import MexcContractSpec, ContractSpecError
from mexc_beast.market.order_book import OrderBook
from mexc_beast.market.order_flow import (
    OrderFlowMetrics, confirm_momentum_with_order_flow,
)
from mexc_beast.market.regime import leverage_cap_for_regime
from mexc_beast.paper.execution import (
    ExecutionQuote, PaperExecutionError, simulate_market_fill,
)
from mexc_beast.paper.exits import ExitPolicy, evaluate_exit
from mexc_beast.paper.leverage import choose_auto_leverage
from mexc_beast.paper.portfolio import (
    ClosedTrade, PaperPortfolio, PaperPosition, PortfolioError,
)
from mexc_beast.strategies.multitimeframe import MomentumSignal

ZERO = Decimal("0")
ONE = Decimal("1")


def _synchronized(method):
    @wraps(method)
    def wrapped(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)
    return wrapped



def build_execution_quote(book: OrderBook, contract_spec: MexcContractSpec, *, now_ms: int, depth_levels: int = 10) -> ExecutionQuote:
    """Convert a fresh contract-count book into a base-unit/USDT paper quote."""
    if book.symbol != contract_spec.symbol:
        raise PaperExecutionError("ORDER_BOOK_CONTRACT_SPEC_MISMATCH")
    if not 1 <= depth_levels <= 100:
        raise PaperExecutionError("depth_levels must be between 1 and 100")
    if not book.is_fresh(now_ms):
        raise PaperExecutionError("STALE_OR_UNSYNCHRONIZED_ORDER_BOOK")
    best_bid, best_ask = book.best_bid, book.best_ask
    if best_bid is None or best_ask is None or best_ask[0] <= best_bid[0]:
        raise PaperExecutionError("INVALID_OR_CROSSED_ORDER_BOOK")
    bids = sorted(book.bids.items(), key=lambda item: item[0], reverse=True)[:depth_levels]
    asks = sorted(book.asks.items(), key=lambda item: item[0])[:depth_levels]
    bid_notional = sum((qty * contract_spec.contract_size * price for price, qty in bids), ZERO)
    ask_notional = sum((qty * contract_spec.contract_size * price for price, qty in asks), ZERO)
    if bid_notional <= ZERO or ask_notional <= ZERO:
        raise PaperExecutionError("EMPTY_CONVERTED_BOOK_DEPTH")
    return ExecutionQuote(symbol=book.symbol, bid=best_bid[0], ask=best_ask[0],
        observed_at_ms=book.received_at_ms, bid_depth_notional=bid_notional,
        ask_depth_notional=ask_notional, synchronized=book.synchronized)


@dataclass(frozen=True, slots=True)
class PaperEngineConfig:
    minimum_score: int = 75
    minimum_volume_ratio: Decimal = Decimal("1.5")
    position_equity_fraction: Decimal = Decimal("0.10")
    leverage: Decimal = Decimal("2")
    maximum_spread_bps: Decimal = Decimal("30")
    minimum_abs_imbalance: Decimal = Decimal("0.10")
    maximum_book_age_ms: int = 2_000
    auto_leverage: bool = False
    recovery_sizing: bool = False
    recovery_multiplier: Decimal = Decimal("1.5")
    maximum_recovery_steps: int = 2
    aggressive_order_flow: bool = False
    recovery_minimum_score: int = 75
    recovery_minimum_volume_ratio: Decimal = Decimal("1.0")
    max_trade_risk_fraction: Decimal = Decimal("0.005")
    max_recovery_risk_fraction: Decimal = Decimal("0.0075")
    minimum_stop_distance_pct: Decimal = Decimal("0.16")
    maximum_recovery_total_multiplier: Decimal = Decimal("1.5")
    require_full_timeframe_alignment: bool = False
    minimum_chart_alignment: int = 0
    long_rsi_min: Decimal = Decimal("40")
    long_rsi_max: Decimal = Decimal("68")
    short_rsi_min: Decimal = Decimal("32")
    short_rsi_max: Decimal = Decimal("60")
    minimum_extra_indicator_votes: int = 0
    minimum_auto_leverage: Decimal = Decimal("1")

    def validate(self) -> None:
        if not 1 <= self.minimum_score <= 100:
            raise ValueError("minimum_score must be between 1 and 100")
        if not 1 <= self.recovery_minimum_score <= 100:
            raise ValueError("recovery_minimum_score must be between 1 and 100")
        for name in ("minimum_volume_ratio", "position_equity_fraction", "leverage",
                     "maximum_spread_bps", "minimum_abs_imbalance", "recovery_multiplier",
                     "recovery_minimum_volume_ratio", "max_trade_risk_fraction",
                     "max_recovery_risk_fraction", "minimum_stop_distance_pct",
                     "maximum_recovery_total_multiplier", "long_rsi_min", "long_rsi_max",
                     "short_rsi_min", "short_rsi_max", "minimum_auto_leverage"):
            value = getattr(self, name)
            if not value.is_finite() or value <= ZERO:
                raise ValueError(f"{name} must be positive and finite")
        if (self.long_rsi_min >= self.long_rsi_max or self.short_rsi_min >= self.short_rsi_max
                or self.long_rsi_min < ZERO or self.long_rsi_max > Decimal("100")
                or self.short_rsi_min < ZERO or self.short_rsi_max > Decimal("100")):
            raise ValueError("directional RSI bounds must be ordered within 0..100")
        if self.minimum_chart_alignment < 0 or self.minimum_chart_alignment > 3:
            raise ValueError("minimum_chart_alignment must be between 0 and 3")
        if not 0 <= self.minimum_extra_indicator_votes <= 6:
            raise ValueError("minimum_extra_indicator_votes must be between 0 and 6")
        if self.minimum_auto_leverage < ONE or self.minimum_auto_leverage > Decimal("500"):
            raise ValueError("minimum_auto_leverage must be between 1 and 500")
        if self.position_equity_fraction > ONE:
            raise ValueError("position_equity_fraction cannot exceed 1")
        if self.max_trade_risk_fraction > Decimal("0.02"):
            raise ValueError("max_trade_risk_fraction cannot exceed 2%")
        if self.max_recovery_risk_fraction > Decimal("0.02"):
            raise ValueError("max_recovery_risk_fraction cannot exceed 2%")
        if self.max_recovery_risk_fraction < self.max_trade_risk_fraction:
            raise ValueError("max_recovery_risk_fraction cannot be below max_trade_risk_fraction")
        if self.minimum_abs_imbalance > ONE:
            raise ValueError("minimum_abs_imbalance cannot exceed 1")
        if self.maximum_recovery_steps < 0 or self.maximum_recovery_steps > 3:
            raise ValueError("maximum_recovery_steps must be between 0 and 3")
        if self.maximum_book_age_ms < 1:
            raise ValueError("maximum_book_age_ms must be positive")


@dataclass(frozen=True, slots=True)
class PaperExitExecution:
    position_id: str
    reason: str
    trade: ClosedTrade | None = None


@dataclass(frozen=True, slots=True)
class PaperEntryDecision:
    accepted: bool
    reason: str
    position: PaperPosition | None = None
    target_notional: Decimal = ZERO


class PaperTradingEngine:
    """Fail-closed coordinator from aligned research signal to paper position."""

    def __init__(self, portfolio: PaperPortfolio,
                 config: PaperEngineConfig = PaperEngineConfig()) -> None:
        config.validate()
        self._lock = threading.RLock()
        self.portfolio = portfolio
        self.config = config

    @_synchronized
    def evaluate_entry(self, signal: MomentumSignal, metrics: OrderFlowMetrics,
                       quote: ExecutionQuote, *, contract_spec: MexcContractSpec,
                       now_ms: int) -> PaperEntryDecision:
        cfg = self.config
        if signal.symbol != quote.symbol or signal.symbol != metrics.symbol or signal.symbol != contract_spec.symbol:
            return PaperEntryDecision(False, "SYMBOL_MISMATCH")
        if signal.direction not in {"LONG", "SHORT"}:
            return PaperEntryDecision(False, "INVALID_SIGNAL_DIRECTION")
        if signal.score < cfg.minimum_score:
            return PaperEntryDecision(False, "SIGNAL_SCORE_BELOW_MINIMUM")
        if signal.volume_ratio < cfg.minimum_volume_ratio:
            return PaperEntryDecision(False, "VOLUME_RATIO_BELOW_MINIMUM")
        age = now_ms - metrics.received_at_ms
        if age < 0 or age > cfg.maximum_book_age_ms:
            return PaperEntryDecision(False, "STALE_ORDER_FLOW_METRICS")
        if quote.observed_at_ms > now_ms or now_ms - quote.observed_at_ms > cfg.maximum_book_age_ms:
            return PaperEntryDecision(False, "STALE_EXECUTION_QUOTE")
        if not quote.synchronized:
            return PaperEntryDecision(False, "UNSYNCHRONIZED_EXECUTION_QUOTE")
        confirmation = confirm_momentum_with_order_flow(
            signal.direction, metrics,
            minimum_abs_imbalance=cfg.minimum_abs_imbalance,
            maximum_spread_bps=cfg.maximum_spread_bps,
        )
        if not confirmation.confirmed:
            if not cfg.aggressive_order_flow or confirmation.reason != "ORDER_FLOW_NOT_ALIGNED":
                return PaperEntryDecision(False, confirmation.reason)
            # Aggressive paper profile: do not reject a valid momentum setup for
            # merely neutral/mildly opposing depth. Reject only when both depth
            # imbalance and microprice independently show strong opposition.
            strongly_opposed_depth = (
                metrics.imbalance <= Decimal("-0.25") if signal.direction == "LONG"
                else metrics.imbalance >= Decimal("0.25")
            )
            strongly_opposed_microprice = (
                metrics.microprice_edge_bps <= Decimal("-1.5") if signal.direction == "LONG"
                else metrics.microprice_edge_bps >= Decimal("1.5")
            )
            if strongly_opposed_depth and strongly_opposed_microprice:
                return PaperEntryDecision(False, "ORDER_FLOW_STRONGLY_OPPOSED")
        
        chart_alignment = 0
        extra_indicator_votes = None
        extra_indicator_total = None
        rsi_value = None
        regime_name = "UNKNOWN"
        regime_bias = "NEUTRAL"
        regime_confidence: int | None = None
        for diagnostic in signal.chart_diagnostics:
            if diagnostic.startswith("CHART_ALIGNMENT_"):
                try:
                    chart_alignment = int(diagnostic.split("_")[2])
                except (ValueError, IndexError):
                    chart_alignment = 0
            elif diagnostic.startswith("INDICATOR_ALIGNMENT_"):
                try:
                    parts = diagnostic.split("_")
                    extra_indicator_votes = int(parts[2])
                    extra_indicator_total = int(parts[4])
                except (ValueError, IndexError):
                    extra_indicator_votes = None
            elif diagnostic.startswith("RSI14="):
                try:
                    rsi_value = Decimal(diagnostic.split("=", 1)[1])
                except Exception:
                    rsi_value = None
            elif diagnostic.startswith("REGIME_NAME="):
                regime_name = diagnostic.split("=", 1)[1]
            elif diagnostic.startswith("REGIME_BIAS="):
                regime_bias = diagnostic.split("=", 1)[1]
            elif diagnostic.startswith("REGIME_CONFIDENCE="):
                try:
                    regime_confidence = int(diagnostic.split("=", 1)[1])
                except ValueError:
                    regime_confidence = None
        if cfg.require_full_timeframe_alignment and (
            len(signal.timeframe_returns) != 4
            or any(frame.direction != signal.direction for frame in signal.timeframe_returns)
        ):
            return PaperEntryDecision(False, "FULL_TIMEFRAME_CONFLUENCE_REQUIRED")
        if chart_alignment < cfg.minimum_chart_alignment:
            return PaperEntryDecision(False, "CHART_CONFLUENCE_BELOW_MINIMUM")
        if cfg.minimum_chart_alignment and rsi_value is None:
            return PaperEntryDecision(False, "CHART_RSI_UNAVAILABLE")
        if (cfg.minimum_extra_indicator_votes
                and (extra_indicator_votes is None or extra_indicator_total != 6)):
            return PaperEntryDecision(False, "EXTRA_INDICATOR_DATA_UNAVAILABLE")
        if (cfg.minimum_extra_indicator_votes
                and extra_indicator_votes < cfg.minimum_extra_indicator_votes):
            return PaperEntryDecision(False, "EXTRA_INDICATOR_CONFLUENCE_BELOW_MINIMUM")
        if rsi_value is not None:
            rsi_min, rsi_max = (
                (cfg.long_rsi_min, cfg.long_rsi_max) if signal.direction == "LONG"
                else (cfg.short_rsi_min, cfg.short_rsi_max)
            )
            if not rsi_min <= rsi_value <= rsi_max:
                return PaperEntryDecision(False, "RSI_ENTRY_ZONE_REJECTED")
        mid = (quote.bid + quote.ask) / Decimal("2")
        if mid <= ZERO or quote.ask <= quote.bid:
            return PaperEntryDecision(False, "INVALID_EXECUTION_QUOTE")
        leverage = cfg.leverage
        recovery_step = 0
        atr_pct = ZERO
        if cfg.auto_leverage:
            returns = tuple(abs(item.percent_return) for item in signal.timeframe_returns)
            loss_streak = 0
            for trade in reversed(self.portfolio.closed_trades):
                if trade.net_pnl < ZERO:
                    loss_streak += 1
                else:
                    break
            timeframe_alignment = sum(
                1 for frame in signal.timeframe_returns
                if frame.direction == signal.direction
            )
            atr_pct = ZERO
            for diagnostic in signal.chart_diagnostics:
                if diagnostic.startswith("ATR14_PCT="):
                    try:
                        atr_pct = Decimal(diagnostic.split("=", 1)[1])
                    except Exception:
                        atr_pct = ZERO
            direction_sign = ONE if signal.direction == "LONG" else -ONE
            flow_aligned = (
                metrics.imbalance * direction_sign > ZERO
                and metrics.microprice_edge_bps * direction_sign > ZERO
            )
            signed_microprice_edge = metrics.microprice_edge_bps * direction_sign
            drawdown_pct = (
                max(ZERO, self.portfolio.peak_equity - self.portfolio.equity)
                / max(ONE, self.portfolio.peak_equity) * Decimal("100")
            )
            decision = choose_auto_leverage(
                score=signal.score, volume_ratio=signal.volume_ratio,
                imbalance=metrics.imbalance, spread_bps=metrics.spread_bps,
                timeframe_returns_pct=returns,
                available_balance=self.portfolio.available_balance,
                equity=self.portfolio.equity,
                requested_cap=Decimal("500"),
                contract_cap=self.portfolio.config.max_leverage,
                drawdown_pct=drawdown_pct, loss_streak=loss_streak,
                timeframe_alignment=timeframe_alignment,
                chart_alignment=chart_alignment, flow_aligned=flow_aligned,
                microprice_edge_bps=signed_microprice_edge, atr_pct=atr_pct,
            )
            # A missing regime is not a low-confidence regime. In particular,
            # insufficient higher-timeframe history must not silently clamp every
            # otherwise valid auto-leverage decision to 3x. The independent
            # signal/flow/volatility/drawdown/contract limits still apply.
            if regime_name != "UNKNOWN" and regime_confidence is not None:
                regime_cap = leverage_cap_for_regime(
                    regime_name, signal.direction, regime_bias, regime_confidence
                )
                leverage = min(decision.leverage, regime_cap)
            else:
                leverage = decision.leverage
            if leverage < cfg.minimum_auto_leverage:
                return PaperEntryDecision(
                    False,
                    f"AUTO_LEVERAGE_BELOW_MINIMUM:{leverage}x<{cfg.minimum_auto_leverage}x",
                )
            full_timeframe_alignment = (
                len(signal.timeframe_returns) == 4
                and all(frame.direction == signal.direction for frame in signal.timeframe_returns)
            )
            recovery_eligible = (
                signal.score >= cfg.recovery_minimum_score
                and signal.volume_ratio >= cfg.recovery_minimum_volume_ratio
                and full_timeframe_alignment
                and confirmation.confirmed
            )
            recovery_step = (
                min(loss_streak, cfg.maximum_recovery_steps)
                if cfg.recovery_sizing and recovery_eligible else 0
            )
        # Bound recovery to a small total risk-budget increase; never compound
        # 1.75x repeatedly into an unbounded martingale.
        recovery_factor = min(
            cfg.maximum_recovery_total_multiplier,
            cfg.recovery_multiplier ** recovery_step,
        )
        equity_budget = self.portfolio.equity * cfg.position_equity_fraction * recovery_factor
        max_return = max((abs(item.percent_return) for item in signal.timeframe_returns), default=ZERO)
        stop_distance_fraction = max(
            cfg.minimum_stop_distance_pct / Decimal("100"),
            max_return / Decimal("100") * Decimal("2"),
            atr_pct / Decimal("100") * Decimal("1.5"),
            metrics.spread_bps / Decimal("10000") * Decimal("4"),
        )
        risk_fraction = min(
            cfg.max_trade_risk_fraction * recovery_factor,
            cfg.max_recovery_risk_fraction,
        )
        risk_limited_notional = self.portfolio.equity * risk_fraction / stop_distance_fraction
        equity_budget = min(equity_budget, risk_limited_notional)
        exposure_room = self.portfolio.config.max_gross_exposure - self.portfolio.gross_exposure
        margin_room = max(ZERO, self.portfolio.available_balance) * leverage
        target = min(equity_budget, self.portfolio.config.max_position_notional,
                     exposure_room, margin_room)
        target *= Decimal("0.98")
        if target <= ZERO:
            return PaperEntryDecision(False, "NO_AVAILABLE_RISK_BUDGET")
        try:
            _, quantity = contract_spec.quantity_for_notional(target, mid)
        except ContractSpecError as exc:
            return PaperEntryDecision(False, str(exc))
        try:
            position = self.portfolio.open_position(
                quote, direction=signal.direction, quantity_base=quantity,
                leverage=leverage, now_ms=now_ms,
            )
        except (PortfolioError, PaperExecutionError) as exc:
            return PaperEntryDecision(False, str(exc))
        chart_summary = (
            f" chart={','.join(signal.chart_diagnostics)}"
            if signal.chart_diagnostics else ""
        )
        reason = (
            f"PAPER_POSITION_OPENED leverage={leverage}x recovery_step={recovery_step} "
            f"risk_budget={risk_fraction * Decimal('100'):.3f}% stop_distance={stop_distance_fraction * Decimal('100'):.3f}%{chart_summary}"
            if cfg.auto_leverage else f"PAPER_POSITION_OPENED{chart_summary}"
        )
        return PaperEntryDecision(True, reason, position, position.entry_notional)

    @_synchronized
    def manage_exits(self, quotes: Mapping[str, ExecutionQuote], *, now_ms: int,
                     policy: ExitPolicy = ExitPolicy(),
                     opposite_signals: Mapping[str, bool] | None = None,
                     position_ids: set[str] | None = None) -> tuple[PaperExitExecution, ...]:
        """Mark positions and execute protective exits using fresh paper quotes.

        A latched portfolio circuit breaker attempts to flatten every position;
        missing or stale quotes leave the position open and the breaker latched.
        """
        policy.validate()
        fresh_quotes = {symbol: quote for symbol, quote in quotes.items()
                        if quote.synchronized and 0 <= now_ms - quote.observed_at_ms <= self.portfolio.config.execution.stale_after_ms}
        marks = {symbol: (quote.bid + quote.ask) / Decimal("2") for symbol, quote in fresh_quotes.items()}
        try:
            self.portfolio.mark_prices(marks, now_ms=now_ms)
        except PortfolioError:
            if not self.portfolio.halted:
                raise
        results: list[PaperExitExecution] = []
        for position in list(self.portfolio.positions.values()):
            if position_ids is not None and position.position_id not in position_ids:
                continue
            if self.portfolio.halted:
                reason, should_exit = "CIRCUIT_BREAKER_FLATTEN", True
            else:
                quote = fresh_quotes.get(position.symbol)
                estimated_net_pnl = None
                if quote is not None:
                    close_side = "SELL" if position.direction == "LONG" else "BUY"
                    estimated_fill = simulate_market_fill(
                        quote, side=close_side, quantity_base=position.quantity_base,
                        now_ms=now_ms, config=self.portfolio.config.execution,
                    )
                    sign = ONE if position.direction == "LONG" else -ONE
                    estimated_net_pnl = (
                        sign * (estimated_fill.fill_price - position.entry_price)
                        * position.quantity_base
                        - position.entry_fee - estimated_fill.fee + position.funding_total
                    )
                decision = evaluate_exit(
                    position, now_ms=now_ms, policy=policy,
                    opposite_signal=bool((opposite_signals or {}).get(position.symbol, False)),
                    estimated_net_pnl=estimated_net_pnl,
                )
                reason, should_exit = decision.reason, decision.should_exit
            if not should_exit:
                continue
            quote = fresh_quotes.get(position.symbol)
            if quote is None:
                results.append(PaperExitExecution(position.position_id, reason + ":NO_FRESH_QUOTE"))
                continue
            try:
                trade = self.portfolio.close_position(position.position_id, quote, now_ms=now_ms)
                results.append(PaperExitExecution(position.position_id, reason, trade))
            except (PortfolioError, PaperExecutionError) as exc:
                results.append(PaperExitExecution(position.position_id, reason + ":" + str(exc)))
        return tuple(results)
