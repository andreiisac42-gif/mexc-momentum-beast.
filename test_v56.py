import main

# Искусственные биржи и рынки
class Exchange:
    pass

markets = {
    "AAA/USDT": {
        "id": "AAAUSDT",
        "base": "AAA",
        "quote": "USDT",
        "baseId": "AAA",
        "quoteId": "USDT",
        "spot": True,
        "active": True,
        "type": "spot",
    }
}

venues = {
    "binance": ("AAA/USDT", markets["AAA/USDT"]),
    "bybit": ("AAA/USDT", markets["AAA/USDT"]),
}

exchanges = {
    "binance": Exchange(),
    "bybit": Exchange(),
}

caches = {"binance": {}, "bybit": {}}

# Возвращаем синтетические стаканы.
# Покупка: 100 USDT -> 1 AAA.
# Продажа: цена задаётся отдельно для каждого сценария.
sell_price = {"value": 104.0}

def fake_book_for(ex, symbol, cache, stats, errors, limit):
    if ex is exchanges["binance"]:
        return {"asks": [[100.0, 100.0]], "bids": [[99.0, 100.0]]}
    return {"asks": [[101.0, 100.0]], "bids": [[sell_price["value"], 100.0]]}

def fake_consume(book, side, amount, exchange=None, symbol=None, market=None):
    if side == "buy":
        qty = amount / 100.0
        return qty, amount, 100.0, 1
    qty = amount
    return qty * book["bids"][0][0], qty, book["bids"][0][0], 1

def fake_transfer_check(asset_id, buy_id, sell_id, currencies):
    return "TRANSFER_UNVERIFIED", {"networks": []}

# Подмена зависимостей
main.book_for = fake_book_for
main.consume = fake_consume
main.transfer_check = fake_transfer_check

def run_case(price):
    sell_price["value"] = price
    result = main.evaluate_cross(
        asset="AAA",
        venues=venues,
        exchanges=exchanges,
        caches=caches,
        stats={},
        errors=[],
        amount=100.0,
        fee=0.0,
        limit=20,
        buffer_pct=0.15,
        currencies={},
    )
    return next(
        x for x in result
        if x["buy_exchange"] == "binance"
        and x["sell_exchange"] == "bybit"
    )

high = run_case(104.0)
low = run_case(100.5)

checks = {
    "high spread has risk flag": high["price_risk_flag"] is True,
    "high spread remains transfer unverified": high["status"] == "TRANSFER_UNVERIFIED",
    "low spread has no risk flag": low["price_risk_flag"] is False,
    "low spread remains transfer unverified": low["status"] == "TRANSFER_UNVERIFIED",
    "prefunded gross percentage": abs(high["prefunded_net_pct"] - 4.0) < 1e-9,
    "prefunded after-buffer percentage": abs(high["prefunded_net_pct_after_buffer"] - 3.85) < 1e-9,
}

for name, passed in checks.items():
    print(("[OK] " if passed else "[FAIL] ") + name)

print("\nHigh spread:", high["estimated_net_pct_after_buffer"], "%")
print("Low spread:", low["estimated_net_pct_after_buffer"], "%")
print("RESULT:", "ALL PASSED" if all(checks.values()) else "FAILED")

if not all(checks.values()):
    raise SystemExit(1)
