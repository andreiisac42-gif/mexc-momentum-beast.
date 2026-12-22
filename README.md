# MEXC MOMENTUM BEAST

Исследовательская и Paper Futures система для MEXC плюс отдельный исполнитель Bybit Demo. Эти режимы независимы: MEXC Paper не отправляет ордера; Bybit Demo может отправлять ордера только в Demo API после двух явных CLI-флагов. Подключения к Bybit Mainnet в исполнительном клиенте нет.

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


## Bybit Demo autonomous runner (separate from MEXC Paper)

The `mexc_beast.bybit_demo_runner` is an order-capable Demo-only runner. It is
pinned to `https://api-demo.bybit.com`; execution requires BOTH
`--enable-demo-orders` and `--confirm-demo-only`. Without both flags it is
plan-only. Do not put API keys or secrets in GitHub or chat.

Implemented safeguards include:
- deterministic strategy routing across trend-following, breakout, pullback,
  mean-reversion and multi-timeframe momentum; no qualifying setup means abstain;
- sizing from verified USDT equity, stop distance, estimated fees/slippage,
  exchange quantity steps and Bybit risk tiers;
- Demo risk ceilings: 0.25% baseline risk per trade, 50% equity notional cap
  per position, 20% equity margin cap, 10-position cap, 2.0x aggregate gross
  exposure cap, 5% daily-loss and 5% drawdown entry stops; configured leverage
  ceiling is 100x but is further constrained by instrument and exchange risk
  tiers. These are ceilings, not targets;
- exchange-side MarkPrice stop-loss and take-profit checks, reduce-only closes,
  durable entry/close intents, restart reconciliation, and exchange-verified
  closed-PnL learning;
- online strategy ranking from verified closes and gradual risk recovery after
  verified wins. Learning cannot override the hard risk gates.

Important limitations: strategy selection is deterministic evidence scoring
with a small local online ranking model, not a general-purpose AI agent.
Partial exits and autonomous source-code self-modification are not implemented.
The runner cannot guarantee uninterrupted operation if Android/Termux kills the
process. A successful unit-test/CI run is not evidence of profitability or a
substitute for a sustained Demo soak. Do not use Mainnet credentials or enable
live trading based on these tests.
