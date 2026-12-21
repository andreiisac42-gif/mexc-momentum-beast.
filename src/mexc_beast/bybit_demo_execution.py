"""Order-capable client pinned to Bybit Demo only.

No mainnet URL is accepted. Callers must explicitly opt in at the CLI layer;
this module never submits an order merely by being imported or instantiated.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import time
from decimal import Decimal
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from typing import Any

from mexc_beast.bybit_demo import DEFAULT_ENV_FILE, BybitDemoError, load_private_credentials

DEMO_BASE_URL = "https://api-demo.bybit.com"
RECV_WINDOW = "5000"


class BybitDemoExecutionError(RuntimeError):
    """A Bybit Demo trading request failed or returned invalid data."""


class BybitDemoExecutionClient:
    """Minimal signed V5 client for USDT linear Demo trading."""

    def __init__(self, api_key: str, api_secret: str, *, timeout: float = 10.0,
                 base_url: str = DEMO_BASE_URL) -> None:
        if base_url.rstrip("/") != DEMO_BASE_URL:
            raise ValueError("Execution client is pinned to https://api-demo.bybit.com")
        if not api_key or not api_secret:
            raise ValueError("API credentials must be non-empty")
        if not 1 <= timeout <= 20:
            raise ValueError("timeout must be between 1 and 20 seconds")
        self._api_key = api_key
        self._secret = api_secret.encode("utf-8")
        self._timeout = timeout
        self.base_url = DEMO_BASE_URL

    @classmethod
    def from_env_file(cls, path=DEFAULT_ENV_FILE):
        key, secret = load_private_credentials(path)
        return cls(key, secret)

    def _request(self, method: str, endpoint: str,
                 params: dict[str, Any] | None = None) -> dict[str, Any]:
        if method not in {"GET", "POST"} or not endpoint.startswith("/v5/"):
            raise BybitDemoExecutionError("Unsupported private request")
        values = params or {}
        timestamp = str(int(time.time() * 1000))
        if method == "GET":
            encoded = urlencode(sorted((str(k), str(v)) for k, v in values.items()))
            payload = timestamp + self._api_key + RECV_WINDOW + encoded
            url = self.base_url + endpoint + (("?" + encoded) if encoded else "")
            data = None
        else:
            data = json.dumps(values, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
            payload = timestamp + self._api_key + RECV_WINDOW + data.decode("utf-8")
            url = self.base_url + endpoint
        signature = hmac.new(self._secret, payload.encode("utf-8"), hashlib.sha256).hexdigest()
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "X-BAPI-API-KEY": self._api_key,
            "X-BAPI-TIMESTAMP": timestamp,
            "X-BAPI-RECV-WINDOW": RECV_WINDOW,
            "X-BAPI-SIGN": signature,
            "X-BAPI-SIGN-TYPE": "2",
            "User-Agent": "mexc-momentum-beast/bybit-demo-execution",
        }
        request = Request(url, data=data, headers=headers, method=method)
        try:
            with urlopen(request, timeout=self._timeout) as response:
                raw = response.read(1_000_001)
        except HTTPError as exc:
            raise BybitDemoExecutionError(f"Bybit Demo HTTP error: {exc.code}") from exc
        except (URLError, TimeoutError, OSError) as exc:
            raise BybitDemoExecutionError(f"Bybit Demo network error: {type(exc).__name__}") from exc
        if len(raw) > 1_000_000:
            raise BybitDemoExecutionError("Bybit response exceeded 1 MB")
        try:
            body = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise BybitDemoExecutionError("Bybit returned invalid JSON") from exc
        if not isinstance(body, dict):
            raise BybitDemoExecutionError("Unexpected Bybit response")
        if body.get("retCode") != 0:
            # retMsg is an exchange diagnostic, not a credential; sanitize and cap it.
            code = body.get("retCode", "unknown")
            message = re.sub(r"[\x00-\x1f\x7f]", " ", str(body.get("retMsg", "")))[:180]
            suffix = f": {message}" if message else ""
            raise BybitDemoExecutionError(f"Bybit retCode={code}{suffix}")
        result = body.get("result")
        if not isinstance(result, dict):
            raise BybitDemoExecutionError("Bybit response is missing result")
        return result

    def get_wallet_balance(self) -> dict[str, Decimal]:
        result = self._request("GET", "/v5/account/wallet-balance",
                               {"accountType": "UNIFIED", "coin": "USDT"})
        accounts = result.get("list")
        if not isinstance(accounts, list) or len(accounts) != 1 or not isinstance(accounts[0], dict):
            raise BybitDemoExecutionError("Invalid Unified wallet response")
        account = accounts[0]
        coins = account.get("coin", [])
        if not isinstance(coins, list):
            raise BybitDemoExecutionError("Invalid Unified coin list")
        row = next((x for x in coins if isinstance(x, dict) and x.get("coin") == "USDT"), None)
        if row is None:
            raise BybitDemoExecutionError("USDT wallet row missing")
        try:
            # Bybit account-wide totals are USD-valued; coin fields are denominated in that coin.
            account_equity_usd = Decimal(str(account["totalEquity"]))
            account_wallet_usd = Decimal(str(account["totalWalletBalance"]))
            account_available_usd = Decimal(str(account["totalAvailableBalance"]))
            usdt_equity = Decimal(str(row["equity"]))
            usdt_wallet = Decimal(str(row["walletBalance"]))
            usdt_unrealised_pnl = Decimal(str(row.get("unrealisedPnl", "0")))
        except Exception as exc:
            raise BybitDemoExecutionError("Invalid Unified wallet numeric fields") from exc
        values = (account_equity_usd, account_wallet_usd, account_available_usd,
                  usdt_equity, usdt_wallet, usdt_unrealised_pnl)
        if any(not x.is_finite() for x in values) or any(
            x < 0 for x in values[:5]
        ):
            raise BybitDemoExecutionError("Invalid Unified wallet numeric fields")
        if account_equity_usd <= 0 or account_available_usd > account_equity_usd * Decimal("1.05"):
            raise BybitDemoExecutionError("Inconsistent account-wide USD balance fields")
        return {
            # Compatibility keys now intentionally contain account-wide USD values,
            # so risk sizing uses a consistent USD-equivalent basis.
            "equity": account_equity_usd,
            "available_balance": account_available_usd,
            "account_equity_usd": account_equity_usd,
            "account_wallet_balance_usd": account_wallet_usd,
            "account_available_balance_usd": account_available_usd,
            "usdt_equity": usdt_equity,
            "usdt_wallet_balance": usdt_wallet,
            "usdt_unrealised_pnl": usdt_unrealised_pnl,
        }

    def get_positions(self, symbol: str | None = None) -> list[dict[str, Any]]:
        params: dict[str, str] = {"category": "linear", "settleCoin": "USDT"}
        if symbol:
            params["symbol"] = symbol
        result = self._request("GET", "/v5/position/list", params)
        rows = result.get("list")
        if not isinstance(rows, list) or any(not isinstance(x, dict) for x in rows):
            raise BybitDemoExecutionError("Invalid position list")
        return [x for x in rows if Decimal(str(x.get("size", "0"))) > 0]

    def get_open_orders(self, symbol: str | None = None) -> list[dict[str, Any]]:
        # Only ordinary active entry orders reserve a position slot. Position-attached
        # TP/SL orders are returned under tpslOrder/StopOrder and must not block entries.
        params: dict[str, str] = {
            "category": "linear", "settleCoin": "USDT",
            "openOnly": "0", "orderFilter": "Order",
        }
        if symbol:
            params["symbol"] = symbol
        result = self._request("GET", "/v5/order/realtime", params)
        rows = result.get("list")
        if not isinstance(rows, list) or any(not isinstance(x, dict) for x in rows):
            raise BybitDemoExecutionError("Invalid open-order list")
        return rows

    def get_order_status(self, symbol: str, order_id: str) -> dict[str, Any]:
        if not symbol.endswith("USDT") or not order_id:
            raise ValueError("A valid USDT symbol and order ID are required")
        params = {
            "category": "linear", "symbol": symbol, "orderId": order_id,
            "orderFilter": "Order",
        }
        result = self._request("GET", "/v5/order/realtime", params)
        rows = result.get("list")
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise BybitDemoExecutionError("Invalid realtime order-status response")
        matches = [row for row in rows if str(row.get("orderId", "")) == order_id]
        if matches:
            return matches[0]
        # Market orders may leave the realtime window quickly. Recover by the
        # exact orderId from history; never accept a merely same-symbol row.
        history = self._request("GET", "/v5/order/history", {
            **params, "limit": "1",
        })
        history_rows = history.get("list")
        if not isinstance(history_rows, list) or any(not isinstance(row, dict) for row in history_rows):
            raise BybitDemoExecutionError("Invalid order-history status response")
        history_matches = [
            row for row in history_rows
            if str(row.get("orderId", "")) == order_id
            and str(row.get("symbol", "")) == symbol
        ]
        if history_matches:
            return history_matches[0]
        raise BybitDemoExecutionError("Order status is not yet available in realtime or history")

    def get_order_status_by_link_id(self, symbol: str, order_link_id: str) -> dict[str, Any]:
        """Reconcile an entry after a restart when the POST response/order ID was lost."""
        if (not re.fullmatch(r"[A-Z0-9]{2,30}USDT", symbol)
                or not re.fullmatch(r"[A-Za-z0-9_-]{1,36}", order_link_id)):
            raise ValueError("A valid USDT symbol and order link ID are required")
        params = {
            "category": "linear", "symbol": symbol,
            "orderLinkId": order_link_id, "orderFilter": "Order",
        }
        result = self._request("GET", "/v5/order/realtime", params)
        rows = result.get("list")
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise BybitDemoExecutionError("Invalid order-link reconciliation response")
        if rows:
            return rows[0]
        # Market orders can leave the realtime window quickly. Query order history
        # before declaring the saved intent unresolved.
        history = self._request("GET", "/v5/order/history", {
            "category": "linear", "symbol": symbol,
            "orderLinkId": order_link_id, "orderFilter": "Order", "limit": "1",
        })
        history_rows = history.get("list")
        if not isinstance(history_rows, list) or any(not isinstance(row, dict) for row in history_rows):
            raise BybitDemoExecutionError("Invalid order-link history response")
        if history_rows:
            return history_rows[0]
        raise BybitDemoExecutionError("Saved order link is not yet visible on Bybit")

    @staticmethod
    def _validate_history_query(symbol: str | None, limit: int) -> None:
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 50:
            raise ValueError("History limit must be between 1 and 50")
        if symbol is not None and not re.fullmatch(r"[A-Z0-9]{2,30}USDT", symbol):
            raise ValueError("History symbol must be a USDT linear symbol")

    def get_order_history(self, *, symbol: str | None = None,
                          limit: int = 50) -> list[dict[str, Any]]:
        """Read recent USDT linear order history; never changes exchange state."""
        self._validate_history_query(symbol, limit)
        params: dict[str, str] = {
            "category": "linear", "settleCoin": "USDT", "limit": str(limit),
        }
        if symbol:
            params["symbol"] = symbol
        result = self._request("GET", "/v5/order/history", params)
        rows = result.get("list")
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise BybitDemoExecutionError("Invalid order-history response")
        return rows

    def get_execution_history(self, *, symbol: str | None = None,
                              limit: int = 50) -> list[dict[str, Any]]:
        """Read recent USDT linear executions, including exchange-reported fees."""
        self._validate_history_query(symbol, limit)
        params: dict[str, str] = {
            "category": "linear", "limit": str(limit),
        }
        if symbol:
            params["symbol"] = symbol
        result = self._request("GET", "/v5/execution/list", params)
        rows = result.get("list")
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise BybitDemoExecutionError("Invalid execution-history response")
        return rows

    def get_closed_pnl_history(self, *, symbol: str | None = None,
                               limit: int = 50) -> list[dict[str, Any]]:
        """Read Bybit's exchange-calculated closed-position PnL; never changes state."""
        self._validate_history_query(symbol, limit)
        params: dict[str, str] = {"category": "linear", "limit": str(limit)}
        if symbol:
            params["symbol"] = symbol
        result = self._request("GET", "/v5/position/closed-pnl", params)
        rows = result.get("list")
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise BybitDemoExecutionError("Invalid closed-PnL history response")
        return rows

    def get_protective_order_history(self, *, symbol: str | None = None,
                                     limit: int = 50) -> list[dict[str, Any]]:
        """Read historical TP/SL conditional orders using both Bybit order filters."""
        self._validate_history_query(symbol, limit)
        rows_by_id: dict[str, dict[str, Any]] = {}
        for order_filter in ("tpslOrder", "StopOrder"):
            params: dict[str, str] = {
                "category": "linear", "settleCoin": "USDT",
                "limit": str(limit), "orderFilter": order_filter,
            }
            if symbol:
                params["symbol"] = symbol
            result = self._request("GET", "/v5/order/history", params)
            rows = result.get("list")
            if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
                raise BybitDemoExecutionError("Invalid protective-order history response")
            for row in rows:
                key = str(row.get("orderId") or row.get("orderLinkId") or
                          f"{order_filter}:{len(rows_by_id)}")
                rows_by_id[key] = row
        return sorted(rows_by_id.values(),
                      key=lambda row: str(row.get("createdTime", "")), reverse=True)[:limit]

    def get_active_protective_orders(self, *, symbol: str | None = None,
                                     limit: int = 50) -> list[dict[str, Any]]:
        """Read currently active exchange-side TP/SL conditional orders."""
        self._validate_history_query(symbol, limit)
        rows_by_id: dict[str, dict[str, Any]] = {}
        for order_filter in ("tpslOrder", "StopOrder"):
            params: dict[str, str] = {
                "category": "linear", "settleCoin": "USDT",
                "openOnly": "0", "limit": str(limit), "orderFilter": order_filter,
            }
            if symbol:
                params["symbol"] = symbol
            result = self._request("GET", "/v5/order/realtime", params)
            rows = result.get("list")
            if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
                raise BybitDemoExecutionError("Invalid active protective-order response")
            for row in rows:
                key = str(row.get("orderId") or row.get("orderLinkId") or
                          f"{order_filter}:{len(rows_by_id)}")
                rows_by_id[key] = row
        return list(rows_by_id.values())[:limit]

    def get_taker_fee_rate(self, symbol: str) -> Decimal:
        """Return the conservative Demo taker fee estimate.

        Bybit Demo currently rejects /v5/account/fee-rate with retCode=10001,
        even though the same endpoint is documented for authenticated accounts.
        Keep Demo position management deterministic and fee-aware by using the
        documented standard linear taker estimate; never retry the unsupported
        private endpoint on every scanner cycle.
        """
        if not re.fullmatch(r"[A-Z0-9]{2,30}USDT", symbol):
            raise ValueError("A valid USDT linear symbol is required")
        return Decimal("0.0006")

    def set_leverage(self, symbol: str, leverage: int, instrument_max_leverage: Decimal) -> None:
        maximum = min(Decimal("100"), instrument_max_leverage)
        if not symbol.endswith("USDT") or not 1 <= leverage <= 100:
            raise ValueError("Invalid symbol or leverage")
        if Decimal(leverage) > maximum:
            raise ValueError("Selected leverage exceeds this contract's maximum")
        value = str(leverage)
        try:
            self._request("POST", "/v5/position/set-leverage", {
                "category": "linear", "symbol": symbol,
                "buyLeverage": value, "sellLeverage": value,
            })
        except BybitDemoExecutionError as exc:
            # Bybit V5 retCode 110043 means the requested leverage is already set.
            # This is an idempotent success; continue to the separately validated entry.
            if "Bybit retCode=110043" not in str(exc):
                raise

    def place_market_entry(self, *, symbol: str, side: str, quantity: Decimal,
                           stop_loss: Decimal, take_profit: Decimal,
                           order_link_id: str, position_idx: int = 0) -> dict[str, Any]:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,36}", order_link_id):
            raise ValueError("order_link_id must be 1-36 safe characters")
        if not symbol.endswith("USDT") or side not in {"Buy", "Sell"}:
            raise ValueError("Only USDT linear Buy/Sell orders are supported")
        if any(not x.is_finite() or x <= 0 for x in (quantity, stop_loss, take_profit)):
            raise ValueError("Quantity, stop loss and take profit must be positive and finite")
        if position_idx not in {0, 1, 2}:
            raise ValueError("position_idx must be 0, 1 or 2")
        if (side == "Buy" and not stop_loss < take_profit) or (side == "Sell" and not take_profit < stop_loss):
            raise ValueError("Stop-loss/take-profit ordering is invalid")
        return self._request("POST", "/v5/order/create", {
            "category": "linear", "symbol": symbol, "side": side,
            "orderType": "Market", "qty": format(quantity, "f"),
            "positionIdx": position_idx, "orderLinkId": order_link_id,
            "takeProfit": format(take_profit, "f"),
            "stopLoss": format(stop_loss, "f"),
            "tpTriggerBy": "MarkPrice", "slTriggerBy": "MarkPrice",
            "tpslMode": "Full", "tpOrderType": "Market", "slOrderType": "Market",
        })

    def set_trailing_stop(self, *, symbol: str, position_idx: int,
                          trailing_distance: Decimal, active_price: Decimal | None = None) -> dict[str, Any]:
        if not symbol.endswith("USDT") or position_idx not in {0, 1, 2}:
            raise ValueError("Invalid symbol or position index")
        if not trailing_distance.is_finite() or trailing_distance <= 0:
            raise ValueError("Trailing distance must be positive and finite")
        params: dict[str, str] = {
            "category": "linear", "symbol": symbol, "tpslMode": "Full",
            "positionIdx": str(position_idx), "trailingStop": format(trailing_distance, "f"),
        }
        if active_price is not None:
            if not active_price.is_finite() or active_price <= 0:
                raise ValueError("Active price must be positive and finite")
            params["activePrice"] = format(active_price, "f")
        return self._request("POST", "/v5/position/trading-stop", params)

    def close_position_market(self, position: dict[str, Any]) -> dict[str, Any]:
        symbol = str(position.get("symbol", ""))
        side = str(position.get("side", ""))
        idx = int(position.get("positionIdx", 0))
        quantity = Decimal(str(position.get("size", "0")))
        if not symbol.endswith("USDT") or side not in {"Buy", "Sell"} or idx not in {0, 1, 2}:
            raise ValueError("Invalid position payload")
        if not quantity.is_finite() or quantity <= 0:
            raise ValueError("Invalid position size")
        return self._request("POST", "/v5/order/create", {
            "category": "linear", "symbol": symbol,
            "side": "Sell" if side == "Buy" else "Buy",
            "orderType": "Market", "qty": format(quantity, "f"),
            "positionIdx": idx, "reduceOnly": True,
        })
