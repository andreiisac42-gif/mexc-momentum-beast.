from __future__ import annotations

import json
import threading
import time
from email.utils import parsedate_to_datetime
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen


class MexcPublicAPIError(RuntimeError):
    """Raised when the public MEXC API cannot provide valid market data."""


class MexcPublicClient:
    """Public MEXC client with bounded REST pacing and short market-data caches."""

    _KLINE_CACHE_TTL = {
        "Min1": 30.0, "Min5": 60.0, "Min15": 90.0, "Min30": 120.0,
        "Min60": 180.0, "Hour4": 300.0, "Hour8": 600.0,
        "Day1": 600.0, "Week1": 900.0,
    }

    def __init__(self, base_url: str, timeout: int = 8) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._depth_rate_lock = threading.Lock()
        self._depth_next_request = 0.0
        self._depth_min_interval = 1.10
        self._depth_cooldown_until = 0.0
        # Serialize REST calls. A 510 response pauses all endpoints on this client.
        self._request_lock = threading.Lock()
        self._next_request_at = 0.0
        self._cooldown_until = 0.0
        self._request_min_interval = 0.50
        self._cache_lock = threading.Lock()
        self._cache: dict[tuple, tuple[float, object]] = {}
        self._server_time_offset_seconds: float | None = None
        self._server_time_lock = threading.Lock()

    def server_now_seconds(self) -> int:
        """Return exchange-clock time when an HTTP Date header has been observed.

        Android/Termux device clocks can drift. Candle validation must use the
        exchange's clock, not a potentially incorrect handset clock. Until a
        server Date header is available, fall back to local wall-clock time.
        """
        with self._server_time_lock:
            offset = self._server_time_offset_seconds
        return int(time.time() + offset) if offset is not None else int(time.time())

    def _observe_server_date(self, response) -> None:
        headers = getattr(response, "headers", None)
        if headers is None:
            return
        try:
            raw_date = headers.get("Date")
            if not raw_date:
                return
            server_timestamp = parsedate_to_datetime(raw_date).timestamp()
            offset = server_timestamp - time.time()
            # Reject obviously malformed/intercepted clock values. A large
            # handset drift is valid; a multi-year offset is not.
            if abs(offset) > 7 * 24 * 60 * 60:
                return
            with self._server_time_lock:
                self._server_time_offset_seconds = offset
        except (TypeError, ValueError, OverflowError):
            return

    def _cached(self, key: tuple, ttl: float, loader):
        now = time.monotonic()
        with self._cache_lock:
            entry = self._cache.get(key)
            if entry is not None and entry[0] > now:
                return entry[1]
        value = loader()
        with self._cache_lock:
            self._cache[key] = (time.monotonic() + ttl, value)
        return value

    def _get(self, path: str) -> object:
        with self._request_lock:
            now = time.monotonic()
            if now < self._cooldown_until:
                remaining = self._cooldown_until - now
                raise MexcPublicAPIError(
                    f"MEXC REST cooldown active for {remaining:.1f}s after rate limit (code=510)"
                )
            wait_for = max(self._next_request_at - now, 0.0)
            if wait_for:
                time.sleep(wait_for)
            self._next_request_at = time.monotonic() + self._request_min_interval
            request = Request(
                f"{self.base_url}{path}",
                headers={
                    "Accept": "application/json",
                    "Accept-Language": "en",
                    "User-Agent": "mexc-momentum-beast/0.12.0",
                },
                method="GET",
            )
            try:
                with urlopen(request, timeout=self.timeout) as response:
                    self._observe_server_date(response)
                    raw = response.read()
            except HTTPError as exc:
                detail = exc.read(500).decode("utf-8", errors="replace")
                raise MexcPublicAPIError(
                    f"MEXC HTTP {exc.code} for {path}: {detail}"
                ) from exc
            except (URLError, TimeoutError, OSError) as exc:
                raise MexcPublicAPIError(
                    f"MEXC request failed for {path}: {exc}"
                ) from exc

            try:
                payload = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise MexcPublicAPIError(
                    f"MEXC returned invalid JSON for {path}"
                ) from exc

            if not isinstance(payload, dict) or payload.get("success") is not True:
                code = payload.get("code") if isinstance(payload, dict) else "UNKNOWN"
                message = payload.get("message") if isinstance(payload, dict) else ""
                if str(code) == "510":
                    self._cooldown_until = time.monotonic() + 60.0
                    self._next_request_at = self._cooldown_until
                raise MexcPublicAPIError(
                    f"MEXC rejected {path}: code={code}, message={message}"
                )
            return payload.get("data")

    def get_order_book_depth(self, symbol: str, limit: int = 1000) -> dict:
        """Fetch a public Futures depth snapshot with a conservative depth pace."""
        if not symbol or any(ch not in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_" for ch in symbol):
            raise ValueError("Invalid MEXC contract symbol")
        if limit < 1 or limit > 1000:
            raise ValueError("Depth snapshot limit must be between 1 and 1000")
        with self._depth_rate_lock:
            now = time.monotonic()
            wait_for = max(self._depth_next_request - now, self._depth_cooldown_until - now, 0.0)
            if wait_for:
                time.sleep(wait_for)
            self._depth_next_request = time.monotonic() + self._depth_min_interval
            try:
                data = self._get(f"/api/v1/contract/depth/{quote(symbol, safe='')}?limit={limit}")
            except MexcPublicAPIError as exc:
                if "code=510" in str(exc):
                    self._depth_cooldown_until = time.monotonic() + 8.0
                    self._depth_next_request = self._depth_cooldown_until
                raise
        if not isinstance(data, dict):
            raise MexcPublicAPIError("MEXC depth endpoint did not return an object")
        return data

    def get_klines(
        self, symbol: str, interval: str = "Min1",
        start: int | None = None, end: int | None = None,
    ) -> dict:
        """Fetch public OHLCV candles; cache only unbounded live-window requests."""
        if not symbol or any(ch not in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_" for ch in symbol):
            raise ValueError("Invalid MEXC contract symbol")
        if interval not in self._KLINE_CACHE_TTL:
            raise ValueError(f"Unsupported MEXC candle interval: {interval}")
        if start is not None and start <= 0:
            raise ValueError("Candle start must be a positive Unix timestamp in seconds")
        if end is not None and end <= 0:
            raise ValueError("Candle end must be a positive Unix timestamp in seconds")
        if start is not None and end is not None and start >= end:
            raise ValueError("Candle start must be earlier than end")
        query = f"?interval={interval}"
        if start is not None:
            query += f"&start={int(start)}"
        if end is not None:
            query += f"&end={int(end)}"

        def load():
            data = self._get(f"/api/v1/contract/kline/{quote(symbol, safe='')}{query}")
            if not isinstance(data, dict):
                raise MexcPublicAPIError("MEXC K-line endpoint did not return an object")
            return data

        if start is not None or end is not None:
            return load()
        return self._cached(("kline", symbol, interval), self._KLINE_CACHE_TTL[interval], load)

    def get_contracts(self) -> list[dict]:
        def load():
            data = self._get("/api/v1/contract/detail/country")
            if not isinstance(data, list):
                raise MexcPublicAPIError("MEXC contract endpoint did not return a list")
            return [item for item in data if isinstance(item, dict)]
        return self._cached(("contracts",), 300.0, load)

    def get_funding_rate_history(self, symbol: str, page_num: int = 1, page_size: int = 1000) -> dict:
        """Fetch public historical funding rates and settlement timestamps."""
        if not symbol or any(ch not in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_" for ch in symbol):
            raise ValueError("Invalid MEXC contract symbol")
        if page_num < 1 or page_size < 1 or page_size > 1000:
            raise ValueError("Funding history page must be positive and page_size <= 1000")
        path = (f"/api/v1/contract/funding_rate/history?symbol={quote(symbol, safe='')}"
                f"&page_num={page_num}&page_size={page_size}")
        data = self._get(path)
        if not isinstance(data, dict) or not isinstance(data.get("resultList"), list):
            raise MexcPublicAPIError("MEXC funding history endpoint returned an invalid payload")
        return data

    def get_tickers(self) -> list[dict]:
        def load():
            data = self._get("/api/v1/contract/ticker")
            if isinstance(data, dict):
                data = [data]
            if not isinstance(data, list):
                raise MexcPublicAPIError("MEXC ticker endpoint did not return a list")
            return [item for item in data if isinstance(item, dict)]
        return self._cached(("tickers",), 45.0, load)
