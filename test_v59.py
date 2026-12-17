import main


class FakeExchange:
    id = "test"
    apiKey = None
    secret = None
    has = {}


def check(name, condition):
    print(("[OK] " if condition else "[FAIL] ") + name)
    if not condition:
        raise SystemExit(1)


ex = FakeExchange()
stats = {"trading_fee_fallback_count": 0, "trading_fee_records": {}}
errors = []
cache = {}

# 1. API disabled: configuration fallback.
fallback = main.resolve_trading_fee(
    ex, "AAA/USDT",
    {
        "assumed_taker_fee": 0.001,
        "allow_personalized_trading_fee_api": False,
        "trading_fee_cache_ttl_seconds": 3600,
    },
    cache, stats, errors
)

check("fallback rate", fallback["rate"] == 0.001)
check("fallback source", fallback["source"] == "CONFIG_FALLBACK")
check("fallback status", fallback["status"] == "FALLBACK")
check("fallback counter", stats["trading_fee_fallback_count"] == 1)
check("fee record saved", "test:AAA/USDT" in stats["trading_fee_records"])

# 2. Cache: no second fallback increment.
cached = main.resolve_trading_fee(
    ex, "AAA/USDT",
    {"assumed_taker_fee": 0.002},
    cache, stats, errors
)
check("cached fallback reused", cached["rate"] == 0.001)
check("fallback counter not duplicated", stats["trading_fee_fallback_count"] == 1)

# 3. Personalized fee with a fake API only.
class PrivateFakeExchange(FakeExchange):
    apiKey = "FAKE"
    secret = "FAKE"
    has = {"fetchTradingFee": True}

    def fetch_trading_fee(self, symbol):
        return {"taker": 0.0007}


private_ex = PrivateFakeExchange()
verified = main.resolve_trading_fee(
    private_ex, "BBB/USDT",
    {
        "assumed_taker_fee": 0.001,
        "allow_personalized_trading_fee_api": True,
        "trading_fee_cache_ttl_seconds": 3600,
    },
    {}, stats, errors
)

check("personalized rate", verified["rate"] == 0.0007)
check("personalized source", verified["source"] == "PERSONALIZED_CCXT")
check("personalized status", verified["status"] == "VERIFIED")
check("no new fallback", stats["trading_fee_fallback_count"] == 1)

print("RESULT: ALL PASSED")
