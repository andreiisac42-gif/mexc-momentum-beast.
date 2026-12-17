import main

class Exchange:
    pass

market = {
    "id": "AAAUSDT",
    "base": "AAA",
    "quote": "USDT",
    "baseId": "AAA",
    "quoteId": "USDT",
    "spot": True,
    "active": True,
    "type": "spot",
}

venues = {
    "binance": ("AAA/USDT", market),
    "bybit": ("AAA/USDT", market),
}

exchanges = {
    "binance": Exchange(),
    "bybit": Exchange(),
}

caches = {"binance": {}, "bybit": {}}
sell_price = {"value": 100.0}

def fake_book_for(ex, symbol, cache, stats, errors, limit):
    if ex is exchanges["binance"]:
        return {"asks": [[100.0, 100.0]], "bids": [[99.0, 100.0]]}
    return {
        "asks": [[101.0, 100.0]],
        "bids": [[sell_price["value"], 100.0]],
    }

def fake_consume(book, side, amount, exchange=None, symbol=None, market=None):
    if side == "buy":
        return amount / 100.0, amount, 100.0, 1
    qty = amount
    return qty * book["bids"][0][0], qty, book["bids"][0][0], 1

def fake_transfer_check(asset_id, buy_id, sell_id, currencies):
    return "TRANSFER_UNVERIFIED", {"networks": []}

main.book_for = fake_book_for
main.consume = fake_consume
main.transfer_check = fake_transfer_check

def run_case(price):
    sell_price["value"] = price
    results = main.evaluate_cross(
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
        x for x in results
        if x["buy_exchange"] == "binance"
        and x["sell_exchange"] == "bybit"
    )

cases = [
    (102.15, "NORMAL", False),
    (103.15, "NORMAL", False),
    (103.16, "SUSPICIOUS", True),
    (110.15, "SUSPICIOUS", True),
    (110.16, "EXTREME", True),
]

checks = {}

for price, expected_level, expected_flag in cases:
    result = run_case(price)
    label = f"price {price}: {expected_level}"
    checks[label] = result["price_risk_level"] == expected_level
    checks[f"{label}: risk flag"] = result["price_risk_flag"] is expected_flag
    checks[f"{label}: not executable"] = (
        result["execution_eligibility"] == "NOT_EXECUTABLE"
    )
    checks[f"{label}: paper blocker"] = (
        "CROSS_EXCHANGE_EXECUTION_DISABLED_IN_PAPER_MODE"
        in result["execution_blockers"]
    )
    checks[f"{label}: transfer blocker"] = (
        "TRANSFER_UNVERIFIED" in result["execution_blockers"]
    )
    checks[f"{label}: transfer status preserved"] = (
        result["status"] == "TRANSFER_UNVERIFIED"
    )

for name, passed in checks.items():
    print(("[OK] " if passed else "[FAIL] ") + name)

print("\nRESULT:", "ALL PASSED" if all(checks.values()) else "FAILED")

if not all(checks.values()):
    raise SystemExit(1)
