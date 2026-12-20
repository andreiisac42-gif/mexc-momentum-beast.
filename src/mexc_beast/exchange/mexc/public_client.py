from __future__ import annotations

import json
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen


class MexcPublicAPIError(RuntimeError):
    """Raised when the public MEXC API cannot provide valid market data."""


class MexcPublicClient:
    """Small standard-library-only client for public MEXC Futures REST endpoints."""

    def __init__(self, base_url: str, timeout: int = 8) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        # One shared limiter per client instance: monitor, stream snapshots and
        # paper-cycle requests all use this same client.
        self._depth_rate_lock = threading.Lock()
        self._depth_next_request = 0.0
        self._depth_min_interval = 1.10
        self._depth_cooldown_until = 0.0

    def _get(self, path: str) -> object:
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
            raise MexcPublicAPIError(
                f"MEXC rejected {path}: code={code}, message={message}"
            )
        return payload.get("data")

    def get_order_book_depth(self, symbol: str, limit: int = 1000) -> dict:
        """Fetch a full public Futures depth snapshot for local book initialization."""
        if not symbol or any(ch not in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_" for ch in symbol):
            raise ValueError("Invalid MEXC contract symbol")
        if limit < 1 or limit > 1000:
            raise ValueError("Depth snapshot limit must be between 1 and 1000")
        # Serialize all depth REST calls and keep a conservative global pace.
        # MEXC responds with code 510 when this endpoint is overused.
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
        """Fetch public Futures OHLCV candles; start/end are Unix seconds."""
        allowed = {"Min1", "Min5", "Min15", "Min30", "Min60", "Hour4", "Hour8", "Day1", "Week1"}
        if not symbol or any(ch not in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_" for ch in symbol):
            raise ValueError("Invalid MEXC contract symbol")
        if interval not in allowed:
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
        data = self._get(f"/api/v1/contract/kline/{quote(symbol, safe='')}{query}")
        if not isinstance(data, dict):
            raise MexcPublicAPIError("MEXC K-line endpoint did not return an object")
        return data

    def get_contracts(self) -> list[dict]:
        data = self._get("/api/v1/contract/detail/country")
        if not isinstance(data, list):
            raise MexcPublicAPIError("MEXC contract endpoint did not return a list")
        return [item for item in data if isinstance(item, dict)]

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
        data = self._get("/api/v1/contract/ticker")
        if isinstance(data, dict):
            data = [data]
        if not isinstance(data, list):
            raise MexcPublicAPIError("MEXC ticker endpoint did not return a list")
        return [item for item in data if isinstance(item, dict)]
