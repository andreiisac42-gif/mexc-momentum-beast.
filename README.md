# MEXC MOMENTUM BEAST

Агрессивная исследовательская и Paper Futures система для MEXC. Сейчас система использует только публичные данные; реальные ордера не реализованы и отключены.

## Реализовано

- Публичный MEXC Futures REST-клиент и read-only depth WebSocket с reconnect, heartbeat, bounded queue и resnapshot после sequence gap.
- Сканер активных USDT-settled perpetual contracts и ограниченный LONG/SHORT momentum scanner.
- Min1/Min5/Min15/Min60 закрытые свечи, проверки целостности и мульти-таймфреймовая оценка.
- Локальная книга ордеров с синхронизацией и freshness gate.
- Order-flow imbalance, spread, microprice и fail-closed подтверждение направления.
- Paper market-fill simulator: crossing spread, adverse slippage, ограниченное влияние размера заявки на глубину, taker fee.
- Расчёт funding cashflow для LONG/SHORT по фактической ставке settlement.
- Paper portfolio ledger: позиции LONG/SHORT, маржа, комиссии, funding, realized/unrealized PnL.
- Ограничения количества позиций, плеча, размера и общей экспозиции; дневной loss limit, drawdown circuit breaker.
- Атомарное сохранение и fail-closed восстановление состояния портфеля.
- Автоматические тесты.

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
```

Python 3.11+. Runtime использует Python standard library и websocket-client. Для публичных endpoints API-ключи не требуются.

## Paper portfolio API

`mexc_beast.paper.portfolio.PaperPortfolio` ведёт виртуальный баланс, открытые позиции, маржу, gross exposure, realized/unrealized PnL, funding и историю закрытий. Состояние сохраняется атомарно через `save(path)` и восстанавливается через `load(path)`. Circuit breaker блокирует новые рисковые позиции, но не блокирует закрытие существующих.

## Paper execution API

Модуль `mexc_beast.paper.execution` предоставляет только локальную симуляцию:

- `simulate_market_fill` — консервативная taker-модель с пересечением bid/ask, комиссией и bounded slippage/market impact;
- `funding_cashflow` — signed cashflow по funding rate: отрицательное значение означает оплату, положительное — получение.

Количество передаётся в base units. Глубина стакана для impact должна быть заранее переведена в USDT notional с учётом contract multiplier MEXC. Сырые contract counts нельзя использовать как USDT-глубину. Модуль не отправляет реальные ордера. Все количества задаются в base units; перевод MEXC contract count в base units обязан учитывать contract multiplier.

## Следующие этапы

1. Соединить live public market-data, order-flow и momentum в единый read-only signal pipeline с единым execution coordinator.
2. Добавить исторический replay, walk-forward, out-of-sample и стресс-тесты.
3. Длительный paper soak и оценка статистики после всех расходов.

## Безопасность

- Только MEXC Futures.
- Никаких API-ключей для публичного режима; никогда не отправляй секреты в чат.
- Live order placement отсутствует и остаётся отключённым.
- Любой будущий режим исполнения обязан иметь обязательный risk gate и emergency circuit breaker.
- Исследовательский сигнал не является торговым приказом и не доказывает прибыльность.
