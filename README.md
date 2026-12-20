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
- Базовые risk guards и автоматические тесты.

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

## Paper execution API

Модуль `mexc_beast.paper.execution` предоставляет только локальную симуляцию:

- `simulate_market_fill` — консервативная taker-модель с пересечением bid/ask, комиссией и bounded slippage/market impact;
- `funding_cashflow` — signed cashflow по funding rate: отрицательное значение означает оплату, положительное — получение.

Количество передаётся в base units. Глубина стакана для impact должна быть заранее переведена в USDT notional с учётом contract multiplier MEXC. Сырые contract counts нельзя использовать как USDT-глубину. Модуль не открывает позиции, не ведёт портфель и не отправляет ордера — это отдельные следующие этапы.

## Следующие этапы

1. Соединить live public market-data, order-flow и momentum в единый read-only signal pipeline.
2. Добавить paper portfolio ledger: открытие/закрытие, реализованный и нереализованный PnL, комиссии и funding.
3. Реализовать position sizing через risk gate, лимиты экспозиции, дневного убытка и аварийный circuit breaker.
4. Добавить исторический replay, walk-forward, out-of-sample и стресс-тесты.
5. Длительный paper soak и оценка статистики после всех расходов.

## Безопасность

- Только MEXC Futures.
- Никаких API-ключей для публичного режима; никогда не отправляй секреты в чат.
- Live order placement отсутствует и остаётся отключённым.
- Любой будущий режим исполнения обязан иметь обязательный risk gate и emergency circuit breaker.
- Исследовательский сигнал не является торговым приказом и не доказывает прибыльность.
