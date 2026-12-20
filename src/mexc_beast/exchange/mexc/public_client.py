from __future__ import annotations

import json
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


class MexcPublicAPIError(RuntimeError):
    """Raised when the public MEXC API cannot provide valid market data."""


class MexcPublicClient:
    """Small standard-library-only client for public MEXC Futures REST endpoints."""

    def __init__(self, base_url: str, timeout: int = 8) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def _get(self, path: str) -> object:
        request = Request(
            f"{self.base_url}{path}",
            headers={
                "Accept": "application/json",
                "Accept-Language": "en",
                "User-Agent": "mexc-momentum-beast/0.2.0",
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

    def get_contracts(self) -> list[dict]:
        data = self._get("/api/v1/contract/detail/country")
        if not isinstance(data, list):
            raise MexcPublicAPIError("MEXC contract endpoint did not return a list")
        return [item for item in data if isinstance(item, dict)]

    def get_tickers(self) -> list[dict]:
        data = self._get("/api/v1/contract/ticker")
        if isinstance(data, dict):
            data = [data]
        if not isinstance(data, list):
            raise MexcPublicAPIError("MEXC ticker endpoint did not return a list")
        return [item for item in data if isinstance(item, dict)]
