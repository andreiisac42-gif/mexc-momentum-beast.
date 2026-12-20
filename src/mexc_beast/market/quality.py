from datetime import datetime, timezone
from decimal import Decimal

from mexc_beast.core.models import MarketSnapshot


def validate_snapshot(snapshot: MarketSnapshot, max_age_seconds: int) -> tuple[bool, str]:
    if not snapshot.symbol or "/" not in snapshot.symbol:
        return False, "INVALID_SYMBOL"
    if min(snapshot.last_price, snapshot.bid, snapshot.ask) <= 0:
        return False, "INVALID_PRICE"
    if snapshot.bid > snapshot.ask:
        return False, "CROSSED_BOOK"
    if snapshot.quote_volume_24h < Decimal("0"):
        return False, "INVALID_VOLUME"
    age = (datetime.now(timezone.utc) - snapshot.observed_at).total_seconds()
    if age < -2:
        return False, "FUTURE_TIMESTAMP"
    if age > max_age_seconds:
        return False, "STALE_MARKET_DATA"
    return True, "OK"
