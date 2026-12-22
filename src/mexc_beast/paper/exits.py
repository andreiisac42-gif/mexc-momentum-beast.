from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from mexc_beast.paper.portfolio import PaperPosition

ZERO = Decimal("0")
HUNDRED = Decimal("100")


@dataclass(frozen=True, slots=True)
class ExitPolicy:
    emergency_loss_pct: Decimal = Decimal("3.0")
    trailing_activation_pct: Decimal = Decimal("1.5")
    trailing_distance_pct: Decimal = Decimal("0.75")
    max_holding_ms: int = 14_400_000
    trailing_enabled: bool = True
    take_profit_pct: Decimal = ZERO
    time_exit_enabled: bool = False
    structural_loss_cut_pct: Decimal = Decimal("0.75")

    def validate(self) -> None:
        for name in ("emergency_loss_pct", "trailing_activation_pct", "trailing_distance_pct"):
            value = getattr(self, name)
            if not value.is_finite() or value <= ZERO or value >= HUNDRED:
                raise ValueError(f"{name} must be between 0 and 100")
        if (not self.take_profit_pct.is_finite()
                or self.take_profit_pct < ZERO or self.take_profit_pct >= HUNDRED):
            raise ValueError("take_profit_pct must be zero (disabled) or between 0 and 100")
        if (not self.structural_loss_cut_pct.is_finite()
                or self.structural_loss_cut_pct <= ZERO
                or self.structural_loss_cut_pct >= self.emergency_loss_pct):
            raise ValueError("structural_loss_cut_pct must be positive and below emergency_loss_pct")
        if self.max_holding_ms < 1:
            raise ValueError("max_holding_ms must be positive")


@dataclass(frozen=True, slots=True)
class ExitDecision:
    should_exit: bool
    reason: str


def evaluate_exit(position: PaperPosition, *, now_ms: int,
                  policy: ExitPolicy = ExitPolicy(),
                  opposite_signal: bool = False,
                  estimated_net_pnl: Decimal | None = None) -> ExitDecision:
    """Evaluate market/risk exits and an optional hard maximum holding time."""
    policy.validate()
    if now_ms < position.opened_at_ms:
        return ExitDecision(True, "INVALID_TIME_ORDER")
    # At high simulated leverage, margin is the binding loss boundary.
    # Trigger before half the posted margin is consumed; this is a conservative
    # paper safeguard, not an exchange liquidation-tier calculation.
    notional_loss_limit = position.entry_notional * policy.emergency_loss_pct / HUNDRED
    margin_loss_limit = position.margin_used * Decimal("0.50")
    loss_limit = min(notional_loss_limit, margin_loss_limit)
    if position.unrealized_pnl <= -loss_limit:
        return ExitDecision(True, "EMERGENCY_LOSS_LIMIT")
    if opposite_signal:
        # The monitor supplies this flag only after repeated fresh chart checks.
        # A confirmed invalidation may close a small controlled loss; larger
        # losses remain governed by the independent emergency-loss boundary.
        structural_loss_budget = (
            position.entry_notional * policy.structural_loss_cut_pct / HUNDRED
        )
        if estimated_net_pnl is not None:
            if estimated_net_pnl >= ZERO:
                return ExitDecision(True, "OPPOSITE_MOMENTUM_SIGNAL")
            if estimated_net_pnl >= -structural_loss_budget:
                return ExitDecision(True, "STRUCTURAL_INVALIDATION_LOSS_CUT")
        return ExitDecision(False, "OPPOSITE_SIGNAL_LOSS_GUARD")
    direction_sign = Decimal("1") if position.direction == "LONG" else Decimal("-1")
    current_move_pct = (
        direction_sign * (position.mark_price - position.entry_price)
        / position.entry_price * HUNDRED
    )
    if (policy.take_profit_pct > ZERO and current_move_pct >= policy.take_profit_pct
            and estimated_net_pnl is not None and estimated_net_pnl > ZERO):
        return ExitDecision(True, "TAKE_PROFIT_TARGET")
    if (policy.trailing_enabled and position.best_favorable_price is not None
            and estimated_net_pnl is not None and estimated_net_pnl > ZERO):
        entry = position.entry_price
        best = position.best_favorable_price
        favorable_pct = (
            (best - entry) / entry * HUNDRED
            if position.direction == "LONG"
            else (entry - best) / entry * HUNDRED
        )
        if favorable_pct >= policy.trailing_activation_pct:
            if position.direction == "LONG":
                trigger = best * (Decimal("1") - policy.trailing_distance_pct / HUNDRED)
                if position.mark_price <= trigger:
                    return ExitDecision(True, "TRAILING_PROFIT_RETRACE")
            else:
                trigger = best * (Decimal("1") + policy.trailing_distance_pct / HUNDRED)
                if position.mark_price >= trigger:
                    return ExitDecision(True, "TRAILING_PROFIT_RETRACE")
    if now_ms - position.opened_at_ms >= policy.max_holding_ms:
        if policy.time_exit_enabled:
            if estimated_net_pnl is not None:
                if estimated_net_pnl > ZERO:
                    return ExitDecision(True, "MAX_HOLD_TIME_PROFIT_EXIT")
                structural_loss_budget = (
                    position.entry_notional * policy.structural_loss_cut_pct / HUNDRED
                )
                if estimated_net_pnl >= -structural_loss_budget:
                    return ExitDecision(True, "MAX_HOLD_TIME_LOSS_CUT")
            return ExitDecision(False, "MAX_HOLD_TIME_LOSS_HOLD")
        return ExitDecision(False, "HOLD_TIME_DIAGNOSTIC")
    return ExitDecision(False, "HOLD")
