from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True, slots=True)
class RiskContext:
    equity: Decimal
    daily_pnl: Decimal
    proposed_notional: Decimal
    current_total_notional: Decimal
    open_positions: int
    leverage: int
    market_data_fresh: bool


@dataclass(frozen=True, slots=True)
class RiskDecision:
    allowed: bool
    reason: str


def check_trade(ctx: RiskContext, *, max_leverage: int,
                position_risk: Decimal, total_exposure: Decimal,
                daily_loss: Decimal, max_positions: int) -> RiskDecision:
    if ctx.equity <= 0 or ctx.proposed_notional <= 0:
        return RiskDecision(False, "INVALID_EQUITY_OR_NOTIONAL")
    if ctx.leverage < 1 or ctx.leverage > max_leverage:
        return RiskDecision(False, "LEVERAGE_LIMIT")
    if not ctx.market_data_fresh:
        return RiskDecision(False, "STALE_MARKET_DATA")
    if ctx.open_positions < 0 or ctx.open_positions >= max_positions:
        return RiskDecision(False, "OPEN_POSITION_LIMIT")
    if ctx.daily_pnl <= -(ctx.equity * daily_loss):
        return RiskDecision(False, "DAILY_LOSS_LIMIT")
    if ctx.proposed_notional > ctx.equity * position_risk * ctx.leverage:
        return RiskDecision(False, "POSITION_SIZE_LIMIT")
    if ctx.current_total_notional + ctx.proposed_notional > ctx.equity * total_exposure:
        return RiskDecision(False, "TOTAL_EXPOSURE_LIMIT")
    return RiskDecision(True, "APPROVED_FOR_PAPER_ONLY")
