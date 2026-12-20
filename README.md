# MEXC MOMENTUM BEAST

Агрессивная исследовательская и Paper Futures система для MEXC. Проект развивается поэтапно: сначала публичные данные, проверяемые сигналы и реалистичная симуляция, затем исторические и стресс-тесты. Реальные ордера сейчас не реализованы и отключены.

Старая версия crypto-arb-paper сохранена в отдельной архивной ветке репозитория.

## Уже создано

- Python-пакет с CLI и TOML-конфигурацией
- публичный MEXC Futures REST-клиент без API-ключей
- read-only Futures depth WebSocket runner с ограниченной очередью, heartbeat, reconnect/backoff и контролем freshness
- snapshot resync при разрыве последовательности; локальная книга остаётся fail-closed до нового snapshot
- read-only сканер активных USDT-settled perpetual contracts и bounded momentum candidate scanner
- публичные OHLCV K-lines MEXC Futures для Min1, Min5, Min15 и Min60
- контроль целостности свечных рядов и использование только закрытых свечей
- мульти-таймфреймовая LONG/SHORT-оценка с причинами отклонения
- расчёт top-of-book pressure: взвешенный дисбаланс глубины, spread и microprice edge
- fail-closed подтверждение momentum-направления потоком стакана при контроле свежести, спреда и минимальной глубины
- базовые fail-closed risk guards для плеча, размера позиции, общей экспозиции, дневного убытка и свежести данных
- unit-тесты и GitHub Actions CI
- секреты исключены из Git через .gitignore

## Запуск в Termux / Linux

```bash
python -m pip install -e .
python -m mexc_beast status
python -m unittest discover -s tests -v
```

Публичный сканер:

```bash
python -m mexc_beast market-scan
python -m mexc_beast momentum-scan --limit 10
python -m mexc_beast ws-soak --symbols BTC_USDT --duration-seconds 120
```

Python 3.11+. Runtime использует Python standard library и websocket-client; публичные endpoints не требуют API key.

## Структура

- src/mexc_beast/core — конфигурация и доменные модели
- src/mexc_beast/exchange/mexc — публичный MEXC REST и WebSocket
- src/mexc_beast/market — сканирование, стакан и рыночные признаки
- src/mexc_beast/strategies — исследовательские стратегии
- src/mexc_beast/risk — обязательные ограничения
- src/mexc_beast/paper — симуляция исполнения (следующий этап)
- tests — автоматические проверки

## Следующие этапы

1. Соединить потоковый стакан и momentum scanner в единый read-only signal pipeline с диагностикой по каждому кандидату.
2. Реализовать paper fills с maker/taker fees, spread, slippage и funding.
3. Добавить исторический replay, walk-forward, out-of-sample и стресс-тесты.
4. Добавить учёт портфеля, адаптивное сопровождение и аварийный circuit breaker.
5. Проверить стратегию на длительном paper soak и только после этого оценивать её статистическое качество.
6. Приватный API и live order placement не входят в текущую версию.

## Безопасность

- Никогда не отправляй API key/secret в чат.
- Не коммить .env; реальные ключи не нужны для публичного сканера и Paper.
- Live trading отсутствует и должен оставаться отключённым.
- Любое будущее исполнение обязано проходить risk gate и иметь аварийный выключатель.
- Исследовательский сигнал не является торговым приказом и не доказывает прибыльность.
