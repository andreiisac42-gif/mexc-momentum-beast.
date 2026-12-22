# MEXC MOMENTUM BEAST

Агрессивная исследовательская и Paper Futures система для MEXC. Сейчас система использует только публичные данные; реальные ордера не реализованы и отключены.

## Реализовано

- Публичный MEXC Futures REST-клиент и read-only depth WebSocket с reconnect, heartbeat, bounded queue и resnapshot после sequence gap.
- Сканер активных USDT-settled perpetual contracts и ограниченный LONG/SHORT momentum scanner.
- Min1/Min5/Min15/Min60 закрытые свечи, проверки целостности и мульти-таймфреймовая оценка.
- Синхронизация времени анализа по HTTP `Date` от MEXC: candle validation использует часы биржи, если серверное время получено; локальные часы остаются fallback. Это предотвращает ложные `FUTURE_CANDLES` из-за умеренного дрейфа времени Android/Termux.
- Локальная книга ордеров с синхронизацией и freshness gate.
- Order-flow imbalance, spread, microprice и fail-closed подтверждение направления.
- Paper market-fill simulator: crossing spread, adverse slippage, ограниченное влияние размера заявки на глубину, taker fee.
- Расчёт funding cashflow для LONG/SHORT по фактической ставке settlement.
- Paper portfolio ledger: позиции LONG/SHORT, маржа, комиссии, funding, realized/unrealized PnL.
- Ограничения количества позиций, плеча, размера и общей экспозиции; дневной loss limit, drawdown circuit breaker.
- Атомарное сохранение и fail-closed восстановление состояния портфеля.
- Необязательный bounded JSONL-журнал синхронизированных snapshots стакана из WebSocket и REST-fallback с ротацией по размеру и количеству файлов; записи самодостаточны для последовательного replay.
- Координатор paper-входа: одновременно требует согласованности четырёх таймфреймов, объёмного порога, свежего стакана и подтверждения order flow.
- Размер позиции рассчитывается от equity и risk budget; высокий signal score не увеличивает размер позиции.
- Исторические public funding settlements автоматически применяются один раз на settlement; повторное начисление защищено сохранённым timestamp. Для settlement, пропущенных во время простоя, используется последний сохранённый mark notional — это оценка, а не восстановление исторической fair price.
- Сопровождение позиции: аварийный лимит потерь, trailing-profit retrace и ограничение максимального времени удержания.
- При срабатывании circuit breaker новые входы блокируются и цикл пытается закрыть все позиции по свежим котировкам.
- Контрактный множитель `contractSize`, `minVol`, `volUnit` и `maxVol` берутся из публичной спецификации MEXC; объём округляется вниз к допустимому шагу.
- Глубина стакана переводится из контрактов в USDT notional с учётом `contractSize`; при отсутствии корректной спецификации вход блокируется.
- Исторический Min1 replay с исполнением на следующем open, комиссиями, slippage, аварийным выходом и trailing-profit.
- Walk-forward оценка по непересекающимся временным фолдам; отчёт включает net PnL, fees, win rate, profit factor и drawdown.
- Автоматические тесты.

## Bybit Demo API diagnostics (read-only)

A separate diagnostic client is available for Bybit Demo Trading. It uses only
`https://api-demo.bybit.com`, reads credentials from
`~/.config/mexc-momentum-beast/.env`, and exposes GET requests only for API-key
metadata, linear positions, and open linear orders. It does not place, amend,
or cancel orders and reads the Unified-account USDT wallet balance. It still does not place, amend, or cancel orders.

Protect the credentials file with mode `600` and its parent directory with
mode `700`. Run:

```bash
python -m mexc_beast.bybit_demo
```

The diagnostic requires a **system-generated HMAC** Demo Trading API key created
while Demo Trading mode is active. RSA-generated keys are not supported by this
HMAC client. Keep the API key and secret as a matching pair; a mismatched secret
causes Bybit error `10004`. It is separate from the MEXC PAPER runtime.

## Установка и тесты

```bash
python -m pip install -e .
python -m mexc_beast status
python -m unittest discover -s tests -v
```

## Публичные команды

```bash
python -m mexc_beast market-scan
python -m mexc_beast momentum-scan --limit 10
python -m mexc_beast ws-soak --symbols BTC_USDT --duration-seconds 120
python -m mexc_beast market-replay --journal-path reports/market-data.jsonl
python -m mexc_beast paper-scan --limit 5
python -m mexc_beast paper-loop --duration-seconds 600 --interval-seconds 15 --limit 5 --journal-path reports/market-data.jsonl
python -m mexc_beast paper-status
python -m mexc_beast paper-close --position-id P00000001
python -m mexc_beast paper-close-all
python -m mexc_beast paper-reset-breaker --acknowledge-risk
```

Python 3.11+. Runtime использует Python standard library и websocket-client. Для публичных endpoints API-ключи не требуются.

## Paper runtime commands

- `paper-scan` performs one bounded public REST scan, manages existing exits first, then opens eligible paper positions.
- `paper-loop` repeats the cycle and saves the portfolio after each cycle. Candle/contract discovery uses public REST; a continuous WebSocket depth feed is primary for entry quotes and the independent position monitor, with paced REST snapshots as fallback whenever a fresh synchronized WS book is unavailable. Pass `--journal-path reports/market-data.jsonl` to record self-contained synchronized book snapshots from both sources. `--journal-max-bytes` and `--journal-max-files` bound disk usage; snapshots are sampled at most four times per second per symbol by default. `market-replay --journal-path ...` validates and replays rotated journal segments in chronological order. Journal failures are diagnostic and do not bypass freshness or risk gates.
- `paper-status` reports equity, margin, exposure, PnL, open positions and circuit-breaker state.
- `paper-close` closes one paper position against a fresh MEXC depth snapshot.
- `paper-close-all` attempts to close all open paper positions, including when the entry circuit breaker is latched.
- `paper-reset-breaker --acknowledge-risk` manually resets the latched breaker after the operator reviews the account state.

The portfolio state defaults to `reports/paper_portfolio.json`; override it with `--paper-state`. The initial virtual balance defaults to 1000 USDT and can be set with `--paper-balance` when creating a new state file.

## Paper signal execution

`mexc_beast.paper.engine.PaperTradingEngine` связывает готовый мульти-таймфреймовый сигнал, метрики стакана и исполнимую котировку. Вход разрешается только при совпадении символов, достаточном score/volume, свежих метриках и согласованном order flow. Размер позиции определяется фиксированной долей equity и лимитами портфеля, а не величиной score. Вход требует `MexcContractSpec`; контрактный объём округляется вниз по `volUnit`, а глубина стакана пересчитывается через `contractSize`.

## Paper portfolio API

`mexc_beast.paper.portfolio.PaperPortfolio` ведёт виртуальный баланс, открытые позиции, маржу, gross exposure, realized/unrealized PnL, funding и историю закрытий. Состояние сохраняется атомарно через `save(path)` и восстанавливается через `load(path)`. Circuit breaker блокирует новые рисковые позиции, но не блокирует закрытие существующих.

## Paper execution API

Модуль `mexc_beast.paper.execution` предоставляет только локальную симуляцию:

- `simulate_market_fill` — консервативная taker-модель с пересечением bid/ask, комиссией и bounded slippage/market impact;
- `funding_cashflow` — signed cashflow по funding rate: отрицательное значение означает оплату, положительное — получение.

Количество передаётся в base units. Глубина стакана для impact должна быть заранее переведена в USDT notional с учётом contract multiplier MEXC. Сырые contract counts нельзя использовать как USDT-глубину. Модуль не отправляет реальные ордера. Все количества задаются в base units; перевод MEXC contract count в base units обязан учитывать contract multiplier.

## Historical research API

`mexc_beast.research.backtest.run_replay` принимает проверенный Min1 ряд и timestamped `ReplaySignal`; сигнал на закрытии свечи исполняется не раньше следующего открытия. `walk_forward_replay` измеряет стратегию на последовательных out-of-sample фолдах. Модель использует фиксированные taker fee и slippage; историческая глубина стакана, funding settlements и liquidation tiers в OHLC replay не симулируются, поэтому результаты являются исследовательской оценкой, а не обещанием доходности.

## Завершение системы — обязательные этапы

1. [x] Интегрировать read-only WebSocket depth feed для новых входов и сопровождения позиций: sequence sync, reconnect/resnapshot, freshness gate и REST fallback.
2. [x] Добавить ограниченный JSONL-журнал синхронизированных snapshots стакана из WS/REST, ротацию по размеру/количеству файлов и проверку/replay сегментов.
3. [ ] Расширить журнал на закрытые свечи и funding settlements; добавить replay стратегии с учётом исторических funding, спреда, проскальзывания, задержки и пропусков данных.
4. [ ] Расширить out-of-sample walk-forward и отказоустойчивые сценарии: long/short, частичные данные, disconnect, stale quote, restart/recovery, daily loss и drawdown breaker.
5. [ ] Выполнить полный набор тестов, длительный PAPER soak и опубликовать сводный отчёт. До этого система остаётся исследовательской и не готова к реальным ордерам.

## Безопасность

- Только MEXC Futures.
- Никаких API-ключей для публичного режима; никогда не отправляй секреты в чат.
- Live order placement отсутствует и остаётся отключённым.
- Любой будущий режим исполнения обязан иметь обязательный risk gate и emergency circuit breaker.
- Исследовательский сигнал не является торговым приказом и не доказывает прибыльность.


## Bybit Demo risk-planning foundation (plan-only)

The separate `mexc_beast.bybit_demo_risk` module builds a bounded order proposal
from an already-approved LONG/SHORT signal. It does not connect to the network
and cannot submit, amend, or cancel orders. Defaults cap leverage at 3x, risk
per trade at 0.25% of equity, notional at 50% of equity, margin at 20% of
equity, and require at least 1.5:1 reward-to-risk. It also blocks low-score
signals, exhausted daily-loss/drawdown limits, invalid stop placement, and
position-count overflow. Quantity is rounded down to the exchange step.

This is a calculation/test foundation only. Bybit Demo order submission,
exchange instrument metadata, attached stop-loss/take-profit verification,
reconciliation after disconnect, and a monitored demo soak are not yet
implemented. No order should be sent until those safeguards are completed
and a separate operator confirmation is given.


## AI research and controlled self-repair

The optional AI analyst uses an OpenAI-compatible chat-completions endpoint.
Configure repository Actions secrets `BEAST_AI_API_KEY` and `BEAST_AI_MODEL`; optionally set `BEAST_AI_BASE_URL` for another HTTPS OpenAI-compatible provider. The default endpoint is `https://api.openai.com/v1`; the model name must be explicitly configured. The `AI market research` workflow runs on demand and every four hours, scans fresh public Bybit Demo market data, and stores a report artifact. Credentials are read from environment variables and are not written to reports. Without these secrets the workflow stops rather than pretending an AI model is connected.

- `python -m mexc_beast ai-research --research-context reports/market_context.json`
  reviews a JSON market snapshot plus verified strategy-learning statistics.
  It returns bounded, testable research proposals. It cannot emit orders,
  leverage, position sizing, or execution permissions.
- The manual `AI repair candidate` workflow accepts a failure log, asks the
  model for a minimal patch, applies it only in a detached temporary Git
  worktree on an ephemeral GitHub Actions runner, runs compileall and the full
  unit suite without passing provider credentials into test subprocesses, and
  uploads a passing patch as a review artifact. It never edits the active
  checkout, commits, merges, or deploys the patch.
- Strategy experiments must pass chronological out-of-sample gates: minimum
  sample count, positive aggregate PnL, consistent profitable folds, and a
  bounded worst-fold drawdown. Even a passing candidate is review-only and
  is not promoted automatically.

The LLM is an optional external dependency: these commands require a configured
provider key/model. Without them, deterministic strategy routing and the
existing verified-trade learner continue to operate.

## Long Bybit Demo soak

A manual-only GitHub Actions workflow is available at
`.github/workflows/bybit-demo-soak.yml`. It runs the existing Bybit Demo
executor for a three-hour entry window, with exchange-side protection and the
runner's built-in risk controls, then uploads its logs and state reports.
It requires repository Actions secrets `BYBIT_DEMO_API_KEY` and
`BYBIT_DEMO_API_SECRET`. The workflow is never scheduled and never targets
Bybit Mainnet. It can place Demo orders, so it must only be started when the
Demo account is intended for a soak run. GitHub-hosted runtime is temporary;
it does not replace a persistent monitored Termux process. The soak workflow
must be started manually after those two secrets have been configured.
