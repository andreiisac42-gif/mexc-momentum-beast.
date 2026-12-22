# Bybit Demo autonomous strategy engine — implementation plan

## Objective
Replace the single momentum-only entry choice with an explainable strategy router. The system should select a playbook per market regime and manage the position according to that playbook, learning only from exchange-verified outcomes.

## Strategy library
1. Trend following: EMA structure, MACD, VWAP, DMI/ADX-style directional evidence, OBV and higher-timeframe bias.
2. Breakout: recent structure break, volume expansion, acceptable spread and follow-through.
3. Pullback continuation: Min5/Min15/Min60 trend agreement with a weak Min1 counter-move.
4. Mean reversion: range/sideways regime, Bollinger extension and RSI/Stochastic exhaustion.
5. Volatility expansion: add only after a verified ATR/volume expansion detector and out-of-sample validation.
6. VWAP reclaim/rejection: add after candle-level reclaim/failed-reclaim evidence is exposed by the scanner.
7. Trend exhaustion/reversal: require multi-timeframe structure change, not one oscillator cross.

A strategy is eligible only when its required data is present and fresh. The router ranks eligible candidates using evidence scores; scores are not probabilities. If none qualifies, it abstains rather than inventing a trade.

## Position autonomy
- Each position stores its selected strategy, entry thesis, invalidation conditions, initial stop/target, and management state.
- The manager can hold, take partial profit, trail, exit on target, exit on thesis invalidation, or cut a loss on a confirmed reversal.
- A position is no longer forced to wait for a positive-net estimate if its thesis is invalidated. This supersedes the earlier positive-only ordinary-close rule. Exchange fills can still differ from estimates.
- Partial exits must be reduce-only, quantity-step rounded, and reconciled by exact exchange order IDs before local ownership changes.
- Exit decisions are strategy-aware and use fresh exchange positions and prices immediately before order submission.

## Adaptive recovery ("догон")
- Implement controlled recovery, not martingale: after a verified loss, the system can switch to a recovery playbook (smaller exposure, higher-quality setups, cooldown per symbol/direction, no stacking to recover).
- Size is based on current equity, stop distance, exchange fees, slippage, margin and contract risk tiers.
- A verified profitable streak may restore risk gradually to the configured baseline; losses never trigger automatic doubling.
- No borrowing against unrealized gains and no averaging down without a separately tested scale-in rule.

## Learning and analytics
- Journal every signal, rejected candidate, chosen strategy, entry fill, partial fill, fees, funding, slippage, exit reason and exchange-verified closed PnL.
- Report expectancy, profit factor, average win/loss, drawdown, loss streak, strategy/regime/symbol/direction breakdown and fee/slippage drag.
- Adapt strategy weights only after minimum sample sizes; use walk-forward/out-of-sample evaluation and retain a stable baseline to detect overfitting.

## Execution and safety
- Keep Bybit Demo endpoint pinned; never add Mainnet routing.
- Keep exchange-side catastrophe protection, liquidation-distance checks, reduce-only closes and order reconciliation.
- Do not use blind martingale, unbounded leverage, unbounded exposure or automatic averaging down.
- Existing 0.25% risk budget, 100x contract-capped leverage, 10-position ceiling and 2.0x aggregate exposure remain the current Demo baseline until tests and evidence justify a separately reviewed change. These are ceilings, not targets.
- Do not update/restart the running Termux process until it is safely stopped and open positions are reconciled.

## Delivery stages
1. Add deterministic strategy selection and diagnostics (this branch's first slice).
2. Route entries through strategy-specific stop/target and sizing profiles.
3. Persist the selected strategy and thesis for each owned position.
4. Add strategy-aware position management, partial exits and thesis invalidation.
5. Add controlled recovery state and richer verified learning.
6. Add backtests, walk-forward tests, fault/restart tests and Demo soak reporting.
7. Publish a draft PR; update Termux only after the user safely stops the current Demo process and confirms the exchange position audit is clean.
