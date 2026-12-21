"""Read-only Bybit Demo Trading API diagnostics.

This module deliberately exposes no order-placement or account-transfer methods.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import stat
import time
from decimal import Decimal, InvalidOperation
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


DEMO_BASE_URL = "https://api-demo.bybit.com"
DEFAULT_ENV_FILE = Path.home() / ".config" / "mexc-momentum-beast" / ".env"
RECV_WINDOW = "5000"


class BybitDemoError(RuntimeError):
    """Raised when a Bybit Demo request or response is invalid."""


def load_private_credentials(path: Path = DEFAULT_ENV_FILE) -> tuple[str, str]:
    try:
        info = path.stat()
    except OSError as exc:
        raise BybitDemoError(f"Private credentials file is unavailable: {path}") from exc
    if not stat.S_ISREG(info.st_mode):
        raise BybitDemoError("Credentials path must be a regular file")
    if info.st_mode & 0o077:
        raise BybitDemoError("Credentials file permissions are too broad; run chmod 600")
    values: dict[str, str] = {}
    try:
        for raw_line in path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip().strip('"').strip("'")
    except OSError as exc:
        raise BybitDemoError("Cannot read private credentials file") from exc
    api_key = values.get("BYBIT_DEMO_API_KEY", "")
    api_secret = values.get("BYBIT_DEMO_API_SECRET", "")
    if not api_key or not api_secret:
        raise BybitDemoError("BYBIT_DEMO_API_KEY or BYBIT_DEMO_API_SECRET is missing")
    return api_key, api_secret


@dataclass(frozen=True, slots=True)
class BybitDemoWalletBalance:
    coin: str
    equity: Decimal
    wallet_balance: Decimal
    available_balance: Decimal


class BybitDemoReadOnlyClient:
    """Minimal HMAC client pinned to Bybit Demo host and GET-only endpoints."""

    def __init__(self, api_key: str, api_secret: str, timeout: float = 10.0) -> None:
        if not api_key or not api_secret:
            raise ValueError("API credentials must be non-empty")
        if timeout <= 0:
            raise ValueError("timeout must be positive")
        self._api_key = api_key
        self._api_secret = api_secret.encode("utf-8")
        self._timeout = timeout

    def _get(self, endpoint: str, params: dict[str, str] | None = None) -> dict[str, Any]:
        allowed = {
            "/v5/user/query-api",
            "/v5/position/list",
            "/v5/order/realtime",
            "/v5/account/wallet-balance",
        }
        if endpoint not in allowed:
            raise BybitDemoError("Endpoint is not in the read-only allowlist")
        query = urlencode(sorted((params or {}).items()))
        timestamp = str(int(time.time() * 1000))
        payload = timestamp + self._api_key + RECV_WINDOW + query
        signature = hmac.new(
            self._api_secret, payload.encode("utf-8"), hashlib.sha256
        ).hexdigest()
        url = DEMO_BASE_URL + endpoint + (("?" + query) if query else "")
        request = Request(
            url,
            method="GET",
            headers={
                "X-BAPI-API-KEY": self._api_key,
                "X-BAPI-TIMESTAMP": timestamp,
                "X-BAPI-RECV-WINDOW": RECV_WINDOW,
                "X-BAPI-SIGN": signature,
                "X-BAPI-SIGN-TYPE": "2",
                "Accept": "application/json",
                "User-Agent": "mexc-momentum-beast/bybit-demo-readonly",
            },
        )
        try:
            with urlopen(request, timeout=self._timeout) as response:
                raw = response.read(1_000_001)
        except HTTPError as exc:
            raise BybitDemoError(f"Bybit Demo HTTP error: {exc.code}") from exc
        except (URLError, TimeoutError, OSError) as exc:
            raise BybitDemoError(f"Bybit Demo network error: {type(exc).__name__}") from exc
        if len(raw) > 1_000_000:
            raise BybitDemoError("Bybit response exceeded the 1 MB safety limit")
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise BybitDemoError("Bybit returned invalid JSON") from exc
        if not isinstance(data, dict):
            raise BybitDemoError("Bybit returned an unexpected response")
        if data.get("retCode") != 0:
            # Bybit may echo the signed origin string (including the API key) in retMsg.
            # Never print or propagate retMsg from an authentication failure.
            code = data.get("retCode", "unknown")
            raise BybitDemoError(f"Bybit retCode={code}; response message suppressed for credential safety")
        result = data.get("result")
        if not isinstance(result, dict):
            raise BybitDemoError("Bybit response is missing result object")
        return result

    def query_api_key(self) -> dict[str, Any]:
        return self._get("/v5/user/query-api")

    def get_linear_positions(self) -> list[dict[str, Any]]:
        result = self._get("/v5/position/list", {"category": "linear", "settleCoin": "USDT"})
        rows = result.get("list", [])
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise BybitDemoError("Invalid position list in Bybit response")
        return rows

    def get_unified_usdt_balance(self) -> BybitDemoWalletBalance:
        """Read Unified-account USDT balance; never changes account state."""
        result = self._get("/v5/account/wallet-balance", {
            "accountType": "UNIFIED", "coin": "USDT"
        })
        accounts = result.get("list", [])
        if not isinstance(accounts, list) or len(accounts) != 1 or not isinstance(accounts[0], dict):
            raise BybitDemoError("Invalid Unified wallet response")
        account = accounts[0]
        coins = account.get("coin", [])
        if not isinstance(coins, list):
            raise BybitDemoError("Invalid wallet coin list")
        usdt = next((row for row in coins if isinstance(row, dict) and row.get("coin") == "USDT"), None)
        if usdt is None:
            raise BybitDemoError("USDT balance was not returned")
        def amount(value: object, field: str) -> Decimal:
            try:
                parsed = Decimal(str(value))
            except (InvalidOperation, TypeError, ValueError) as exc:
                raise BybitDemoError(f"Invalid wallet {field}") from exc
            if not parsed.is_finite() or parsed < 0:
                raise BybitDemoError(f"Invalid wallet {field}")
            return parsed
        equity = amount(usdt.get("equity", usdt.get("walletBalance")), "equity")
        wallet = amount(usdt.get("walletBalance"), "wallet balance")
        # Unified account-level available balance is USD-denominated and
        # is the conservative margin figure consumed by the risk planner.
        available = amount(account.get("totalAvailableBalance"), "available balance")
        return BybitDemoWalletBalance("USDT", equity, wallet, available)

    def get_open_linear_orders(self) -> list[dict[str, Any]]:
        result = self._get("/v5/order/realtime", {"category": "linear", "settleCoin": "USDT"})
        rows = result.get("list", [])
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise BybitDemoError("Invalid order list in Bybit response")
        return rows


def _safe_check(label: str, operation) -> bool:
    try:
        value = operation()
    except BybitDemoError as exc:
        print(f"{label}: FAILED ({exc})")
        return False
    if label == "API key":
        permissions = value.get("permissions", {})
        contract = permissions.get("ContractTrade", []) if isinstance(permissions, dict) else []
        print("API key: AUTHENTICATED")
        print(f"Contract permissions: {', '.join(contract) if contract else 'not reported'}")
        print(f"Read-only key: {'yes' if value.get('readOnly') == 1 else 'no'}")
    elif label == "Positions":
        active = [row for row in value if str(row.get("size", "0")) not in {"0", "0.0", ""}]
        print(f"Positions: OK ({len(active)} non-zero, {len(value)} rows)")
    elif label == "USDT balance":
        print(f"USDT balance: OK (equity={value.equity}, wallet={value.wallet_balance}, available={value.available_balance})")
    elif label == "Open orders":
        print(f"Open orders: OK ({len(value)} rows)")
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description="Read-only Bybit Demo API connectivity check")
    parser.add_argument("--env-file", type=Path, default=DEFAULT_ENV_FILE)
    args = parser.parse_args()
    print("BYBIT DEMO API — READ-ONLY DIAGNOSTICS")
    print(f"Endpoint: {DEMO_BASE_URL}")
    print("Order placement: DISABLED (no order methods; GET allowlist only)")
    try:
        api_key, api_secret = load_private_credentials(args.env_file)
        client = BybitDemoReadOnlyClient(api_key, api_secret)
    except (BybitDemoError, ValueError) as exc:
        print(f"SETUP FAILED: {exc}")
        return 2
    key_ok = _safe_check("API key", client.query_api_key)
    positions_ok = _safe_check("Positions", client.get_linear_positions) if key_ok else False
    balance_ok = _safe_check("USDT balance", client.get_unified_usdt_balance) if key_ok else False
    positions_ok = _safe_check("Positions", client.get_linear_positions) if key_ok else False
    orders_ok = _safe_check("Open orders", client.get_open_linear_orders) if key_ok else False
    passed = key_ok and balance_ok and positions_ok and orders_ok
    print("Result: " + ("READ-ONLY CONNECTION CHECK PASSED" if passed else "PARTIAL/FAILED — inspect diagnostics"))
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
