from __future__ import annotations

import json
import time
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


class BybitPublicAPIError(RuntimeError):
    """Invalid or unavailable Bybit public market data."""


def _dec(value: object, field: str, *, zero: bool = False) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise BybitPublicAPIError(f"Invalid {field}") from exc
    if not result.is_finite() or (result < 0 if zero else result <= 0):
        raise BybitPublicAPIError(f"Invalid {field}")
    return result


@dataclass(frozen=True, slots=True)
class BybitInstrument:
    symbol: str
    base_coin: str
    quote_coin: str
    tick_size: Decimal
    qty_step: Decimal
    min_qty: Decimal
    min_notional: Decimal
    max_leverage: Decimal = Decimal("100")


@dataclass(frozen=True, slots=True)
class BybitCandle:
    symbol: str
    interval: str
    timestamp_ms: int
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    turnover: Decimal


@dataclass(frozen=True, slots=True)
class BybitOrderBook:
    symbol: str
    timestamp_ms: int
    bids: tuple[tuple[Decimal, Decimal], ...]
    asks: tuple[tuple[Decimal, Decimal], ...]


class BybitPublicClient:
    """Small public-only Bybit V5 client. It has no private or order methods."""

    def __init__(self, base_url: str = "https://api-demo.bybit.com", timeout: int = 8) -> None:
        if base_url.rstrip("/") not in {
            "https://api-demo.bybit.com", "https://api.bybit.com"
        }:
            raise ValueError("Bybit base URL must be the official Demo or mainnet host")
        if timeout < 1 or timeout > 20:
            raise ValueError("timeout must be between 1 and 20 seconds")
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def _get(self, path: str, params: dict[str, object]) -> dict:
        url = f"{self.base_url}{path}?{urlencode(params)}"
        request = Request(url, headers={"Accept": "application/json",
                                        "User-Agent": "mexc-momentum-beast/0.12.0"})
        try:
            with urlopen(request, timeout=self.timeout) as response:
                raw = response.read(2_000_001)
        except HTTPError as exc:
            raise BybitPublicAPIError(f"Bybit HTTP {exc.code}") from exc
        except (URLError, TimeoutError, OSError) as exc:
            raise BybitPublicAPIError("Bybit public request failed") from exc
        if len(raw) > 2_000_000:
            raise BybitPublicAPIError("Bybit response exceeded 2 MB")
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise BybitPublicAPIError("Bybit returned invalid JSON") from exc
        if not isinstance(payload, dict) or payload.get("retCode") != 0:
            code = payload.get("retCode", "UNKNOWN") if isinstance(payload, dict) else "UNKNOWN"
            raise BybitPublicAPIError(f"Bybit rejected public request: retCode={code}")
        result = payload.get("result")
        if not isinstance(result, dict):
            raise BybitPublicAPIError("Bybit response has no result object")
        return result

    def get_instruments(self) -> list[BybitInstrument]:
        found: list[BybitInstrument] = []
        cursor = ""
        # Bybit paginates linear instruments; follow cursors with a hard page cap.
        for _ in range(20):
            params: dict[str, object] = {"category": "linear", "limit": 1000}
            if cursor:
                params["cursor"] = cursor
            result = self._get("/v5/market/instruments-info", params)
            rows = result.get("list")
            if not isinstance(rows, list):
                raise BybitPublicAPIError("Invalid instrument list")
            for row in rows:
                if not isinstance(row, dict):
                    continue
                if row.get("status") != "Trading" or row.get("quoteCoin") != "USDT":
                    continue
                if row.get("contractType") not in ("LinearPerpetual", "LinearFutures"):
                    continue
                lot = row.get("lotSizeFilter") or {}
                price = row.get("priceFilter") or {}
                leverage_filter = row.get("leverageFilter") or {}
                if not isinstance(lot, dict) or not isinstance(price, dict) or not isinstance(leverage_filter, dict):
                    continue
                try:
                    found.append(BybitInstrument(
                        symbol=str(row["symbol"]), base_coin=str(row["baseCoin"]),
                        quote_coin="USDT", tick_size=_dec(price.get("tickSize"), "tick size"),
                        qty_step=_dec(lot.get("qtyStep"), "quantity step"),
                        min_qty=_dec(lot.get("minOrderQty"), "minimum quantity"),
                        min_notional=_dec(lot.get("minNotionalValue", "0"), "minimum notional", zero=True),
                        max_leverage=_dec(leverage_filter.get("maxLeverage", "1"), "maximum leverage"),
                    ))
                except (KeyError, BybitPublicAPIError):
                    continue
            next_cursor = result.get("nextPageCursor") or ""
            if not next_cursor:
                return found
            if not isinstance(next_cursor, str) or next_cursor == cursor:
                raise BybitPublicAPIError("Invalid instrument pagination cursor")
            cursor = next_cursor
        raise BybitPublicAPIError("Instrument pagination exceeded 20 pages")
    def get_risk_limits(self, symbol: str) -> list[dict]:
        """Return validated, ascending USDT-linear risk tiers for one symbol."""
        if not symbol or not symbol.isalnum() or not symbol.endswith("USDT"):
            raise ValueError("Expected a USDT linear symbol such as BTCUSDT")
        rows = self._get("/v5/market/risk-limit", {
            "category": "linear", "symbol": symbol,
        }).get("list")
        if not isinstance(rows, list) or not rows:
            raise BybitPublicAPIError("Risk-limit response is empty or invalid")
        parsed = []
        for row in rows:
            if not isinstance(row, dict) or row.get("symbol") != symbol:
                raise BybitPublicAPIError("Risk-limit response contains an invalid symbol row")
            try:
                limit = _dec(row.get("riskLimitValue"), "risk limit")
                leverage = _dec(row.get("maxLeverage"), "risk-tier maximum leverage")
            except BybitPublicAPIError:
                raise
            # The exchange may publish tiers above this bot's hard cap.
            # Preserve the exchange value for diagnostics, but expose only the
            # capped value to all downstream sizing decisions.
            parsed.append({
                "id": row.get("id"),
                "symbol": symbol,
                "risk_limit_value": limit,
                "exchange_max_leverage": leverage,
                "max_leverage": min(leverage, Decimal("100")),
            })
        parsed.sort(key=lambda tier: tier["risk_limit_value"])
        if any(parsed[i]["risk_limit_value"] >= parsed[i + 1]["risk_limit_value"]
               for i in range(len(parsed) - 1)):
            raise BybitPublicAPIError("Risk-limit tiers are not strictly increasing")
        return parsed

    def get_tickers(self) -> list[dict]:
        rows = self._get("/v5/market/tickers", {"category": "linear"}).get("list")
        if not isinstance(rows, list):
            raise BybitPublicAPIError("Invalid ticker list")
        return [row for row in rows if isinstance(row, dict) and row.get("symbol")]

    def get_klines(self, symbol: str, interval: str = "1", limit: int = 100,
                   *, now_ms: int | None = None) -> list[BybitCandle]:
        if not symbol or not symbol.isalnum() or not symbol.endswith("USDT"):
            raise ValueError("Expected a USDT linear symbol such as BTCUSDT")
        if interval not in {"1", "3", "5", "15", "30", "60", "120", "240", "360", "720", "D", "W"}:
            raise ValueError("Unsupported Bybit kline interval")
        if not 1 <= limit <= 1000:
            raise ValueError("limit must be between 1 and 1000")
        rows = self._get("/v5/market/kline", {
            "category": "linear", "symbol": symbol, "interval": interval, "limit": limit
        }).get("list")
        if not isinstance(rows, list):
            raise BybitPublicAPIError("Invalid kline list")
        current = int(time.time() * 1000) if now_ms is None else now_ms
        seconds = 86400 if interval == "D" else 604800 if interval == "W" else int(interval) * 60
        parsed = []
        for row in rows:
            if not isinstance(row, list) or len(row) < 7:
                raise BybitPublicAPIError("Malformed kline row")
            try:
                stamp = int(row[0])
                if stamp + seconds * 1000 > current:
                    continue
                candle = BybitCandle(
                    symbol=symbol, interval=interval, timestamp_ms=stamp,
                    open=_dec(row[1], "open"), high=_dec(row[2], "high"),
                    low=_dec(row[3], "low"), close=_dec(row[4], "close"),
                    volume=_dec(row[5], "volume", zero=True),
                    turnover=_dec(row[6], "turnover", zero=True),
                )
                if candle.high < max(candle.open, candle.close, candle.low):
                    raise BybitPublicAPIError("Invalid candle high")
                if candle.low > min(candle.open, candle.close, candle.high):
                    raise BybitPublicAPIError("Invalid candle low")
                parsed.append(candle)
            except (ValueError, TypeError) as exc:
                raise BybitPublicAPIError("Malformed kline values") from exc
        parsed.sort(key=lambda item: item.timestamp_ms)
        if len({item.timestamp_ms for item in parsed}) != len(parsed):
            raise BybitPublicAPIError("Duplicate kline timestamps")
        return parsed

    def get_order_book(self, symbol: str, limit: int = 50) -> BybitOrderBook:
        if not symbol or not symbol.isalnum() or not symbol.endswith("USDT"):
            raise ValueError("Expected a USDT linear symbol such as BTCUSDT")
        if limit not in {1, 50, 100, 200, 500}:
            raise ValueError("Unsupported order-book limit")
        result = self._get("/v5/market/orderbook", {
            "category": "linear", "symbol": symbol, "limit": limit
        })
        try:
            bids = tuple((_dec(x[0], "bid price"), _dec(x[1], "bid size"))
                         for x in result["b"])
            asks = tuple((_dec(x[0], "ask price"), _dec(x[1], "ask size"))
                         for x in result["a"])
            stamp = int(result["ts"])
        except (KeyError, TypeError, ValueError, IndexError) as exc:
            raise BybitPublicAPIError("Malformed order book") from exc
        if not bids or not asks or bids[0][0] >= asks[0][0]:
            raise BybitPublicAPIError("Empty or crossed order book")
        return BybitOrderBook(symbol, stamp, bids, asks)
