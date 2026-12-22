from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Iterable, Sequence

from mexc_beast.market.candles import Candle

ZERO = Decimal("0")
ONE = Decimal("1")
BPS = Decimal("10000")
HUNDRED = Decimal("100")


class ReplayError(ValueError):
    """Invalid historical replay input or configuration."""


@dataclass(frozen=True, slots=True)
class ReplaySignal:
    timestamp: int
    direction: str
    score: int


@dataclass(frozen=True, slots=True)
class ReplayConfig:
    initial_balance: Decimal = Decimal("1000")
    position_equity_fraction: Decimal = Decimal("0.10")
    taker_fee_bps: Decimal = Decimal("5")
    slippage_bps: Decimal = Decimal("3")
    minimum_score: int = 75
    emergency_loss_pct: Decimal = Decimal("3")
    trailing_activation_pct: Decimal = Decimal("1.5")
    trailing_distance_pct: Decimal = Decimal("0.75")
    max_holding_bars: int = 240
    max_drawdown_pct: Decimal = Decimal("10")
    max_daily_loss_pct: Decimal = Decimal("3")

    def validate(self) -> None:
        for name in ("initial_balance", "position_equity_fraction",
                     "taker_fee_bps", "slippage_bps", "emergency_loss_pct",
                     "trailing_activation_pct", "trailing_distance_pct",
                     "max_drawdown_pct", "max_daily_loss_pct"):
            value = getattr(self, name)
            if not isinstance(value, Decimal) or not value.is_finite() or value <= ZERO:
                raise ReplayError(f"{name} must be positive and finite")
        if self.position_equity_fraction > ONE:
            raise ReplayError("position_equity_fraction cannot exceed 1")
        if self.slippage_bps >= BPS:
            raise ReplayError("slippage_bps must be below 10000")
        if self.emergency_loss_pct >= HUNDRED or self.trailing_activation_pct >= HUNDRED:
            raise ReplayError("exit percentages must be below 100")
        if self.trailing_distance_pct >= HUNDRED or self.max_drawdown_pct >= HUNDRED or self.max_daily_loss_pct >= HUNDRED:
            raise ReplayError("trailing distance and drawdown must be below 100")
        if not 1 <= self.minimum_score <= 100 or self.max_holding_bars < 1:
            raise ReplayError("invalid score or max_holding_bars")


@dataclass(frozen=True, slots=True)
class ReplayTrade:
    symbol: str
    direction: str
    signal_timestamp: int
    entry_timestamp: int
    exit_timestamp: int
    entry_price: Decimal
    exit_price: Decimal
    quantity_base: Decimal
    gross_pnl: Decimal
    entry_fee: Decimal
    exit_fee: Decimal
    net_pnl: Decimal
    exit_reason: str


@dataclass(frozen=True, slots=True)
class BacktestReport:
    symbol: str
    bars: int
    trades: tuple[ReplayTrade, ...]
    initial_balance: Decimal
    final_balance: Decimal
    net_pnl: Decimal
    total_fees: Decimal
    total_return_pct: Decimal
    max_drawdown_pct: Decimal
    wins: int
    losses: int
    win_rate_pct: Decimal
    profit_factor: Decimal | None
    halted: bool
    halt_reason: str | None


@dataclass(frozen=True, slots=True)
class WalkForwardReport:
    folds: tuple[BacktestReport, ...]
    total_trades: int
    aggregate_net_pnl: Decimal
    profitable_folds: int


@dataclass(slots=True)
class _OpenReplayPosition:
    direction: str
    signal_timestamp: int
    entry_timestamp: int
    entry_price: Decimal
    quantity: Decimal
    entry_fee: Decimal
    entry_notional: Decimal
    best_price: Decimal
    bars_held: int = 0


def _validate_bars(candles: Sequence[Candle]) -> str:
    if len(candles) < 2:
        raise ReplayError("at least two candles are required")
    symbol = candles[0].symbol
    if candles[0].interval != "Min1":
        raise ReplayError("replay currently requires Min1 candles")
    previous = None
    for candle in candles:
        if candle.symbol != symbol or candle.interval != "Min1":
            raise ReplayError("mixed symbol or interval in replay candles")
        if previous is not None and candle.timestamp != previous + 60:
            raise ReplayError("REPLAY_CANDLE_GAP_OR_DUPLICATE")
        if (min(candle.open, candle.high, candle.low, candle.close) <= ZERO
                or candle.high < max(candle.open, candle.close, candle.low)
                or candle.low > min(candle.open, candle.close, candle.high)):
            raise ReplayError("invalid OHLC range")
        previous = candle.timestamp
    return symbol


def _adverse_price(price: Decimal, direction: str, *, entry: bool, slip_bps: Decimal) -> Decimal:
    buy = (direction == "LONG" and entry) or (direction == "SHORT" and not entry)
    factor = slip_bps / BPS
    return price * (ONE + factor if buy else ONE - factor)


def run_replay(
    candles: Sequence[Candle],
    signals: Iterable[ReplaySignal],
    *,
    config: ReplayConfig = ReplayConfig(),
) -> BacktestReport:
    """Run a conservative one-position OHLC replay with next-bar-open fills.

    Signals are timestamped at the close of a Min1 candle. Entries and exits
    execute no earlier than the following candle open. This replay uses fixed
    fee/slippage assumptions; it does not model historical order-book depth,
    funding settlements, liquidation tiers or real queue position.
    """
    config.validate()
    symbol = _validate_bars(candles)
    by_timestamp: dict[int, ReplaySignal] = {}
    valid_signal_times = {candle.close_timestamp for candle in candles}
    for signal in signals:
        if signal.timestamp not in valid_signal_times:
            raise ReplayError("signal timestamp must match a closed candle")
        if signal.direction not in {"LONG", "SHORT"} or not 1 <= signal.score <= 100:
            raise ReplayError("invalid replay signal")
        if signal.timestamp in by_timestamp:
            raise ReplayError("duplicate replay signal timestamp")
        by_timestamp[signal.timestamp] = signal

    balance = config.initial_balance
    peak_equity = balance
    max_drawdown = ZERO
    position: _OpenReplayPosition | None = None
    pending_entry: ReplaySignal | None = None
    pending_exit: str | None = None
    trades: list[ReplayTrade] = []
    halted = False
    halt_reason = None
    day_key = None
    day_start_equity = balance

    def close_position(bar: Candle, reason: str, price: Decimal) -> None:
        nonlocal balance, position
        if position is None:
            return
        exit_price = _adverse_price(price, position.direction, entry=False,
                                    slip_bps=config.slippage_bps)
        sign = ONE if position.direction == "LONG" else -ONE
        gross = sign * (exit_price - position.entry_price) * position.quantity
        exit_fee = exit_price * position.quantity * config.taker_fee_bps / BPS
        net = gross - position.entry_fee - exit_fee
        balance += gross - exit_fee
        trades.append(ReplayTrade(
            symbol=symbol, direction=position.direction,
            signal_timestamp=position.signal_timestamp,
            entry_timestamp=position.entry_timestamp,
            exit_timestamp=bar.timestamp, entry_price=position.entry_price,
            exit_price=exit_price, quantity_base=position.quantity,
            gross_pnl=gross, entry_fee=position.entry_fee, exit_fee=exit_fee,
            net_pnl=net, exit_reason=reason,
        ))
        position = None

    for index, bar in enumerate(candles):
        # Pending decisions from the previous candle execute at this bar's open.
        if position is not None and pending_exit is not None:
            close_position(bar, pending_exit, bar.open)
            pending_exit = None
        if position is None and pending_entry is not None and not halted:
            signal = pending_entry
            entry_price = _adverse_price(bar.open, signal.direction, entry=True,
                                         slip_bps=config.slippage_bps)
            notional = balance * config.position_equity_fraction
            quantity = notional / entry_price
            entry_fee = notional * config.taker_fee_bps / BPS
            balance -= entry_fee
            position = _OpenReplayPosition(
                direction=signal.direction, signal_timestamp=signal.timestamp,
                entry_timestamp=bar.timestamp, entry_price=entry_price,
                quantity=quantity, entry_fee=entry_fee, entry_notional=notional,
                best_price=entry_price,
            )
            pending_entry = None

        if position is not None:
            position.bars_held += 1
            mark = bar.close
            if position.direction == "LONG":
                position.best_price = max(position.best_price, mark)
                favorable_pct = (position.best_price - position.entry_price) / position.entry_price * HUNDRED
                trailing_price = position.best_price * (ONE - config.trailing_distance_pct / HUNDRED)
                emergency = (position.entry_price - mark) * position.quantity >= position.entry_notional * config.emergency_loss_pct / HUNDRED
                trailing = favorable_pct >= config.trailing_activation_pct and mark <= trailing_price
            else:
                position.best_price = min(position.best_price, mark)
                favorable_pct = (position.entry_price - position.best_price) / position.entry_price * HUNDRED
                trailing_price = position.best_price * (ONE + config.trailing_distance_pct / HUNDRED)
                emergency = (mark - position.entry_price) * position.quantity >= position.entry_notional * config.emergency_loss_pct / HUNDRED
                trailing = favorable_pct >= config.trailing_activation_pct and mark >= trailing_price
            current_signal = by_timestamp.get(bar.close_timestamp)
            opposite = current_signal is not None and current_signal.score >= config.minimum_score and current_signal.direction != position.direction
            if emergency:
                pending_exit = "EMERGENCY_LOSS_LIMIT"
            elif trailing:
                pending_exit = "TRAILING_PROFIT_RETRACE"
            elif opposite:
                pending_exit = "OPPOSITE_SIGNAL"
            elif position.bars_held >= config.max_holding_bars:
                pending_exit = "MAX_HOLDING_BARS"
        elif not halted:
            current_signal = by_timestamp.get(bar.close_timestamp)
            if current_signal is not None and current_signal.score >= config.minimum_score:
                pending_entry = current_signal

        unrealized = ZERO
        if position is not None:
            sign = ONE if position.direction == "LONG" else -ONE
            unrealized = sign * (bar.close - position.entry_price) * position.quantity
        equity = balance + unrealized
        peak_equity = max(peak_equity, equity)
        drawdown_pct = (peak_equity - equity) / peak_equity * HUNDRED
        max_drawdown = max(max_drawdown, drawdown_pct)
        day = str(bar.close_timestamp // 86400)
        if day_key is None or day != day_key:
            day_key = day
            day_start_equity = equity
        daily_loss = max(ZERO, day_start_equity - equity)
        if not halted and daily_loss >= day_start_equity * config.max_daily_loss_pct / HUNDRED:
            halted, halt_reason = True, "MAX_DAILY_LOSS"
            if position is not None:
                pending_exit = "CIRCUIT_BREAKER"
        if not halted and (peak_equity - equity) >= peak_equity * config.max_drawdown_pct / HUNDRED:
            halted, halt_reason = True, "MAX_DRAWDOWN"
            if position is not None:
                pending_exit = "CIRCUIT_BREAKER"
        if index == len(candles) - 1:
            if position is not None:
                close_position(bar, pending_exit or "END_OF_DATA", bar.close)
            pending_entry = None

    net_pnl = balance - config.initial_balance
    wins = sum(1 for trade in trades if trade.net_pnl > ZERO)
    losses = sum(1 for trade in trades if trade.net_pnl < ZERO)
    gross_profit = sum((trade.net_pnl for trade in trades if trade.net_pnl > ZERO), ZERO)
    gross_loss = -sum((trade.net_pnl for trade in trades if trade.net_pnl < ZERO), ZERO)
    profit_factor = gross_profit / gross_loss if gross_loss > ZERO else None
    fees = sum((trade.entry_fee + trade.exit_fee for trade in trades), ZERO)
    return BacktestReport(
        symbol=symbol, bars=len(candles), trades=tuple(trades),
        initial_balance=config.initial_balance, final_balance=balance,
        net_pnl=net_pnl, total_fees=fees,
        total_return_pct=net_pnl / config.initial_balance * HUNDRED,
        max_drawdown_pct=max_drawdown, wins=wins, losses=losses,
        win_rate_pct=(Decimal(wins) / Decimal(len(trades)) * HUNDRED if trades else ZERO),
        profit_factor=profit_factor, halted=halted, halt_reason=halt_reason,
    )


def walk_forward_replay(
    candles: Sequence[Candle],
    signals: Iterable[ReplaySignal],
    *,
    folds: int = 4,
    config: ReplayConfig = ReplayConfig(),
) -> WalkForwardReport:
    """Evaluate chronological non-overlapping out-of-sample folds.

    This is a walk-forward measurement, not parameter fitting: each fold is
    evaluated with the supplied fixed configuration and an independent balance.
    """
    _validate_bars(candles)
    if folds < 2 or folds > len(candles) // 2:
        raise ReplayError("folds must be between 2 and candle count")
    signal_rows = tuple(signals)
    valid_times = {candle.close_timestamp for candle in candles}
    if any(signal.timestamp not in valid_times for signal in signal_rows):
        raise ReplayError("signal timestamp must match a closed candle")
    base, remainder = divmod(len(candles), folds)
    reports: list[BacktestReport] = []
    start = 0
    for fold_index in range(folds):
        size = base + (1 if fold_index < remainder else 0)
        chunk = candles[start:start + size]
        start += size
        start_time = chunk[0].timestamp
        end_time = chunk[-1].close_timestamp
        fold_signals = [s for s in signal_rows if chunk[0].close_timestamp <= s.timestamp <= end_time]
        reports.append(run_replay(chunk, fold_signals, config=config))
    return WalkForwardReport(
        folds=tuple(reports),
        total_trades=sum(len(report.trades) for report in reports),
        aggregate_net_pnl=sum((report.net_pnl for report in reports), ZERO),
        profitable_folds=sum(1 for report in reports if report.net_pnl > ZERO),
    )
