# MEXC MOMENTUM BEAST

Агрессивная исследовательская и Paper Futures система для MEXC. Проект развивается поэтапно: сначала публичные данные, проверяемые сигналы и реалистичная симуляция, затем исторические и стресс-тесты. Реальные ордера сейчас не реализованы и отключены.

Старая версия crypto-arb-paper сохранена в ветке `archive/old-crypto-arb-paper-20261220`.

## Уже создано

- Python-пакет с CLI: `python -m mexc_beast status`
- TOML-конфигурация и проверка параметров
- публичный MEXC Futures REST-клиент без API-ключей
- read-only сканер активных USDT-settled perpetual contracts
- фильтры качества стакана, минимального 24h turnover и максимального spread
- вывод funding rate, open interest и 24h price change из тикеров, если биржа их возвращает
- базовые momentum-признаки и прототип LONG/SHORT scoring
- fail-closed risk gate: плечо, размер позиции, общая экспозиция, дневной убыток, свежесть данных
- unit-тесты и GitHub Actions CI
- секреты исключены из Git через `.gitignore`

## Запуск в Termux / Linux

```bash
python -m pip install -e .
python -m mexc_beast status
python -m unittest discover -s tests -v
```

Публичный сканер:

```bash
python -m mexc_beast market-scan
```

Параметры фильтрации:

```bash
python -m mexc_beast market-scan --min-turnover 250000 --max-spread-bps 20 --limit 30
```

Python 3.11+. Runtime использует стандартную библиотеку Python; публичные endpoints не требуют API key.

## Структура

- `src/mexc_beast/core` — конфигурация и доменные модели
- `src/mexc_beast/exchange/mexc` — публичный MEXC REST-адаптер
- `src/mexc_beast/market` — сканирование и проверка качества рыночных данных
- `src/mexc_beast/intelligence` — признаки и контекст рынка
- `src/mexc_beast/strategies` — исследовательские стратегии
- `src/mexc_beast/risk` — обязательные ограничения
- `src/mexc_beast/paper` — будущая симуляция исполнения
- `tests` — автоматические проверки

## Следующие этапы

1. Проверить работу публичного REST-сканера на реальном ответе MEXC.
2. Добавить WebSocket ticker/depth streams, reconnect, heartbeat и контроль последовательности стакана.
3. Добавить свечи и multi-timeframe momentum features.
4. Реализовать paper fills с maker/taker fees, spread, slippage и funding.
5. Добавить исторический replay, walk-forward, out-of-sample и стресс-тесты.
6. Только после устойчивых результатов отдельно обсуждать приватный API. Live order placement не входит в текущую версию.

## Безопасность

- Никогда не отправляй API key/secret в чат.
- Не коммить `.env`; реальные ключи не нужны для публичного сканера и Paper.
- На старте live trading отсутствует. Нельзя считать прототип сигнала доказательством прибыльности.
- Любое будущее исполнение обязано проходить risk gate и иметь аварийный выключатель.
