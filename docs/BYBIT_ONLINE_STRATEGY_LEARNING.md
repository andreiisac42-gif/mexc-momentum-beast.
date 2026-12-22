# Bybit Demo Online Strategy Learning

## Purpose

This module adds a small local online classifier that learns which existing
playbooks have produced positive exchange-reported closed PnL under similar
market conditions. It is a strategy-ranking aid, not a language model,
autonomous research agent, or guarantee of profitability.

The implementation uses only the Python standard library so it remains
suitable for Termux/Android and does not require a paid AI API or heavyweight
machine-learning dependency.

## Training data

Training is triggered only by exchange-verified Bybit closed-PnL records.
The learner does not train on unrealized PnL, scanner signals, simulated
fills, or unverified order responses.

The stored feature vector is fixed and bounded:

- signal quality score (0–100)
- regime confidence (0–1)
- relative volume (0–5)
- spread (0–50 bps)
- ATR percentage (0–5)
- chart alignment (0–3)

The outcome label is positive only when Bybit's closedPnl field is greater than
zero. Bybit documents Closed P&L as including position P&L less opening fees,
closing fees, and funding fees. See the
[Bybit Closed P&L API](https://bybit-exchange.github.io/docs/v5/position/close-pnl)
and [Bybit P&L calculation guide](https://www.bybit.com/en/help-center/article/Profit-Loss-calculations-USDT-Contract).

## Model behavior

A separate logistic model is maintained for each existing strategy. It is
updated once per unique close-order identity using a stable trade ID. Duplicate
history observations are ignored.

The model remains neutral until at least three verified outcomes exist for a
strategy. It then adjusts that strategy's deterministic setup score by at most
+/-8 points. Separately, the loss-only risk brake does not restore full sizing
on the first win after a loss: it recovers through 0.50x, 0.75x and 1.00x only
after one, two and three consecutive exchange-verified wins. A new loss resets
the recovery sequence. The original minimum evidence threshold still applies. If model
state is malformed, strategy selection fails closed rather than silently
ignoring the damaged state.

The model cannot change:

- leverage or the instrument leverage cap
- position quantity, margin, or exposure
- daily loss or drawdown limits
- stop-loss / take-profit placement
- Demo-only execution permissions

## Restart and close reconciliation

The selected strategy and entry feature snapshot are saved locally in
reports/bybit_demo_strategy_context.json before further management steps.
The context survives process restarts and ambiguous entry recovery.

For bot-submitted market closes, the close order ID is persisted and matched
against Bybit closed-PnL history. For exchange-native stop/target closes, the
runner waits until the position is confirmed flat, then matches history using
symbol, closing side, saved entry price, and entry timestamp. It requires
closed-size coverage of the saved position size before training. Incomplete or
ambiguous history is retained for retry rather than guessed.

The model itself is stored locally in reports/bybit_strategy_model.json.
These files contain trade-derived data and should remain local; do not commit
them or share account-specific reports publicly.

## Validation requirements

Unit tests cover model updates, duplicate suppression, malformed state,
strategy-context persistence, and exchange-native close reconciliation.
Passing tests verifies software behavior, not a trading edge.

Before any live-account use, run a sustained Bybit Demo soak and evaluate
out-of-sample performance across multiple market regimes, including net PnL,
fees, funding, slippage, profit factor, expectancy, drawdown, and trade count.
