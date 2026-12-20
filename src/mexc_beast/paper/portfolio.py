from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Mapping

from mexc_beast.paper.execution import (
    ExecutionQuote, PaperExecutionConfig, PaperExecutionError,
    funding_cashflow, simulate_market_fill,
)

ZERO = Decimal("0")
ONE = Decimal("1")


class PortfolioError(ValueError):
    """Paper portfolio or risk-limit violation."""


def _dec(value: object, name: str, *, positive: bool = False) -> Decimal:
    try:
        result = value if isinstance(value, Decimal) else Decimal(str(value))
    except Exception as exc:
        raise PortfolioError(f"{name} must be a decimal number") from exc
    if not result.is_finite() or (positive and result <= ZERO):
        raise PortfolioError(f"{name} must be finite" + (" and positive" if positive else ""))
    return result


@dataclass(frozen=True, slots=True)
class PortfolioConfig:
    max_positions: int = 3
    max_leverage: Decimal = Decimal("3")
    max_position_notional: Decimal = Decimal("500")
    max_gross_exposure: Decimal = Decimal("1000")
    max_daily_loss_pct: Decimal = Decimal("3")
    max_drawdown_pct: Decimal = Decimal("10")
    execution: PaperExecutionConfig = PaperExecutionConfig()

    def validate(self) -> None:
        if self.max_positions < 1:
            raise PortfolioError("max_positions must be positive")
        for name in ("max_leverage", "max_position_notional", "max_gross_exposure",
                     "max_daily_loss_pct", "max_drawdown_pct"):
            value = _dec(getattr(self, name), name, positive=True)
            if name.endswith("_pct") and value >= Decimal("100"):
                raise PortfolioError(f"{name} must be below 100")
        if self.max_leverage < ONE:
            raise PortfolioError("max_leverage cannot be below 1")


@dataclass(slots=True)
class PaperPosition:
    position_id: str
    symbol: str
    direction: str
    quantity_base: Decimal
    entry_price: Decimal
    mark_price: Decimal
    entry_notional: Decimal
    entry_fee: Decimal
    leverage: Decimal
    margin_used: Decimal
    opened_at_ms: int
    funding_total: Decimal = ZERO
    best_favorable_price: Decimal | None = None
    last_funding_settle_ms: int | None = None

    @property
    def unrealized_pnl(self) -> Decimal:
        sign = ONE if self.direction == "LONG" else -ONE
        return sign * (self.mark_price - self.entry_price) * self.quantity_base

    @property
    def gross_notional(self) -> Decimal:
        return self.mark_price * self.quantity_base


@dataclass(frozen=True, slots=True)
class ClosedTrade:
    position_id: str
    symbol: str
    direction: str
    quantity_base: Decimal
    entry_price: Decimal
    exit_price: Decimal
    gross_pnl: Decimal
    entry_fee: Decimal
    exit_fee: Decimal
    funding: Decimal
    net_pnl: Decimal
    closed_at_ms: int
    # None means this is a legacy trade created before leverage auditing existed.
    leverage: Decimal | None = None
    margin_used: Decimal | None = None


@dataclass(slots=True)
class PaperPortfolio:
    initial_balance: Decimal
    config: PortfolioConfig = field(default_factory=PortfolioConfig)
    cash_balance: Decimal | None = None
    positions: dict[str, PaperPosition] = field(default_factory=dict)
    closed_trades: list[ClosedTrade] = field(default_factory=list)
    realized_net_pnl: Decimal = ZERO
    peak_equity: Decimal | None = None
    day_start_equity: Decimal | None = None
    day_key: str | None = None
    halted: bool = False
    halt_reason: str | None = None
    _next_id: int = 1

    def __post_init__(self) -> None:
        self.initial_balance = _dec(self.initial_balance, "initial_balance", positive=True)
        self.config.validate()
        if self.cash_balance is None:
            self.cash_balance = self.initial_balance
        else:
            self.cash_balance = _dec(self.cash_balance, "cash_balance")
        if self.peak_equity is None:
            self.peak_equity = self.initial_balance
        if self.day_start_equity is None:
            self.day_start_equity = self.initial_balance

    @property
    def used_margin(self) -> Decimal:
        return sum((p.margin_used for p in self.positions.values()), ZERO)

    @property
    def gross_exposure(self) -> Decimal:
        return sum((p.gross_notional for p in self.positions.values()), ZERO)

    @property
    def unrealized_pnl(self) -> Decimal:
        return sum((p.unrealized_pnl for p in self.positions.values()), ZERO)

    @property
    def equity(self) -> Decimal:
        return self.cash_balance + self.unrealized_pnl

    @property
    def available_balance(self) -> Decimal:
        return self.equity - self.used_margin

    def _risk_check(self, now_ms: int, *, allow_halted: bool = False) -> None:
        day = datetime.fromtimestamp(now_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d")
        if self.day_key is None:
            self.day_key = day
            self.day_start_equity = self.equity
        elif day != self.day_key:
            self.day_key = day
            self.day_start_equity = self.equity
        self.peak_equity = max(self.peak_equity, self.equity)
        if self.halted:
            if not allow_halted:
                raise PortfolioError(f"CIRCUIT_BREAKER_ACTIVE:{self.halt_reason}")
            return
        daily_loss = max(ZERO, self.day_start_equity - self.equity)
        daily_limit = self.day_start_equity * self.config.max_daily_loss_pct / Decimal("100")
        drawdown = max(ZERO, self.peak_equity - self.equity)
        drawdown_limit = self.peak_equity * self.config.max_drawdown_pct / Decimal("100")
        if daily_loss >= daily_limit:
            self.halted, self.halt_reason = True, "MAX_DAILY_LOSS"
        elif drawdown >= drawdown_limit:
            self.halted, self.halt_reason = True, "MAX_DRAWDOWN"
        if self.halted and not allow_halted:
            raise PortfolioError(f"CIRCUIT_BREAKER_TRIGGERED:{self.halt_reason}")

    def open_position(self, quote: ExecutionQuote, *, direction: str,
                      quantity_base: Decimal, leverage: Decimal,
                      now_ms: int) -> PaperPosition:
        if direction not in {"LONG", "SHORT"}:
            raise PortfolioError("direction must be LONG or SHORT")
        quantity = _dec(quantity_base, "quantity_base", positive=True)
        lev = _dec(leverage, "leverage", positive=True)
        self._risk_check(now_ms)
        if lev > self.config.max_leverage:
            raise PortfolioError("LEVERAGE_ABOVE_LIMIT")
        if len(self.positions) >= self.config.max_positions:
            raise PortfolioError("MAX_OPEN_POSITIONS")
        if any(p.symbol == quote.symbol for p in self.positions.values()):
            raise PortfolioError("POSITION_ALREADY_OPEN_FOR_SYMBOL")
        side = "BUY" if direction == "LONG" else "SELL"
        fill = simulate_market_fill(quote, side=side, quantity_base=quantity, now_ms=now_ms,
                                    config=self.config.execution)
        if fill.notional > self.config.max_position_notional:
            raise PortfolioError("POSITION_NOTIONAL_ABOVE_LIMIT")
        margin = fill.notional / lev
        if self.gross_exposure + fill.notional > self.config.max_gross_exposure:
            raise PortfolioError("MAX_GROSS_EXPOSURE")
        if margin + fill.fee > self.available_balance:
            raise PortfolioError("INSUFFICIENT_AVAILABLE_MARGIN")
        position = PaperPosition(
            position_id=f"P{self._next_id:08d}", symbol=quote.symbol, direction=direction,
            quantity_base=quantity, entry_price=fill.fill_price, mark_price=fill.fill_price,
            entry_notional=fill.notional, entry_fee=fill.fee, leverage=lev,
            margin_used=margin, opened_at_ms=now_ms,
            best_favorable_price=fill.fill_price,
        )
        self._next_id += 1
        self.cash_balance -= fill.fee
        self.positions[position.position_id] = position
        try:
            self._risk_check(now_ms)
        except PortfolioError:
            # Roll back an entry if its fee alone trips a configured loss limit.
            del self.positions[position.position_id]
            self.cash_balance += fill.fee
            raise
        return position

    def mark_prices(self, prices: Mapping[str, Decimal], *, now_ms: int) -> Decimal:
        self._risk_check(now_ms, allow_halted=True)
        for position in self.positions.values():
            if position.symbol in prices:
                position.mark_price = _dec(prices[position.symbol], "mark_price", positive=True)
                if position.best_favorable_price is None:
                    position.best_favorable_price = position.mark_price
                elif position.direction == "LONG":
                    position.best_favorable_price = max(position.best_favorable_price, position.mark_price)
                else:
                    position.best_favorable_price = min(position.best_favorable_price, position.mark_price)
        self._risk_check(now_ms, allow_halted=True)
        return self.equity

    def apply_funding(self, symbol: str, funding_rate: Decimal, *, settlement_time_ms: int, now_ms: int) -> Decimal:
        self._risk_check(now_ms, allow_halted=True)
        matches = [p for p in self.positions.values() if p.symbol == symbol]
        if len(matches) != 1:
            raise PortfolioError("OPEN_POSITION_NOT_FOUND")
        position = matches[0]
        if settlement_time_ms < 1 or settlement_time_ms > now_ms:
            raise PortfolioError("INVALID_FUNDING_SETTLEMENT_TIME")
        if position.last_funding_settle_ms is not None and settlement_time_ms <= position.last_funding_settle_ms:
            return ZERO
        position.last_funding_settle_ms = settlement_time_ms
        if settlement_time_ms <= position.opened_at_ms:
            return ZERO
        flow = funding_cashflow(
            direction=position.direction, position_notional=position.gross_notional,
            funding_rate=_dec(funding_rate, "funding_rate"),
        )
        position.funding_total += flow
        self.cash_balance += flow
        self._risk_check(now_ms, allow_halted=True)
        return flow

    def close_position(self, position_id: str, quote: ExecutionQuote, *, now_ms: int) -> ClosedTrade:
        # Circuit breaker blocks risk increases, never risk-reducing closes.
        self._risk_check(now_ms, allow_halted=True)
        position = self.positions.get(position_id)
        if position is None:
            raise PortfolioError("POSITION_NOT_FOUND")
        if quote.symbol != position.symbol:
            raise PortfolioError("CLOSE_QUOTE_SYMBOL_MISMATCH")
        side = "SELL" if position.direction == "LONG" else "BUY"
        fill = simulate_market_fill(quote, side=side, quantity_base=position.quantity_base,
                                    now_ms=now_ms, config=self.config.execution)
        sign = ONE if position.direction == "LONG" else -ONE
        gross = sign * (fill.fill_price - position.entry_price) * position.quantity_base
        net = gross - position.entry_fee - fill.fee + position.funding_total
        self.cash_balance += gross - fill.fee
        self.realized_net_pnl += net
        trade = ClosedTrade(
            position_id=position.position_id, symbol=position.symbol,
            direction=position.direction, quantity_base=position.quantity_base,
            entry_price=position.entry_price, exit_price=fill.fill_price,
            gross_pnl=gross, entry_fee=position.entry_fee, exit_fee=fill.fee,
            funding=position.funding_total, net_pnl=net, closed_at_ms=now_ms,
            leverage=position.leverage, margin_used=position.margin_used,
        )
        del self.positions[position_id]
        self.closed_trades.append(trade)
        self._risk_check(now_ms, allow_halted=True)
        return trade

    def reset_circuit_breaker(self, *, acknowledge_risk: bool = False) -> None:
        if self.positions:
            raise PortfolioError("CLOSE_OPEN_POSITIONS_BEFORE_RESET")
        if not acknowledge_risk:
            raise PortfolioError("EXPLICIT_RISK_ACKNOWLEDGEMENT_REQUIRED")
        self.halted = False
        self.halt_reason = None
        self.peak_equity = self.equity
        self.day_start_equity = self.equity

    def save(self, path: str | Path) -> None:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = self.to_dict()
        fd, temp_name = tempfile.mkstemp(prefix=target.name + ".", suffix=".tmp", dir=target.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(payload, stream, sort_keys=True, separators=(",", ":"))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp_name, target)
        except Exception:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
            raise

    def to_dict(self) -> dict[str, object]:
        def encode(value):
            if isinstance(value, Decimal):
                return str(value)
            if hasattr(value, "__dataclass_fields__"):
                return {k: encode(v) for k, v in asdict(value).items()}
            if isinstance(value, dict):
                return {str(k): encode(v) for k, v in value.items()}
            if isinstance(value, list):
                return [encode(v) for v in value]
            return value
        return {
            "schema_version": 1, "initial_balance": str(self.initial_balance),
            "cash_balance": str(self.cash_balance), "config": encode(self.config),
            "positions": {k: encode(v) for k, v in self.positions.items()},
            "closed_trades": [encode(v) for v in self.closed_trades],
            "realized_net_pnl": str(self.realized_net_pnl), "peak_equity": str(self.peak_equity),
            "day_start_equity": str(self.day_start_equity), "day_key": self.day_key,
            "halted": self.halted, "halt_reason": self.halt_reason, "next_id": self._next_id,
        }

    @classmethod
    def load(cls, path: str | Path) -> "PaperPortfolio":
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
        except Exception as exc:
            raise PortfolioError("PORTFOLIO_STATE_UNREADABLE") from exc
        if data.get("schema_version") != 1:
            raise PortfolioError("UNSUPPORTED_PORTFOLIO_SCHEMA")
        cfg_data = dict(data["config"])
        exec_data = cfg_data.pop("execution", {})
        cfg = PortfolioConfig(**{
            **cfg_data,
            "max_leverage": Decimal(cfg_data["max_leverage"]),
            "max_position_notional": Decimal(cfg_data["max_position_notional"]),
            "max_gross_exposure": Decimal(cfg_data["max_gross_exposure"]),
            "max_daily_loss_pct": Decimal(cfg_data["max_daily_loss_pct"]),
            "max_drawdown_pct": Decimal(cfg_data["max_drawdown_pct"]),
            "execution": PaperExecutionConfig(**{k: Decimal(v) if k.endswith("_bps") else v
                                                  for k, v in exec_data.items()}),
        })
        positions = {}
        for key, raw in data["positions"].items():
            values = dict(raw)
            for name in ("quantity_base", "entry_price", "mark_price", "entry_notional",
                         "entry_fee", "leverage", "margin_used", "funding_total"):
                values[name] = Decimal(values[name])
            if values.get("best_favorable_price") is not None:
                values["best_favorable_price"] = Decimal(values["best_favorable_price"])
            positions[key] = PaperPosition(**values)
        trades = []
        for raw in data["closed_trades"]:
            values = dict(raw)
            for name in ("quantity_base", "entry_price", "exit_price", "gross_pnl",
                         "entry_fee", "exit_fee", "funding", "net_pnl"):
                values[name] = Decimal(values[name])
            for name in ("leverage", "margin_used"):
                values[name] = Decimal(values[name]) if values.get(name) is not None else None
            trades.append(ClosedTrade(**values))
        return cls(
            initial_balance=Decimal(data["initial_balance"]), config=cfg,
            cash_balance=Decimal(data["cash_balance"]), positions=positions,
            closed_trades=trades, realized_net_pnl=Decimal(data["realized_net_pnl"]),
            peak_equity=Decimal(data["peak_equity"]),
            day_start_equity=Decimal(data["day_start_equity"]), day_key=data["day_key"],
            halted=bool(data["halted"]), halt_reason=data["halt_reason"],
            _next_id=int(data["next_id"]),
        )
