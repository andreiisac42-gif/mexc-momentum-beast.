# MEXC MOMENTUM BEAST

Агрессивная исследовательская и Paper Futures система для MEXC. Проект развивается поэтапно: сначала публичные данные, проверяемые сигналы и реалистичная симуляция, затем исторические и стресс-тесты. Реальные ордера сейчас не реализованы и отключены.

Старая версия crypto-arb-paper сохранена в ветке `archive/old-crypto-arb-paper-20261220`.

## Уже создано

- Python-пакет с CLI: `python -m mexc_beast status`
- TOML-конфигурация и проверка параметров
- модели свечей/рынка и фильтр качества данных
- базовые momentum-признаки и прототип LONG/SHORT scoring
- fail-closed risk gate: плечо, размер позиции, общая экспозиция, дневной убыток, свежесть данных
- начальные unit-тесты и GitHub Actions CI
- секреты исключены из Git через `.gitignore`

## Запуск в Termux / Linux

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -e .
python -m mexc_beast status
python -m unittest discover -s tests -v
```

Python 3.11+.

## Структура

- `src/mexc_beast/core` — конфигурация и доменные модели
- `exchange/mexc` — будущий изолированный MEXC API адаптер
- `market` — проверка качества рыночных данных
- `intelligence` — признаки и контекст рынка
- `strategies` — исследовательские стратегии
- `risk` — обязательные ограничения
- `paper` — будущая симуляция исполнения
- `tests` — автоматические проверки

## Следующие этапы

1. Сверить MEXC Futures REST/WebSocket endpoints с актуальной официальной документацией.
2. Реализовать публичный market scanner и нормализацию всех активных контрактов.
3. Добавить стакан, funding/open interest (если доступны), multi-timeframe и контроль задержки данных.
4. Реализовать paper fills с maker/taker fees, spread, slippage и funding.
5. Добавить исторический replay, walk-forward, out-of-sample и стресс-тесты.
6. Только после устойчивых результатов отдельно обсуждать приватный API. Live order placement не входит в текущую версию.

## Безопасность

- Никогда не отправляй API key/secret в чат.
- Не коммить `.env`; реальные ключи не нужны для публичного сканера и Paper.
- На старте live trading отсутствует. Нельзя считать прототип сигнала доказательством прибыльности.
- Любое будущее исполнение обязано проходить risk gate и иметь аварийный выключатель.
