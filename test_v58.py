import math
import main

class Exchange:
    pass

sell_result = (200.0, 2.0, 100.0, 1)

def fake_consume(book, side, amount, exchange=None, symbol=None, market=None):
    if side == "sell":
        return sell_result
    return None

main.consume = fake_consume

network = [{
    "network_id": "TEST",
    "withdraw": True,
    "deposit": True,
    "withdraw_fee": 0.1,
    "withdraw_min": 0.01,
    "deposit_min": 0.01,
}]

def run(buy_cost=179.0, deposit_min=0.01):
    rows = [dict(network[0], deposit_min=deposit_min)]
    return main.diagnose_transfer_cost(
        rows, 2.0, {"bids": [[100.0, 10.0]]},
        Exchange(), "AAA/USDT", {"base": "AAA", "quote": "USDT"},
        180.0, 0.001, 0.2, buy_quote_cost=buy_cost
    )

valid = run()
checks = {
    "model-only status": valid["status"] == "MODEL_ESTIMATE_ONLY",
    "remaining buy quote": abs(valid["unspent_buy_quote_usdt"] - 1.0) < 1e-9,
    "sale proceeds after fee": abs(valid["estimated_sale_proceeds_usdt"] - 199.8) < 1e-9,
    "ending capital includes remainder": abs(valid["estimated_end_usdt"] - 200.8) < 1e-9,
    "net profit": abs(valid["estimated_net_usdt"] - 20.8) < 1e-9,
    "network fee valuation informational": abs(valid["estimated_transfer_fee_usdt"] - 10.0) < 1e-9,
    "buffer applied": abs(valid["estimated_net_pct_after_buffer"] - ((200.8 / 180 - 1) * 100 - 0.2)) < 1e-9,
    "negative buy cost rejected": run(-1)["status"] == "TRANSFER_DATA_INVALID",
    "excess buy cost rejected": run(181)["status"] == "TRANSFER_DATA_INVALID",
    "infinite buy cost rejected": run(math.inf)["status"] == "TRANSFER_DATA_INVALID",
    "deposit minimum enforced": run(179, 2.0)["status"] == "BELOW_DEPOSIT_MINIMUM",
    "no execution permission": valid["model_only"] is True,
}

for name, passed in checks.items():
    print(("[OK] " if passed else "[FAIL] ") + name)

print("RESULT:", "ALL PASSED" if all(checks.values()) else "FAILED")
if not all(checks.values()):
    raise SystemExit(1)
