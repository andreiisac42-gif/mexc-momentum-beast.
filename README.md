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


## Bybit Demo autonomous execution (separate runtime)

The separate `mexc_beast.bybit_demo_runner` is an order-capable Demo runtime.
It is pinned to `https://api-demo.bybit.com`; both
`--enable-demo-orders` and `--confirm-demo-only` are required. It does not
accept a Mainnet execution URL. MEXC Paper remains a separate local simulator
and does not send exchange orders.

The current Demo baseline includes 0.25% risk budget per trade, up to 100x
contract-capped leverage (a ceiling, not a target), 50% equity notional cap per
position, 20% margin cap, 10-position cap, 2.0x gross exposure ceiling, daily
loss and drawdown stops, exchange-side MarkPrice stop/target, reduce-only
management, durable order intents, restart reconciliation, and learning only
from exchange-verified closes. These are Demo risk controls; they do not imply
profitability. Partial exits and unattended long-duration soak evidence remain
incomplete.

The manual Bybit Demo soak workflow is separate from normal CI and can place
Demo orders. It must be started intentionally with the dedicated Demo API
secrets configured. Never provide Mainnet credentials to this workflow.


## AI research, strategy validation, and repair

The optional AI analyst uses an OpenAI-compatible chat-completions provider.
Configure repository Actions secrets `BEAST_AI_API_KEY` and `BEAST_AI_MODEL`;
`BEAST_AI_BASE_URL` is optional and defaults to `https://api.openai.com/v1`.
The AI market research workflow scans fresh public Bybit Demo market data
every four hours and creates a report artifact. It can propose experiments
only within the existing strategy library; it cannot submit orders or change
leverage, position size, or execution permissions.

For a local configured runtime, use
`python -m mexc_beast ai-research --live-bybit --limit 10`. A saved JSON
snapshot can be supplied with `--research-context` instead. Model credentials
are read from environment variables and are never saved in the report.

The AI repair workflow can start automatically after a failed CI run or be
started manually with a failure log. The generation job uses the provider
secret only to create a bounded patch and never executes generated code. A
separate validation job has no provider key or write token; it applies the
patch in a temporary Git worktree, runs compileall and the full unit suite,
then uploads a review artifact. After successful validation, a separate
least-privilege job can open or update a pull request with the candidate.
The workflow never writes directly to the default branch, merges, or deploys
a patch; a maintainer reviews and merges the candidate.

Chronological walk-forward promotion gates check minimum trade count, positive
aggregate out-of-sample PnL, consistency across folds, and worst-fold
drawdown. A passing candidate is eligible for human review only, not automatic
promotion. The AI features remain inactive until the provider secrets are
configured and the workflows are enabled on the repository's default branch.


The parameter optimizer is exposed as
`python -m mexc_beast strategy-optimize --replay-data reports/historical_replay.json`.
The input JSON contains chronological Min1 `candles` (symbol, interval,
timestamp, OHLC, volume, optional amount) and closed-candle `signals`
(timestamp, LONG/SHORT direction, score). It evaluates a bounded 45-configuration
grid on 60% development data, then tests the selected configuration once on
20% validation and once on an untouched final 20% holdout. The report is
review-only; no parameter is applied to the Demo executor.


## Termux rollout

The controlled Bybit Demo setup, private credential-file permissions, read-only connection check, plan-only run, bounded first Demo session, and post-run review steps are documented in [`docs/TERMUX_BYBIT_DEMO.md`](docs/TERMUX_BYBIT_DEMO.md). Never put API credentials in the repository or chat.
