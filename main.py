import math
import os
import json
import copy
import time
import argparse
import traceback
from datetime import datetime, timezone
from collections import defaultdict
import ccxt

ROOT = os.path.dirname(os.path.abspath(__file__))
CFG = os.path.join(ROOT, "config.json")
STATE = os.path.join(ROOT, "paper_state.json")
REPORTS = os.path.join(ROOT, "reports")
API_KEYS = os.path.join(os.path.expanduser("~"), ".config", "crypto_arb_paper_v5", "api_keys.json")


def stamp():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def read_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return default


def write_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


def new_state(capital, execution_exchange, exchange_ids):
    capital = float(capital)
    return {
        "created_at": stamp(),
        "starting_capital_usdt": capital * len(exchange_ids),
        "starting_capital_per_exchange_usdt": capital,
        "execution_exchange": execution_exchange,
        "wallets": {
            exchange: {"USDT": capital} for exchange in exchange_ids
        },
        "trades": [],
        "equity_history": [],
        "lifetime": {"scans": 0, "paper_trades": 0}
    }


def migrate_multi_wallet_state(state, capital, execution_exchange, exchange_ids):
    if "wallets" in state:
        for exchange in exchange_ids:
            state["wallets"].setdefault(exchange, {"USDT": float(capital)})
        return state

    wallets = {
        exchange: {"USDT": float(capital)} for exchange in exchange_ids
    }

    executed_count = 0
    for trade in state.get("trades", []):
        status = str(trade.get("status", ""))
        venue = trade.get("paper_venue") or trade.get("exchange")

        if "MULTI_EXCHANGE" in status:
            trade["status"] = "SIGNAL_ONLY_NOT_EXECUTED"
            trade["paper_execution"] = False
            trade["migration_note"] = (
                "Старая версия использовала общий кошелёк; "
                "сделка сохранена как сигнал и исключена из баланса."
            )
            continue

        if status.startswith("SIGNAL_ONLY"):
            continue

        if venue in wallets:
            wallets[venue]["USDT"] += float(trade.get("profit_usdt", 0))
            executed_count += 1

    state["wallets"] = wallets
    state["starting_capital_per_exchange_usdt"] = float(capital)
    state["starting_capital_usdt"] = float(capital) * len(exchange_ids)
    state["execution_exchange"] = execution_exchange
    state["lifetime"] = state.get("lifetime", {})
    state["lifetime"]["paper_trades"] = executed_count
    state["migration_v519"] = {
        "timestamp": stamp(),
        "note": "Пять независимых виртуальных кошельков; старые общие балансы разделены."
    }
    state.pop("wallet", None)
    return state


def make_exchange(exchange_id, cfg):
    cls = getattr(ccxt, exchange_id)
    params = {
        "enableRateLimit": True,
        "timeout": int(cfg.get("request_timeout_ms", 12000)),
        "options": {"defaultType": "spot"}
    }

    # Read-only metadata credentials; never used for order execution.
    if exchange_id in {"binance", "bybit", "okx", "bitget", "kucoin"}:
        stored_keys = read_json(API_KEYS, {})
        credentials = stored_keys.get(exchange_id, {})
        if isinstance(credentials, dict):
            for field in ("apiKey", "secret", "password"):
                value = credentials.get(field)
                if isinstance(value, str) and value.strip():
                    params[field] = value.strip()

    return cls(params)


def load_spot_markets(ex):
    return {
        symbol: market
        for symbol, market in ex.load_markets().items()
        if market.get("active", True)
        and market.get("spot", False)
        and market.get("base")
        and market.get("quote")
        and market.get("type", "spot") == "spot"
    }


def resolve_trading_fee(ex, symbol, cfg, fee_cache, stats, errors):
    """Resolve spot taker fee; private API access requires explicit opt-in."""
    fallback = float(cfg.get("assumed_taker_fee", 0.001))
    ttl = max(0.0, float(cfg.get("trading_fee_cache_ttl_seconds", 3600)))
    key = (ex.id, symbol)
    now = time.monotonic()

    cached = fee_cache.get(key)
    if cached and cached.get("expires_at", 0) > now:
        return dict(cached["result"])

    result = {
        "rate": fallback,
        "source": "CONFIG_FALLBACK",
        "status": "FALLBACK",
        "retrieved_at": stamp(),
        "symbol": symbol,
        "exchange": ex.id,
    }

    allowed = cfg.get("allow_personalized_trading_fee_api", False) is True
    has_credentials = bool(
        getattr(ex, "apiKey", None) and getattr(ex, "secret", None)
    )

    if allowed and has_credentials:
        try:
            if (getattr(ex, "has", {}) or {}).get("fetchTradingFee") is True:
                data = ex.fetch_trading_fee(symbol)
                raw_rate = data.get("taker") if isinstance(data, dict) else None
                rate = float(raw_rate)
                if math.isfinite(rate) and 0 <= rate < 1:
                    result.update({
                        "rate": rate,
                        "source": "PERSONALIZED_CCXT",
                        "status": "VERIFIED",
                        "retrieved_at": stamp(),
                    })
                else:
                    raise ValueError("INVALID_TAKER_FEE")
            else:
                raise NotImplementedError("FETCH_TRADING_FEE_UNAVAILABLE")
        except Exception as err:
            if len(errors) < 200:
                errors.append({
                    "exchange": ex.id,
                    "symbol": symbol,
                    "stage": "trading_fee",
                    "error_type": type(err).__name__,
                })

    if result.get("status") != "VERIFIED":
        stats["trading_fee_fallback_count"] = (
            stats.get("trading_fee_fallback_count", 0) + 1
        )

    fee_cache[key] = {
        "result": dict(result),
        "expires_at": now + ttl,
    }
    stats.setdefault("trading_fee_records", {})[f"{ex.id}:{symbol}"] = dict(result)
    return result


def book_for(ex, symbol, cache, stats, errors, limit=20):
    if symbol in cache:
        return cache[symbol]
    effective_limit = limit
    if ex.id == "kucoin" and effective_limit not in (20, 100):
        effective_limit = 20

    last_error = None
    # Retry transient public-API/network failures once. Do not retry known
    # permission/unsupported-market errors (e.g. tokenized stock endpoints).
    for attempt in range(2):
        try:
            stats["book_attempts"] += 1
            try:
                book = ex.fetch_order_book(symbol, limit=effective_limit)
            except Exception as first_error:
                msg = str(first_error).lower()
                if ex.id == "bitget" and "does not support limit" in msg:
                    book = ex.fetch_order_book(symbol)
                else:
                    raise
            cache[symbol] = book
            stats.setdefault("_book_timestamps", {})[f"{ex.id}:{symbol}"] = {
                "monotonic": time.monotonic(),
                "received_at": stamp()
            }
            stats["book_requests"] += 1
            return book
        except Exception as err:
            last_error = err
            msg = str(err).lower()
            permanent = any(x in msg for x in (
                "whitelisted api key", "permission", "not support", "invalid symbol"
            ))
            if attempt == 0 and not permanent:
                time.sleep(0.35)
                continue
            break

    cache[symbol] = None
    stats["book_errors"] += 1
    key = f"{ex.id}: {str(last_error).split(':')[0][:100]}"
    stats["errors_by_type"][key] = stats["errors_by_type"].get(key, 0) + 1
    if len(errors) < 200:
        errors.append({
            "exchange": ex.id,
            "symbol": symbol,
            "error_type": type(last_error).__name__,
            "error": str(last_error)[:250]
        })
    return None



def value_wallet_in_usdt(ex, wallet, markets, cache, stats, errors,
                        fee=0.001, book_limit=20, max_age=10.0):
    """Conservative spot valuation; never changes wallet balances."""
    total = 0.0
    valued = {}
    unpriced = {}

    for asset, raw_quantity in wallet.items():
        quantity = float(raw_quantity)
        if quantity <= 1e-12:
            continue
        if asset == "USDT":
            valued[asset] = {
                "quantity": quantity,
                "value_usdt": quantity,
                "method": "USDT_PAR"
            }
            total += quantity
            continue

        direct = f"{asset}/USDT"
        inverse = f"USDT/{asset}"
        symbol = direct if direct in markets else (
            inverse if inverse in markets else None
        )
        if symbol is None:
            unpriced[asset] = {
                "quantity": quantity,
                "reason": "NO_DIRECT_USDT_MARKET"
            }
            continue

        received = stats.get("_book_timestamps", {}).get(
            f"{ex.id}:{symbol}", {}
        ).get("monotonic")
        if received is None or time.monotonic() - received > max_age:
            cache.pop(symbol, None)
            stats.get("_book_timestamps", {}).pop(
                f"{ex.id}:{symbol}", None
            )

        book = book_for(ex, symbol, cache, stats, errors, book_limit)
        if not book:
            unpriced[asset] = {
                "quantity": quantity,
                "reason": "ORDER_BOOK_UNAVAILABLE"
            }
            continue

        received = stats.get("_book_timestamps", {}).get(
            f"{ex.id}:{symbol}", {}
        ).get("monotonic")
        if received is None or time.monotonic() - received > max_age:
            unpriced[asset] = {
                "quantity": quantity,
                "reason": "STALE_ORDER_BOOK"
            }
            continue

        try:
            if symbol == direct:
                levels = book.get("bids") or []
                remaining = quantity
                gross = 0.0
                for price, amount in levels:
                    take = min(remaining, float(amount))
                    gross += take * float(price)
                    remaining -= take
                    if remaining <= 1e-12:
                        break
                if remaining > 1e-12:
                    raise ValueError("INSUFFICIENT_BID_DEPTH")
            else:
                levels = book.get("asks") or []
                remaining = quantity
                usdt_bought = 0.0
                for price, amount in levels:
                    available_quote = float(price) * float(amount)
                    spend = min(remaining, available_quote)
                    usdt_bought += spend / float(price)
                    remaining -= spend
                    if remaining <= 1e-12:
                        break
                if remaining > 1e-12:
                    raise ValueError("INSUFFICIENT_ASK_DEPTH")
                gross = usdt_bought

            value = gross * (1.0 - fee)
            valued[asset] = {
                "quantity": quantity,
                "value_usdt": value,
                "symbol": symbol,
                "method": "BID_LIQUIDATION" if symbol == direct
                          else "ASK_REVERSE_CONVERSION"
            }
            total += value
        except Exception as err:
            unpriced[asset] = {
                "quantity": quantity,
                "reason": str(err)[:120]
            }

    return {
        "equity_usdt": total,
        "valued_assets": valued,
        "unpriced_assets": unpriced
    }


def triangle_snapshot_quality(result, stats, max_age_limit, max_skew_limit, now=None):
    now = time.monotonic() if now is None else now
    timestamps = stats.get("_book_timestamps", {})
    received = []

    for leg in result.get("legs", []):
        symbol = leg.get("symbol")
        key = f"{result.get('exchange')}:{symbol}"
        meta = timestamps.get(key)
        if not meta:
            return {
                "eligible": False,
                "status": "TIMESTAMP_MISSING",
                "reason": ["SNAPSHOT_TIMESTAMP_MISSING"],
                "max_age_seconds": None,
                "skew_seconds": None,
                "books": []
            }
        received.append({
            "symbol": symbol,
            "monotonic": float(meta["monotonic"]),
            "received_at": meta.get("received_at")
        })

    if len(received) != 3:
        return {
            "eligible": False,
            "status": "INVALID_BOOK_COUNT",
            "reason": ["EXPECTED_THREE_BOOKS"],
            "max_age_seconds": None,
            "skew_seconds": None,
            "books": received
        }

    times = [item["monotonic"] for item in received]
    ages = [max(0.0, now - value) for value in times]
    max_age = max(ages)
    skew = max(times) - min(times)

    reasons = []
    if max_age > max_age_limit:
        reasons.append("STALE_ORDER_BOOK")
    if skew > max_skew_limit:
        reasons.append("ORDER_BOOK_TIME_SKEW")

    return {
        "eligible": not reasons,
        "status": "FRESH" if not reasons else "REJECTED",
        "reason": reasons or ["OK"],
        "max_age_seconds": round(max_age, 4),
        "skew_seconds": round(skew, 4),
        "max_age_limit_seconds": max_age_limit,
        "max_skew_limit_seconds": max_skew_limit,
        "books": [
            {
                "symbol": item["symbol"],
                "received_at": item["received_at"],
                "age_seconds": round(age, 4)
            }
            for item, age in zip(received, ages)
        ]
    }


def validate_order(exchange, symbol, market, amount, cost):
    """Validate rounded base amount and quote notional against CCXT limits."""
    try:
        amount = float(amount)
        cost = float(cost)
        limits = market.get("limits") or {}
        amount_limits = limits.get("amount") or {}
        cost_limits = limits.get("cost") or {}
        market_limits = limits.get("market") or {}

        min_amount = amount_limits.get("min")
        max_amount = amount_limits.get("max")
        min_cost = cost_limits.get("min")
        max_cost = cost_limits.get("max")
        max_market_amount = market_limits.get("max")

        eps = 1e-10
        if amount <= 0 or cost <= 0:
            return False
        if min_amount is not None and amount + eps < float(min_amount):
            return False
        if max_amount is not None and amount - eps > float(max_amount):
            return False
        if max_market_amount is not None and amount - eps > float(max_market_amount):
            return False
        if min_cost is not None and cost + eps < float(min_cost):
            return False
        if max_cost is not None and cost - eps > float(max_cost):
            return False
        return True
    except Exception:
        return False


def rounded_amount(exchange, symbol, amount):
    """CCXT truncates quantity to the market's configured precision."""
    try:
        value = float(exchange.amount_to_precision(symbol, float(amount)))
        return value if value > 0 else 0.0
    except Exception:
        return 0.0


def consume(book, side, amount, exchange=None, symbol=None, market=None):
    """
    Buy: amount is quote budget; round received base quantity down,
    then recalculate the actual quote cost.
    Sell: amount is base quantity; round it down before consuming bids.
    Returns (output, input_consumed, average_price, levels_used).
    """
    if not book or exchange is None or not symbol or not market:
        return None

    levels = book.get("asks" if side == "buy" else "bids", [])
    amount = float(amount)
    if amount <= 0:
        return None

    clean = []
    for level in levels:
        if not isinstance(level, (list, tuple)) or len(level) < 2:
            continue
        try:
            price, quantity = float(level[0]), float(level[1])
        except (TypeError, ValueError):
            continue
        if price > 0 and quantity > 0:
            clean.append((price, quantity))

    if not clean:
        return None

    if side == "buy":
        # Estimate maximum base quantity affordable with the quote budget.
        remaining_quote = amount
        estimated_base = 0.0
        for price, quantity in clean:
            take_quote = min(remaining_quote, price * quantity)
            estimated_base += take_quote / price
            remaining_quote -= take_quote
            if remaining_quote <= max(1e-12, amount * 1e-10):
                break

        qty = rounded_amount(exchange, symbol, estimated_base)
        if qty <= 0:
            return None

        # Reconsume the rounded base quantity, calculating actual quote cost.
        left = qty
        output = 0.0
        used = 0.0
        levels_used = 0
        for price, quantity in clean:
            take = min(left, quantity)
            output += take
            used += take * price
            left -= take
            levels_used += 1
            if left <= max(1e-12, qty * 1e-10):
                break

        if left > max(1e-10, qty * 1e-8):
            return None
        if used > amount + max(1e-8, amount * 1e-8):
            return None
        if not validate_order(exchange, symbol, market, output, used):
            return None
        avg = used / output if output else 0.0
        return output, used, avg, levels_used

    if side == "sell":
        qty = rounded_amount(exchange, symbol, amount)
        if qty <= 0:
            return None

        left = qty
        output = 0.0
        used = 0.0
        levels_used = 0
        for price, quantity in clean:
            take = min(left, quantity)
            output += take * price
            used += take
            left -= take
            levels_used += 1
            if left <= max(1e-12, qty * 1e-10):
                break

        if left > max(1e-10, qty * 1e-8):
            return None
        if not validate_order(exchange, symbol, market, used, output):
            return None
        avg = output / used if used else 0.0
        return output, used, avg, levels_used

    return None


def convert(exchange, symbol, market, book, asset_in, asset_out, amount, fee):
    if not book:
        return None

    base, quote = market["base"], market["quote"]
    if base == asset_out and quote == asset_in:
        side = "buy"
    elif base == asset_in and quote == asset_out:
        side = "sell"
    else:
        return None

    result = consume(
        book, side, amount,
        exchange=exchange, symbol=symbol, market=market
    )
    if result is None:
        return None

    gross, used, avg, levels = result
    net = gross * (1 - float(fee))
    if net <= 0:
        return None

    requested = float(amount)
    unused = max(0.0, requested - float(used))

    return {
        "output": net,
        "gross_output": gross,
        "input": used,
        "input_requested": requested,
        "unused_input": unused,
        "average_price": avg,
        "levels_used": levels,
        "side": side
    }


def build_triangles(markets, max_first):
    directed = {(m["base"], m["quote"]): (s, m) for s, m in markets.items()}
    first = [(base, pair) for (base, quote), pair in directed.items()
             if quote == "USDT" and base != "USDT"][:max_first]
    found, seen = [], set()
    for asset_a, leg1 in first:
        for (base, quote), leg2 in directed.items():
            if quote == asset_a and base not in (asset_a, "USDT"):
                asset_b = base
            elif base == asset_a and quote not in (asset_a, "USDT"):
                asset_b = quote
            else:
                continue
            leg3 = directed.get((asset_b, "USDT")) or directed.get(("USDT", asset_b))
            if not leg3:
                continue
            symbols = (leg1[0], leg2[0], leg3[0])
            key = (asset_a, asset_b, symbols)
            if len(set(symbols)) == 3 and key not in seen:
                seen.add(key)
                found.append((asset_a, asset_b, leg1, leg2, leg3))
    return found



def evaluate_triangle(ex, cycle, cache, stats, errors, amount, fee, limit, fee_resolver=None):
    # V5.2.1_RESIDUAL_ACCOUNTING + PER-SYMBOL FEE
    asset_a, asset_b, leg1, leg2, leg3 = cycle
    assets = ("USDT", asset_a, asset_b, "USDT")
    value = float(amount)
    legs = []
    residuals = defaultdict(float)
    fee_statuses = []

    for asset_in, asset_out, (symbol, market) in zip(
        assets[:-1], assets[1:], (leg1, leg2, leg3)
    ):
        if fee_resolver is not None:
            fee_info = fee_resolver(ex, symbol)
        else:
            fee_info = {
                "rate": float(fee),
                "source": "LEGACY_ARGUMENT",
                "status": "UNVERIFIED",
                "retrieved_at": None,
                "symbol": symbol,
                "exchange": ex.id,
            }

        leg_fee = float(fee_info["rate"])
        fee_statuses.append(fee_info.get("status") == "VERIFIED")

        book = book_for(ex, symbol, cache, stats, errors, limit)
        result = convert(
            ex, symbol, market, book,
            asset_in, asset_out, value, leg_fee
        )
        if result is None or result["output"] <= 0:
            return None

        unused = float(result["unused_input"])
        residuals[asset_in] += unused

        legs.append({
            "symbol": symbol,
            "from": asset_in,
            "to": asset_out,
            "input_requested": value,
            "input_consumed": result["input"],
            "unused_input": unused,
            "output_after_fee": result["output"],
            "average_price": result["average_price"],
            "levels_used": result["levels_used"],
            "trading_fee_rate": leg_fee,
            "trading_fee_source": fee_info.get("source"),
            "trading_fee_status": fee_info.get("status"),
            "trading_fee_retrieved_at": fee_info.get("retrieved_at"),
        })

        value = result["output"]

    unspent_usdt = residuals.get("USDT", 0.0)
    end_usdt = value + unspent_usdt
    intermediate_dust = {
        asset: quantity
        for asset, quantity in residuals.items()
        if asset != "USDT" and quantity > 1e-12
    }

    profit = end_usdt - float(amount)
    fees_verified = len(fee_statuses) == 3 and all(fee_statuses)

    return {
        "exchange": ex.id,
        "asset_a": asset_a,
        "asset_b": asset_b,
        "start_usdt": float(amount),
        "final_leg_output_usdt": value,
        "unspent_usdt": unspent_usdt,
        "end_usdt": end_usdt,
        "profit_usdt": profit,
        "profit_pct": (end_usdt / float(amount) - 1) * 100,
        "intermediate_dust": intermediate_dust,
        "dust_valuation": "NOT_INCLUDED_IN_REALIZED_PROFIT",
        "legs": legs,
        "fees_verified": fees_verified,
        "fee_verification_status": "VERIFIED" if fees_verified else "FALLBACK_OR_UNVERIFIED",
        "execution_checks": "CCXT_AMOUNT_PRECISION_AND_MARKET_LIMITS_RESIDUALS_TRACKED"
    }


def normalize_network_id(value):
    if value is None:
        return ""
    return "".join(ch for ch in str(value).upper() if ch.isalnum())


def transfer_check(asset_id, buy_id, sell_id, currencies):
    buy_data = currencies.get(buy_id, {}).get(asset_id)
    sell_data = currencies.get(sell_id, {}).get(asset_id)

    if not isinstance(buy_data, dict) or not isinstance(sell_data, dict):
        return "TRANSFER_UNVERIFIED", {
            "reason": "CURRENCY_METADATA_MISSING",
            "networks": []
        }

    buy_networks = buy_data.get("networks")
    sell_networks = sell_data.get("networks")

    if not isinstance(buy_networks, dict) or not isinstance(sell_networks, dict):
        return "TRANSFER_UNVERIFIED", {
            "reason": "NETWORK_METADATA_MISSING",
            "withdraw": buy_data.get("withdraw"),
            "deposit": sell_data.get("deposit"),
            "networks": []
        }

    matches = []

    for buy_key, buy_net in buy_networks.items():
        if not isinstance(buy_net, dict):
            continue

        buy_net_id = normalize_network_id(buy_net.get("id") or buy_key)
        if not buy_net_id:
            continue

        for sell_key, sell_net in sell_networks.items():
            if not isinstance(sell_net, dict):
                continue

            sell_net_id = normalize_network_id(sell_net.get("id") or sell_key)
            if buy_net_id != sell_net_id:
                continue

            buy_limits = buy_net.get("limits")
            sell_limits = sell_net.get("limits")

            if not isinstance(buy_limits, dict):
                buy_limits = {}
            if not isinstance(sell_limits, dict):
                sell_limits = {}

            withdraw_limits = buy_limits.get("withdraw")
            deposit_limits = sell_limits.get("deposit")

            if not isinstance(withdraw_limits, dict):
                withdraw_limits = {}
            if not isinstance(deposit_limits, dict):
                deposit_limits = {}

            matches.append({
                "network_id": buy_net_id,
                "buy_network_key": str(buy_key),
                "sell_network_key": str(sell_key),
                "withdraw": buy_net.get("withdraw"),
                "deposit": sell_net.get("deposit"),
                "withdraw_fee": buy_net.get("fee"),
                "withdraw_min": withdraw_limits.get("min"),
                "deposit_min": deposit_limits.get("min")
            })

    enabled = [
        item for item in matches
        if item["withdraw"] is True and item["deposit"] is True
    ]

    if enabled:
        return "TRANSFER_NETWORK_MATCH_FEE_REVIEW", {
            "reason": "COMMON_NETWORK_ENABLED",
            "networks": enabled
        }

    if matches and all(
        item["withdraw"] is False or item["deposit"] is False
        for item in matches
    ):
        return "TRANSFER_DISABLED", {
            "reason": "COMMON_NETWORK_DISABLED",
            "networks": matches
        }

    return "TRANSFER_UNVERIFIED", {
        "reason": "NO_CONFIRMED_COMMON_ENABLED_NETWORK",
        "networks": matches
    }





def diagnose_transfer_cost(network_rows, asset_qty, sell_book, sell_ex,
                           sell_symbol, sell_market, amount,
                           trading_fee, buffer_pct, buy_quote_cost=None):
    """Model-only transfer estimate; never changes Paper balances."""
    result = {
        "status": "NOT_CALCULATED",
        "fee_deduction_assumption": "FEE_DEDUCTED_FROM_SENT_AMOUNT",
        "model_only": True,
    }

    enabled = [
        row for row in network_rows
        if isinstance(row, dict)
        and row.get("withdraw") is True
        and row.get("deposit") is True
    ]

    if len(enabled) != 1:
        result["status"] = "MULTIPLE_OR_NO_ENABLED_NETWORKS"
        return result

    row = enabled[0]
    try:
        qty = float(asset_qty)
        amount_value = float(amount)
        buy_cost = amount_value if buy_quote_cost is None else float(buy_quote_cost)
        fee_asset = float(row["withdraw_fee"])
        withdraw_min = float(row["withdraw_min"])
        deposit_min = float(row["deposit_min"])
        fee_rate = float(trading_fee)
        buffer = float(buffer_pct)
        values = (qty, amount_value, buy_cost, fee_asset,
                  withdraw_min, deposit_min, fee_rate, buffer)
        if any(
            value != value or abs(value) == float("inf")
            for value in values
        ):
            raise ValueError("NON_FINITE_VALUE")
        if (qty <= 0 or amount_value <= 0 or buy_cost < 0
                or buy_cost > amount_value + max(1e-8, amount_value * 1e-8)
                or fee_asset < 0 or withdraw_min < 0
                or deposit_min < 0 or not 0 <= fee_rate < 1
                or buffer < 0):
            raise ValueError("INVALID_VALUE")
        if qty < withdraw_min:
            result["status"] = "BELOW_WITHDRAW_MINIMUM"
            return result

        received_qty = qty - fee_asset
        result.update({
            "network_id": row.get("network_id"),
            "asset_quantity_before_withdraw_fee": qty,
            "withdraw_fee_asset": fee_asset,
            "estimated_received_quantity": received_qty,
            "withdraw_min": withdraw_min,
            "deposit_min": deposit_min,
        })

        if received_qty <= 0 or received_qty < deposit_min:
            result["status"] = "BELOW_DEPOSIT_MINIMUM"
            return result

        sold = consume(
            sell_book, "sell", received_qty,
            exchange=sell_ex, symbol=sell_symbol,
            market=sell_market
        )
        if sold is None:
            result["status"] = "SELL_DEPTH_OR_MARKET_LIMIT_REJECTED"
            return result

        proceeds = sold[0] * (1 - fee_rate)
        buy_cost = min(buy_cost, amount_value)
        unspent_usdt = max(0.0, amount_value - buy_cost)
        ending_usdt_equivalent = proceeds + unspent_usdt
        net_usdt = ending_usdt_equivalent - amount_value
        gross_pct = (ending_usdt_equivalent / amount_value - 1) * 100
        net_pct_after_buffer = gross_pct - buffer

        result.update({
            "status": "MODEL_ESTIMATE_ONLY",
            "sell_quantity_after_precision": sold[1],
            "sell_vwap": sold[2],
            "sell_levels_used": sold[3],
            "estimated_end_usdt": ending_usdt_equivalent,
            "estimated_sale_proceeds_usdt": proceeds,
            "buy_quote_cost_usdt": buy_cost,
            "unspent_buy_quote_usdt": unspent_usdt,
            "estimated_transfer_fee_usdt": fee_asset * sold[2],
            "estimated_net_usdt": net_usdt,
            "estimated_net_pct": gross_pct,
            "estimated_net_pct_after_buffer": net_pct_after_buffer,
        })
        return result

    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        result["status"] = "TRANSFER_DATA_INVALID"
        result["reason"] = str(exc)
        return result


def diagnose_cross_sell(book, exchange, symbol, market, requested):
    """Independent diagnostics. Does not execute or alter an order."""
    result = {
        "requested_quantity": float(requested),
        "rounded_quantity": 0.0,
        "precision_residual": 0.0,
        "precision_rounding_detected": False,
        "available_bid_depth": 0.0,
        "depth_shortfall": 0.0,
        "depth_fill_ratio_pct": 0.0,
        "estimated_quote_value": 0.0,
        "order_limit_reasons": [],
        "diagnostic_reasons": [],
    }

    try:
        requested = float(requested)
        if requested <= 0:
            result["diagnostic_reasons"].append("INVALID_REQUESTED_AMOUNT")
            return result

        rounded = rounded_amount(exchange, symbol, requested)
        result["rounded_quantity"] = rounded
        result["precision_residual"] = max(0.0, requested - rounded)
        result["precision_retention_pct"] = (
            min(100.0, rounded / requested * 100)
            if requested > 0 else 0.0
        )

        if rounded <= 0:
            result["diagnostic_reasons"].append("PRECISION_ROUNDED_TO_ZERO")
            return result

        if not isinstance(book, dict):
            result["diagnostic_reasons"].append("INVALID_OR_UNAVAILABLE_BOOK")
            return result

        bids = book.get("bids") or []
        clean = []
        for level in bids:
            if not isinstance(level, (list, tuple)) or len(level) < 2:
                continue
            try:
                price, quantity = float(level[0]), float(level[1])
            except (TypeError, ValueError):
                continue
            if price > 0 and quantity > 0:
                clean.append((price, quantity))

        if not clean:
            result["diagnostic_reasons"].append("NO_VALID_BIDS")
            return result

        depth = sum(quantity for _, quantity in clean)
        result["available_bid_depth"] = depth

        remaining = rounded
        filled = 0.0
        quote_value = 0.0

        for price, quantity in clean:
            take = min(remaining, quantity)
            filled += take
            quote_value += take * price
            remaining -= take
            if remaining <= max(1e-12, rounded * 1e-10):
                break

        result["depth_shortfall"] = max(0.0, remaining)
        result["depth_fill_ratio_pct"] = min(
            100.0, filled / rounded * 100
        )
        result["estimated_quote_value"] = quote_value

        eps = max(1e-10, rounded * 1e-8)

        if remaining > eps:
            result["diagnostic_reasons"].append(
                "INSUFFICIENT_ORDER_BOOK_DEPTH"
            )

        limits = market.get("limits") or {}
        amount_limits = limits.get("amount") or {}
        cost_limits = limits.get("cost") or {}
        market_limits = limits.get("market") or {}

        checks = [
            ("MIN_AMOUNT_LIMIT", amount_limits.get("min"),
             filled, "min"),
            ("MAX_AMOUNT_LIMIT", amount_limits.get("max"),
             filled, "max"),
            ("MIN_COST_LIMIT", cost_limits.get("min"),
             quote_value, "min"),
            ("MAX_COST_LIMIT", cost_limits.get("max"),
             quote_value, "max"),
            ("MAX_MARKET_AMOUNT_LIMIT", market_limits.get("max"),
             filled, "max"),
        ]

        for name, bound, value, direction in checks:
            if bound is None:
                continue
            try:
                bound = float(bound)
                if direction == "min" and value + 1e-10 < bound:
                    result["order_limit_reasons"].append(name)
                elif direction == "max" and value - 1e-10 > bound:
                    result["order_limit_reasons"].append(name)
            except (TypeError, ValueError):
                result["diagnostic_reasons"].append(
                    "INVALID_MARKET_LIMIT_METADATA"
                )

        result["diagnostic_reasons"].extend(
            result["order_limit_reasons"]
        )

        result["precision_rounding_detected"] = (
            result["precision_residual"] > max(1e-12, requested * 1e-10)
        )

        return result

    except Exception as exc:
        result["diagnostic_reasons"].append(
            "DIAGNOSTIC_ERROR_" + type(exc).__name__
        )
        return result



# V5.11 EXECUTION QUALITY DIAGNOSTICS
def diagnose_cross_buy(book, exchange, symbol, market, quote_budget):
    """Independent buy-side diagnostics. Never places or changes an order."""
    result = {
        "requested_quote_budget": float(quote_budget),
        "estimated_base_before_precision": 0.0,
        "rounded_quantity": 0.0,
        "precision_residual": 0.0,
        "precision_retention_pct": 0.0,
        "available_ask_depth": 0.0,
        "depth_shortfall": 0.0,
        "depth_fill_ratio_pct": 0.0,
        "estimated_quote_cost": 0.0,
        "order_limit_reasons": [],
        "diagnostic_reasons": [],
    }
    try:
        budget = float(quote_budget)
        if budget <= 0:
            result["diagnostic_reasons"].append("INVALID_QUOTE_BUDGET")
            return result
        if not isinstance(book, dict):
            result["diagnostic_reasons"].append("INVALID_OR_UNAVAILABLE_BOOK")
            return result

        clean = []
        for level in book.get("asks") or []:
            if not isinstance(level, (list, tuple)) or len(level) < 2:
                continue
            try:
                price, qty = float(level[0]), float(level[1])
            except (TypeError, ValueError):
                continue
            if price > 0 and qty > 0:
                clean.append((price, qty))

        if not clean:
            result["diagnostic_reasons"].append("NO_VALID_ASKS")
            return result

        result["available_ask_depth"] = sum(q for _, q in clean)

        remaining_quote = budget
        estimated_base = 0.0
        for price, qty in clean:
            take_quote = min(remaining_quote, price * qty)
            estimated_base += take_quote / price
            remaining_quote -= take_quote
            if remaining_quote <= max(1e-12, budget * 1e-10):
                break

        result["estimated_base_before_precision"] = estimated_base
        rounded = rounded_amount(exchange, symbol, estimated_base)
        result["rounded_quantity"] = rounded
        result["precision_residual"] = max(0.0, estimated_base - rounded)
        result["precision_retention_pct"] = (
            min(100.0, rounded / estimated_base * 100)
            if estimated_base > 0 else 0.0
        )

        if rounded <= 0:
            result["diagnostic_reasons"].append("PRECISION_ROUNDED_TO_ZERO")
            return result

        left = rounded
        filled = 0.0
        cost = 0.0
        for price, qty in clean:
            take = min(left, qty)
            filled += take
            cost += take * price
            left -= take
            if left <= max(1e-12, rounded * 1e-10):
                break

        result["depth_shortfall"] = max(0.0, left)
        result["depth_fill_ratio_pct"] = min(
            100.0, filled / rounded * 100
        ) if rounded > 0 else 0.0
        result["estimated_quote_cost"] = cost

        eps = max(1e-10, rounded * 1e-8)
        full_depth = left <= eps
        if not full_depth:
            result["diagnostic_reasons"].append(
                "INSUFFICIENT_ORDER_BOOK_DEPTH"
            )

        if full_depth:
            limits = market.get("limits") or {}
            amount_limits = limits.get("amount") or {}
            cost_limits = limits.get("cost") or {}
            market_limits = limits.get("market") or {}
            checks = [
                ("MIN_AMOUNT_LIMIT", amount_limits.get("min"), rounded, "min"),
                ("MAX_AMOUNT_LIMIT", amount_limits.get("max"), rounded, "max"),
                ("MAX_MARKET_AMOUNT_LIMIT", market_limits.get("max"), rounded, "max"),
                ("MIN_COST_LIMIT", cost_limits.get("min"), cost, "min"),
                ("MAX_COST_LIMIT", cost_limits.get("max"), cost, "max"),
            ]
            for name, bound, value, direction in checks:
                if bound is None:
                    continue
                try:
                    bound = float(bound)
                    if direction == "min" and value + 1e-10 < bound:
                        result["order_limit_reasons"].append(name)
                    elif direction == "max" and value - 1e-10 > bound:
                        result["order_limit_reasons"].append(name)
                except (TypeError, ValueError):
                    result["diagnostic_reasons"].append(
                        "INVALID_MARKET_LIMIT_METADATA"
                    )

        result["diagnostic_reasons"].extend(
            result["order_limit_reasons"]
        )
        return result
    except Exception as exc:
        result["diagnostic_reasons"].append(
            "DIAGNOSTIC_ERROR_" + type(exc).__name__
        )
        return result


def finalize_cross_quality_v511(attempt):
    """Technical execution diagnostics, never a profitability estimate."""
    buy = attempt.get("buy_diagnostic") or {}
    sell = attempt.get("sell_diagnostic") or {}

    def metric(data, key):
        value = data.get(key)
        if value is None:
            return None
        try:
            return max(0.0, min(100.0, float(value)))
        except (TypeError, ValueError):
            return None

    br = metric(buy, "precision_retention_pct")
    bd = metric(buy, "depth_fill_ratio_pct")
    sr = metric(sell, "precision_retention_pct")
    sd = metric(sell, "depth_fill_ratio_pct")

    buy_cost = attempt.get("actual_buy_quote_cost")
    test_size = attempt.get("test_size_usdt")
    budget_utilization = None
    try:
        if buy_cost is not None and float(test_size) > 0:
            budget_utilization = min(
                100.0, max(0.0, float(buy_cost) / float(test_size) * 100)
            )
    except (TypeError, ValueError):
        pass

    sell_actual_fill = metric(sell, "actual_fill_ratio_pct")

    components = {
        "buy_precision_retention_pct": br,
        "buy_depth_fill_pct": bd,
        "sell_precision_retention_pct": sr,
        "sell_depth_fill_pct": sd,
        "buy_budget_utilization_pct": budget_utilization,
        "sell_actual_fill_ratio_pct": sell_actual_fill,
    }

    buy_result = attempt.get("buy_consume_result", "NOT_RUN")
    sell_result = attempt.get("sell_consume_result", "NOT_RUN")

    if buy_result == "SUCCESS" and sell_result == "SUCCESS":
        completeness = "FULL"
        completeness_pct = 100.0
    elif buy_result == "REJECTED":
        completeness = "BUY_REJECTED"
        completeness_pct = 0.0
    elif sell_result == "REJECTED":
        completeness = "SELL_REJECTED"
        completeness_pct = 0.0
    else:
        completeness = "INCOMPLETE"
        completeness_pct = 0.0

    required_metrics = (br, bd, sr, sd)
    if all(value is not None for value in required_metrics):
        score = sum(required_metrics) / 4.0

        for side in (buy, sell):
            if side.get("diagnostic_reasons"):
                score -= 20.0

        score = max(0.0, min(100.0, score))
        score = round(score, 2)
    else:
        score = None

    attempt["execution_quality_components"] = components
    attempt["execution_quality_score"] = score
    attempt["execution_quality_score_method"] = (
        "Equal 25% weights: buy precision, buy depth, "
        "sell precision, sell depth; diagnostic reason penalty."
    )
    attempt["execution_completeness"] = completeness
    attempt["execution_completeness_pct"] = completeness_pct
    attempt["execution_quality_score_is_profit_estimate"] = False
    attempt["diagnostic_only"] = True
    return attempt


def evaluate_cross(asset, venues, exchanges, caches, stats, errors,
                   amount, fee, limit, buffer_pct, currencies,
                   fee_resolver=None):
    details = []

    for buy_id, (buy_symbol, buy_market) in venues.items():
        for sell_id, (sell_symbol, sell_market) in venues.items():
            if buy_id == sell_id:
                continue

            buy_base_id = buy_market.get("baseId")
            sell_base_id = sell_market.get("baseId")

            identity_ok = (
                buy_market.get("spot") is True
                and sell_market.get("spot") is True
                and buy_market.get("active", True) is not False
                and sell_market.get("active", True) is not False
                and buy_market.get("type", "spot") == "spot"
                and sell_market.get("type", "spot") == "spot"
                and buy_base_id
                and buy_base_id == sell_base_id
                and buy_market.get("quoteId") == "USDT"
                and sell_market.get("quoteId") == "USDT"
            )
            if not identity_ok:
                continue

            transfer_status, transfer_details = transfer_check(
                buy_base_id, buy_id, sell_id, currencies
            )

            buy_ex = exchanges[buy_id]
            sell_ex = exchanges[sell_id]

            if fee_resolver is not None:
                buy_fee_info = fee_resolver(buy_ex, buy_symbol)
                sell_fee_info = fee_resolver(sell_ex, sell_symbol)
            else:
                buy_fee_info = {
                    "rate": float(fee), "source": "LEGACY_ARGUMENT",
                    "status": "UNVERIFIED", "retrieved_at": None
                }
                sell_fee_info = dict(buy_fee_info)

            buy_fee_rate = float(buy_fee_info["rate"])
            sell_fee_rate = float(sell_fee_info["rate"])
            fees_verified = (
                buy_fee_info.get("status") == "VERIFIED"
                and sell_fee_info.get("status") == "VERIFIED"
            )

            buy_book = book_for(
                buy_ex, buy_symbol, caches[buy_id], stats, errors, limit
            )
            sell_book = book_for(
                sell_ex, sell_symbol, caches[sell_id], stats, errors, limit
            )
            if not buy_book or not sell_book:
                continue

            # V5.11: diagnose buy independently before the unchanged consume().
            buy_diag = diagnose_cross_buy(
                buy_book, buy_ex, buy_symbol, buy_market, amount
            )
            quality_attempt = {
                "asset": asset,
                "buy_exchange": buy_id,
                "sell_exchange": sell_id,
                "buy_symbol": buy_symbol,
                "sell_symbol": sell_symbol,
                "test_size_usdt": float(amount),
                "buy_diagnostic": buy_diag,
                "sell_diagnostic": None,
                "buy_consume_result": "NOT_RUN",
                "sell_consume_result": "NOT_RUN",
            }

            bought = consume(
                buy_book, "buy", amount,
                exchange=buy_ex, symbol=buy_symbol, market=buy_market
            )
            if bought is None:
                quality_attempt["buy_consume_result"] = "REJECTED"
                quality_attempt["overall_result"] = "BUY_REJECTED"
                finalize_cross_quality_v511(quality_attempt)
                stats.setdefault("cross_execution_quality_attempts", []).append(
                    quality_attempt
                )
                continue

            quality_attempt["buy_consume_result"] = "SUCCESS"
            quality_attempt["actual_buy_quantity"] = bought[0]
            quality_attempt["actual_buy_quote_cost"] = bought[1]
            asset_qty = bought[0] * (1 - buy_fee_rate)
            sell_diag = diagnose_cross_sell(
                sell_book, sell_ex, sell_symbol, sell_market, asset_qty
            )
            sell_diag.update({
                "asset": asset,
                "buy_exchange": buy_id,
                "sell_exchange": sell_id,
                "buy_symbol": buy_symbol,
                "sell_symbol": sell_symbol,
                "test_size_usdt": float(amount),
            })
            quality_attempt["sell_diagnostic"] = sell_diag

            sold = consume(
                sell_book, "sell", asset_qty,
                exchange=sell_ex, symbol=sell_symbol, market=sell_market
            )

            if sold is None:
                sell_diag["consume_result"] = "REJECTED"
                if not sell_diag["diagnostic_reasons"]:
                    sell_diag["diagnostic_reasons"].append(
                        "CONSUME_REJECTED_UNCLASSIFIED"
                    )
                sell_diag["actual_sold_quantity"] = 0.0
                sell_diag["actual_fill_ratio_pct"] = 0.0
                stats.setdefault("cross_sell_diagnostics", []).append(
                    sell_diag
                )
                quality_attempt["sell_consume_result"] = "REJECTED"
                quality_attempt["overall_result"] = "SELL_REJECTED"
                finalize_cross_quality_v511(quality_attempt)
                stats.setdefault("cross_execution_quality_attempts", []).append(
                    quality_attempt
                )
                continue

            sell_diag["consume_result"] = "SUCCESS"
            sell_diag["actual_sold_quantity"] = sold[1]
            sell_diag["actual_fill_ratio_pct"] = (
                min(100.0, sold[1] / asset_qty * 100)
                if asset_qty > 0 else 0.0
            )
            stats.setdefault("cross_sell_diagnostics", []).append(
                sell_diag
            )
            quality_attempt["sell_consume_result"] = "SUCCESS"
            quality_attempt["actual_sell_quantity"] = sold[1]
            quality_attempt["overall_result"] = "BUY_AND_SELL_ACCEPTED"
            finalize_cross_quality_v511(quality_attempt)
            stats.setdefault("cross_execution_quality_attempts", []).append(
                quality_attempt
            )

            proceeds = sold[0] * (1 - sell_fee_rate)
            buy_quote_cost = float(bought[1])
            if (not math.isfinite(buy_quote_cost)
                    or buy_quote_cost < 0
                    or buy_quote_cost > float(amount) + max(1e-8, float(amount) * 1e-8)):
                continue
            buy_quote_cost = min(buy_quote_cost, float(amount))
            unspent_buy_quote = max(0.0, float(amount) - buy_quote_cost)
            ending_usdt_equivalent = proceeds + unspent_buy_quote
            net_usdt = ending_usdt_equivalent - float(amount)
            gross_pct = (ending_usdt_equivalent / float(amount) - 1) * 100
            net_pct = gross_pct - float(buffer_pct)

            # Independent price-risk flag; transfer status must not hide it.
            price_risk_threshold_pct = 3.0
            price_risk_flag = net_pct > price_risk_threshold_pct + 1e-9

            if net_pct > 10.0 + 1e-9:
                price_risk_level = "EXTREME"
            elif price_risk_flag:
                price_risk_level = "SUSPICIOUS"
            else:
                price_risk_level = "NORMAL"

            # Prefunded scenario: inventory already exists on both exchanges.
            prefunded_net = net_usdt
            prefunded_pct = gross_pct

            # Transfer scenario: fee is reported in asset units.
            # No USDT conversion is fabricated without a reliable reference price.
            network_rows = transfer_details.get("networks", [])
            enabled_networks = [
                row for row in network_rows
                if row.get("withdraw") is True
                and row.get("deposit") is True
            ]

            transfer_fee_asset = None
            transfer_minimums = None
            transfer_adjusted_net = None
            transfer_cost_model = diagnose_transfer_cost(
                network_rows, asset_qty, sell_book, sell_ex,
                sell_symbol, sell_market, amount, sell_fee_rate, buffer_pct,
                buy_quote_cost=bought[1]
            )

            if len(enabled_networks) == 1:
                selected = enabled_networks[0]
                transfer_fee_asset = selected.get("withdraw_fee")
                transfer_minimums = {
                    "withdraw_min": selected.get("withdraw_min"),
                    "deposit_min": selected.get("deposit_min"),
                }

            if transfer_status == "TRANSFER_DISABLED":
                transfer_adjusted_status = "TRANSFER_DISABLED"
            elif transfer_status == "TRANSFER_UNVERIFIED":
                transfer_adjusted_status = "TRANSFER_UNVERIFIED"
            else:
                transfer_adjusted_status = transfer_cost_model.get("status", "NOT_CALCULATED")
                if transfer_adjusted_status == "MODEL_ESTIMATE_ONLY":
                    transfer_adjusted_net = transfer_cost_model.get("estimated_net_usdt")

            if transfer_status == "TRANSFER_DISABLED":
                status = "TRANSFER_DISABLED"
            elif transfer_status == "TRANSFER_UNVERIFIED":
                status = "TRANSFER_UNVERIFIED"
            elif transfer_status == "TRANSFER_NETWORK_MATCH_FEE_REVIEW":
                if net_pct > 3:
                    status = "REVIEW_REQUIRED_SUSPICIOUS_EDGE"
                else:
                    status = "CANDIDATE_ONLY_REQUIRES_PREFUNDED_INVENTORY"
            else:
                status = "TRANSFER_UNVERIFIED"

            # Cross-exchange execution is intentionally disabled.
            # These fields explain why a candidate is not executable.
            execution_blockers = [
                "CROSS_EXCHANGE_EXECUTION_DISABLED_IN_PAPER_MODE"
            ]

            if transfer_status == "TRANSFER_DISABLED":
                execution_blockers.append("TRANSFER_DISABLED")
            elif transfer_status == "TRANSFER_UNVERIFIED":
                execution_blockers.append("TRANSFER_UNVERIFIED")
            elif transfer_adjusted_net is None:
                execution_blockers.append("TRANSFER_COST_NOT_FULLY_CALCULATED")

            if status == "CANDIDATE_ONLY_REQUIRES_PREFUNDED_INVENTORY":
                execution_blockers.append("PREFUNDED_INVENTORY_REQUIRED")

            if price_risk_flag:
                execution_blockers.append("PRICE_RISK_REQUIRES_REVIEW")

            details.append({
                "asset": asset,
                "buy_exchange": buy_id,
                "sell_exchange": sell_id,
                "buy_symbol": buy_symbol,
                "sell_symbol": sell_symbol,
                "buy_market_id": buy_market.get("id"),
                "sell_market_id": sell_market.get("id"),
                "buy_base_id": buy_base_id,
                "sell_base_id": sell_base_id,
                "buy_quote_id": buy_market.get("quoteId"),
                "sell_quote_id": sell_market.get("quoteId"),
                "asset_identity_check": "PASSED",
                "transfer_status": transfer_status,
                "transfer_metadata": transfer_details,
                "test_size_usdt": float(amount),
                "buy_quantity_after_precision_and_fee": asset_qty,
                "buy_trading_fee_rate": buy_fee_rate,
                "buy_trading_fee_source": buy_fee_info.get("source"),
                "buy_trading_fee_status": buy_fee_info.get("status"),
                "buy_trading_fee_retrieved_at": buy_fee_info.get("retrieved_at"),
                "sell_trading_fee_rate": sell_fee_rate,
                "sell_trading_fee_source": sell_fee_info.get("source"),
                "sell_trading_fee_status": sell_fee_info.get("status"),
                "sell_trading_fee_retrieved_at": sell_fee_info.get("retrieved_at"),
                "fees_verified": fees_verified,
                "fee_verification_status": "VERIFIED" if fees_verified else "FALLBACK_OR_UNVERIFIED",
                "sell_quantity_consumed": sold[1],
                "buy_vwap": bought[2],
                "sell_vwap": sold[2],
                "buy_levels_used": bought[3],
                "sell_levels_used": sold[3],
                "estimated_end_usdt_before_buffer": ending_usdt_equivalent,
                "estimated_sale_proceeds_usdt": proceeds,
                "actual_buy_quote_cost_usdt": buy_quote_cost,
                "unspent_buy_quote_usdt": unspent_buy_quote,
                "estimated_net_usdt_before_buffer": net_usdt,
                "estimated_net_pct_after_buffer": net_pct,

                "price_risk_flag": price_risk_flag,
                "price_risk_level": price_risk_level,
                "price_risk_threshold_pct": price_risk_threshold_pct,
                "execution_eligibility": "NOT_EXECUTABLE",
                "execution_blockers": execution_blockers,

                "prefunded_net_usdt": prefunded_net,
                "prefunded_net_pct": prefunded_pct,
                "prefunded_net_pct_after_buffer": net_pct,
                "transfer_fee_asset": transfer_fee_asset,
                "transfer_fee_usdt_estimate": transfer_cost_model.get("estimated_transfer_fee_usdt"),
                "transfer_minimums": transfer_minimums,
                "transfer_adjusted_net_usdt": transfer_adjusted_net,
                "transfer_adjusted_status": transfer_adjusted_status,
                "transfer_model_net_pct_after_buffer": transfer_cost_model.get("estimated_net_pct_after_buffer") if transfer_adjusted_status == "MODEL_ESTIMATE_ONLY" else None,
                "transfer_cost_model": transfer_cost_model,

                "status": status,
                "warning": (
                    "Snapshot estimate only. Prefunded result assumes "
                    "inventory already exists on both exchanges. Unspent "
                    "buy quote remains on the buy exchange and is included "
                    "in aggregate estimated capital, not treated as transferred. "
                    "Buy fees are modeled as reducing received base quantity; "
                    "sell fees reduce quote proceeds. Transfer fees are modeled "
                    "as deducted from sent asset quantity; their USDT valuation "
                    "is informational and is not deducted again. Actual account "
                    "permissions, network availability, minimums, rebalancing, "
                    "synchronized books and execution are not verified."
                )
            })


    # V5.8 CROSS SIGNAL QUALITY AUDIT
    for item in details:
        bought_qty = float(
            item.get("buy_quantity_after_precision_and_fee") or 0
        )
        sold_qty = float(item.get("sell_quantity_consumed") or 0)

        dust = max(0.0, bought_qty - sold_qty)
        dust_pct = dust / bought_qty * 100 if bought_qty > 0 else 0.0

        item["sell_dust_amount"] = dust
        item["sell_dust_pct"] = dust_pct
        item["sell_dust_ratio"] = (
            dust / bought_qty if bought_qty > 0 else 0.0
        )
        item["sell_fill_ratio_pct"] = (
            min(100.0, sold_qty / bought_qty * 100)
            if bought_qty > 0 else 0.0
        )

        # Estimate residual value only from the sell-side best bid.
        # This is indicative, not executable or realized profit.
        sell_book = caches.get(item.get("sell_exchange"), {}).get(
            item.get("sell_symbol")
        ) if isinstance(caches, dict) else None

        dust_value = None
        if dust > 0 and isinstance(sell_book, dict):
            bids = sell_book.get("bids") or []
            if bids:
                try:
                    best_bid = float(bids[0][0])
                    if best_bid > 0:
                        dust_value = dust * best_bid
                except (TypeError, ValueError, IndexError):
                    dust_value = None

        item["sell_dust_valuation_usdt"] = dust_value
        item["sell_dust_valuation_method"] = (
            "SELL_BOOK_BEST_BID_INDICATIVE"
            if dust_value is not None
            else "UNAVAILABLE"
        )
        item["sell_dust_in_realized_profit"] = False

        item["asset_identity_check"] = "ID_MATCH_ONLY"
        item["asset_contract_verified"] = False
        item["asset_identity_confidence"] = "CONTRACT_NOT_VERIFIED"

        metadata = item.get("transfer_metadata")
        if isinstance(metadata, dict):
            metadata["network_match_confidence"] = (
                "LABEL_MATCH_ONLY_NOT_PROOF"
                if metadata.get("networks")
                else "NO_CONFIRMED_NETWORK_MATCH"
            )

        reasons = []
        limitations = [
            "CROSS_EXCHANGE_EXECUTION_DISABLED_IN_PAPER_MODE",
            "TOKEN_CONTRACT_NOT_VERIFIED",
            "TRANSFER_COST_NOT_FULLY_CALCULATED",
            "ORDER_BOOK_SNAPSHOT_ONLY",
            "PREFUNDED_INVENTORY_AND_REBALANCING_NOT_VERIFIED",
        ]

        transfer = item.get("transfer_status")
        transfer_adjusted = item.get("transfer_adjusted_status")

        if transfer == "TRANSFER_DISABLED":
            classification = "REJECT"
            reasons.append("TRANSFER_DISABLED")

        else:
            classification = "WATCH"

            if transfer == "TRANSFER_UNVERIFIED":
                classification = "REVIEW"
                reasons.append("TRANSFER_NOT_VERIFIED")
            elif transfer != "TRANSFER_NETWORK_MATCH_FEE_REVIEW":
                classification = "REVIEW"
                reasons.append("TRANSFER_STATUS_NOT_CONFIRMED")

            if item.get("fees_verified") is not True:
                classification = "REVIEW"
                reasons.append("TRADING_FEE_NOT_VERIFIED")

            if item.get("price_risk_flag"):
                classification = "REVIEW"
                reasons.append("PRICE_ANOMALY_REQUIRES_REVIEW")

            if transfer_adjusted == "MULTIPLE_NETWORKS_REVIEW_REQUIRED":
                classification = "REVIEW"
                reasons.append("MULTIPLE_NETWORKS_REQUIRE_REVIEW")

            if dust_pct > 0.01:
                classification = "REVIEW"
                reasons.append("SELL_DUST_OVER_0_01_PERCENT")

        item["signal_classification"] = classification
        item["classification_reasons"] = reasons
        item["execution_limitations"] = limitations
        item["liquidity_assessment"] = "ORDER_BOOK_SNAPSHOT_ONLY"
        item["signal_is_executable"] = False

    return details



def run(cfg, state):
    ids = cfg["exchanges"]
    fee = float(cfg.get("assumed_taker_fee", 0.001))
    sizes = [float(x) for x in cfg.get("test_sizes_usdt", [10, 20, 50, 100])]
    min_profit = float(cfg.get("min_paper_profit_usdt", 0.01))
    min_pct = float(cfg.get("min_display_profit_pct", -1.0))
    max_first = int(cfg.get("max_usdt_markets_per_exchange", 100))
    book_limit = int(cfg.get("order_book_limit", 20))
    max_book_age = float(cfg.get("max_order_book_age_seconds", 10.0))
    max_book_skew = float(cfg.get("max_order_book_skew_seconds", 3.0))
    if max_book_age <= 0 or max_book_skew < 0:
        raise ValueError("Некорректные пороги свежести стаканов")
    buffer_pct = float(cfg.get("cross_exchange_slippage_buffer_pct", 0.15))
    execution_exchange = cfg.get("paper_execution_exchange", "binance")

    stats = {
        "book_attempts": 0,
        "book_requests": 0,
        "book_errors": 0,
        "errors_by_type": {},
        "markets_loaded": {},
        "triangles_checked": 0,
        "triangle_evaluations": 0,
        "triangle_valid_depth": 0,
        "triangle_candidates": 0,
        "triangle_profitable": 0,
        "cross_candidates": 0,
        "paper_trades_this_scan": 0,
        "rejected_insufficient_depth": 0,
        "trading_fee_records": {},
        "trading_fee_fallback_count": 0
    }
    errors = []
    fee_cache = {}
    # V5.3 TRANSFER FILTER
    exchanges, markets, caches, currencies = {}, {}, {}, {}
    try:
        for exchange_id in ids:
            try:
                ex = make_exchange(exchange_id, cfg)
                exchanges[exchange_id] = ex
                markets[exchange_id] = load_spot_markets(ex)
                try:
                    currencies[exchange_id] = ex.fetch_currencies()
                    print(f"[CURRENCIES] {exchange_id}: {len(currencies[exchange_id])} валют", flush=True)
                except Exception as currency_error:
                    currencies[exchange_id] = {}
                    errors.append({
                        "exchange": exchange_id,
                        "stage": "currency_metadata",
                        "error": str(currency_error)[:250]
                    })
                    print(f"[CURRENCIES] {exchange_id}: статус переводов неизвестен", flush=True)
                caches[exchange_id] = {}
                stats["markets_loaded"][exchange_id] = len(markets[exchange_id])
                print(f"[OK] {exchange_id}: {len(markets[exchange_id])} активных spot-пар", flush=True)
            except Exception as err:
                stats["errors_by_type"][f"{exchange_id}:market_load"] = str(err)[:200]
                print(f"[ERROR] {exchange_id}: {err}", flush=True)

        if not exchanges:
            raise RuntimeError("Нет доступных бирж")

        fee_resolver = lambda exchange, symbol: resolve_trading_fee(
            exchange, symbol, cfg, fee_cache, stats, errors
        )

        # V5.19: isolated multi-exchange wallets
        triangle_results = []
        execution_candidates_by_exchange = {
            exchange_id: [] for exchange_id in exchanges
        }

        for exchange_id, ex in exchanges.items():
            cycles = build_triangles(markets[exchange_id], max_first)
            print(
                f"[SCAN] {exchange_id}: {len(cycles)} треугольных маршрутов",
                flush=True
            )
            for index, cycle in enumerate(cycles, 1):
                stats["triangles_checked"] += 1
                if index == 1 or index % 25 == 0:
                    print(
                        f"[PROGRESS] {exchange_id}: {index}/{len(cycles)}; "
                        f"стаканов {len(caches[exchange_id])}",
                        flush=True
                    )

                for size in sizes:
                    stats["triangle_evaluations"] += 1
                    result = evaluate_triangle(
                        ex, cycle, caches[exchange_id], stats, errors,
                        size, fee, book_limit,
                        fee_resolver=fee_resolver
                    )
                    if result is None:
                        stats["rejected_insufficient_depth"] += 1
                        continue

                    result["snapshot_validation"] = triangle_snapshot_quality(
                        result, stats, max_book_age, max_book_skew
                    )
                    stats["triangle_valid_depth"] += 1

                    if result["profit_pct"] > 0:
                        if result.get("fees_verified") is True:
                            stats["triangle_profitable"] += 1
                        else:
                            stats["triangle_profitable_unverified_fee"] = (
                                stats.get("triangle_profitable_unverified_fee", 0) + 1
                            )

                    if result["profit_pct"] >= min_pct:
                        triangle_results.append(result)

                    if (
                        result.get("fees_verified") is True
                        and size <= float(state["wallets"].get(exchange_id, {}).get("USDT", 0)) + 1e-9
                    ):
                        execution_candidates_by_exchange[exchange_id].append({
                            "result": result,
                            "cycle": cycle
                        })

        triangle_results.sort(
            key=lambda x: x["profit_pct"], reverse=True
        )
        stats["triangle_candidates"] = len(triangle_results)

        refresh_limit = max(
            1, int(cfg.get("paper_refresh_max_routes", 20))
        )

        freshness_checked = 0
        freshness_rejected = 0
        freshness_reasons = {}
        refresh_successes = 0
        refresh_failures = 0
        fresh_evaluations = 0
        fresh_candidates = []
        fresh_profit_diagnostics = []
        exchange_freshness = {}

        for exchange_id, execution_candidates in execution_candidates_by_exchange.items():
            route_candidates = {}

            for item in execution_candidates:
                old_result = item["result"]
                cycle = item["cycle"]
                route_key = (
                    cycle[0], cycle[1],
                    cycle[2][0], cycle[3][0], cycle[4][0]
                )
                current = route_candidates.get(route_key)

                if (
                    current is None
                    or old_result["profit_usdt"] > current["result"]["profit_usdt"]
                ):
                    route_candidates[route_key] = item

            shortlisted = sorted(
                route_candidates.values(),
                key=lambda item: item["result"]["profit_usdt"],
                reverse=True
            )[:refresh_limit]

            ex_checked = 0
            ex_rejected = 0
            ex_refresh_successes = 0
            ex_refresh_failures = 0
            ex_fresh_evaluations = 0
            ex_reasons = {}
            ex_diagnostics = []

            print(
                f"[V5.19] {exchange_id}: маршрутов "
                f"{len(route_candidates)}, на свежую проверку "
                f"{len(shortlisted)}",
                flush=True
            )

            for item in shortlisted:
                cycle = item["cycle"]
                symbols = [leg[0] for leg in cycle[2:]]

                for symbol in symbols:
                    caches[exchange_id].pop(symbol, None)
                    stats.get("_book_timestamps", {}).pop(
                        f"{exchange_id}:{symbol}", None
                    )

                refresh_ok = True
                for symbol in symbols:
                    book = book_for(
                        exchanges[exchange_id],
                        symbol,
                        caches[exchange_id],
                        stats,
                        errors,
                        book_limit
                    )
                    if not book:
                        refresh_ok = False
                        break

                if not refresh_ok:
                    refresh_failures += 1
                    ex_refresh_failures += 1
                    freshness_rejected += 1
                    ex_rejected += 1
                    reason = "BOOK_REFRESH_FAILED"
                    freshness_reasons[reason] = (
                        freshness_reasons.get(reason, 0) + 1
                    )
                    ex_reasons[reason] = ex_reasons.get(reason, 0) + 1
                    continue

                refresh_successes += 1
                ex_refresh_successes += 1

                for size in sizes:
                    if size > float(state["wallets"].get(exchange_id, {}).get("USDT", 0)) + 1e-9:
                        continue

                    result = evaluate_triangle(
                        exchanges[exchange_id],
                        cycle,
                        caches[exchange_id],
                        stats,
                        errors,
                        size,
                        fee,
                        book_limit,
                        fee_resolver=fee_resolver
                    )
                    if result is None:
                        continue

                    fresh_evaluations += 1
                    ex_fresh_evaluations += 1

                    check = triangle_snapshot_quality(
                        result, stats, max_book_age, max_book_skew
                    )
                    result["snapshot_validation"] = check
                    ex_checked += 1
                    freshness_checked += 1

                    if not check["eligible"]:
                        ex_rejected += 1
                        freshness_rejected += 1
                        for reason in check.get("reason", []):
                            freshness_reasons[reason] = (
                                freshness_reasons.get(reason, 0) + 1
                            )
                            ex_reasons[reason] = (
                                ex_reasons.get(reason, 0) + 1
                            )
                        continue

                    diagnostic = {
                        "exchange": exchange_id,
                        "asset_a": result.get("asset_a"),
                        "asset_b": result.get("asset_b"),
                        "start_usdt": result.get("start_usdt"),
                        "profit_usdt": result.get("profit_usdt"),
                        "profit_pct": result.get("profit_pct")
                    }
                    fresh_profit_diagnostics.append(diagnostic)
                    ex_diagnostics.append(diagnostic)

                    if (
                        result["profit_usdt"] >= min_profit
                        and result["profit_usdt"] > 0
                        and result.get("fees_verified") is True
                    ):
                        result["paper_venue"] = exchange_id
                        fresh_candidates.append(result)

            ex_profits = [
                float(x["profit_usdt"]) for x in ex_diagnostics
            ]
            ex_qualifying = sum(x >= min_profit for x in ex_profits)

            if ex_profits:
                ex_profit_summary = {
                    "count": len(ex_profits),
                    "min_profit_usdt": min(ex_profits),
                    "max_profit_usdt": max(ex_profits),
                    "average_profit_usdt": sum(ex_profits) / len(ex_profits),
                    "positive_results": sum(x > 0 for x in ex_profits),
                    "results_at_or_above_min_profit": ex_qualifying,
                    "below_min_profit": len(ex_profits) - ex_qualifying,
                    "results": ex_diagnostics
                }
            else:
                ex_profit_summary = {
                    "count": 0,
                    "min_profit_usdt": None,
                    "max_profit_usdt": None,
                    "average_profit_usdt": None,
                    "positive_results": 0,
                    "results_at_or_above_min_profit": 0,
                    "below_min_profit": 0,
                    "results": []
                }

            exchange_freshness[exchange_id] = {
                "initial_candidates": len(execution_candidates),
                "available_unique_routes": len(route_candidates),
                "shortlist_limit": refresh_limit,
                "routes_shortlisted": len(shortlisted),
                "routes_not_shortlisted": max(
                    0, len(route_candidates) - len(shortlisted)
                ),
                "refresh_attempts": len(shortlisted),
                "refresh_successes": ex_refresh_successes,
                "refresh_failures": ex_refresh_failures,
                "fresh_evaluations": ex_fresh_evaluations,
                "candidates_checked": ex_checked,
                "candidates_rejected": ex_rejected,
                "rejection_reasons": ex_reasons,
                "fresh_profit_diagnostics": ex_profit_summary
            }

        fresh_profits = [
            float(x["profit_usdt"]) for x in fresh_profit_diagnostics
        ]
        positive_count = sum(x > 0 for x in fresh_profits)
        qualifying_count = sum(x >= min_profit for x in fresh_profits)

        if fresh_profits:
            fresh_profit_summary = {
                "count": len(fresh_profits),
                "min_profit_usdt": min(fresh_profits),
                "max_profit_usdt": max(fresh_profits),
                "average_profit_usdt": sum(fresh_profits) / len(fresh_profits),
                "positive_results": positive_count,
                "results_at_or_above_min_profit": qualifying_count,
                "below_min_profit": len(fresh_profits) - qualifying_count,
                "results": fresh_profit_diagnostics
            }
        else:
            fresh_profit_summary = {
                "count": 0,
                "min_profit_usdt": None,
                "max_profit_usdt": None,
                "average_profit_usdt": None,
                "positive_results": 0,
                "results_at_or_above_min_profit": 0,
                "below_min_profit": 0,
                "results": []
            }

        if fresh_candidates:
            no_trade_reason = None
        elif not fresh_profit_diagnostics:
            no_trade_reason = "NO_FRESH_VALID_EVALUATIONS"
        elif qualifying_count == 0:
            no_trade_reason = "NO_FRESH_PROFIT_ABOVE_MINIMUM"
        else:
            no_trade_reason = "NO_EXECUTABLE_FRESH_CANDIDATE"

        paper_trades = []
        candidates_by_venue = {}
        for candidate in fresh_candidates:
            venue = candidate.get("paper_venue")
            if venue:
                candidates_by_venue.setdefault(venue, []).append(candidate)

        for venue, venue_candidates in candidates_by_venue.items():
            venue_wallet = state["wallets"].get(venue, {}).get("USDT", 0)
            eligible = [
                item for item in venue_candidates
                if float(item.get("start_usdt", 0)) <= float(venue_wallet) + 1e-9
            ]
            if not eligible:
                continue

            best = max(eligible, key=lambda item: item["profit_usdt"])
            wallet = state["wallets"][venue]
            wallet["USDT"] += float(best["profit_usdt"])

            # Preserve intermediate-asset residuals in this venue wallet.
            for asset, quantity in best.get("intermediate_dust", {}).items():
                wallet[asset] = float(wallet.get(asset, 0.0)) + float(quantity)

            trade = dict(best)
            trade.update({
                "timestamp": stamp(),
                "exchange": venue,
                "paper_venue": venue,
                "status": "PAPER_SIMULATED_FRESH_REVALIDATION_ISOLATED_WALLET",
                "paper_execution": True,
                "warning": "Только Paper Trading. Изменён только виртуальный баланс этой биржи."
            })
            state["trades"].append(trade)
            paper_trades.append(trade)
            state["lifetime"]["paper_trades"] += 1

        paper_trade = paper_trades[0] if paper_trades else None
        stats["paper_trades_this_scan"] = len(paper_trades)

        total_initial = sum(
            len(items)
            for items in execution_candidates_by_exchange.values()
        )
        total_routes = sum(
            item["available_unique_routes"]
            for item in exchange_freshness.values()
        )
        total_shortlisted = sum(
            item["routes_shortlisted"]
            for item in exchange_freshness.values()
        )

        stats["snapshot_freshness"] = {
            "version": "V5.19",
            "shortlist_limit_per_exchange": refresh_limit,
            "exchanges_checked": list(execution_candidates_by_exchange.keys()),
            "initial_candidates": total_initial,
            "available_unique_routes": total_routes,
            "distinct_routes_shortlisted": total_shortlisted,
            "routes_not_shortlisted": max(0, total_routes - total_shortlisted),
            "max_age_limit_seconds": max_book_age,
            "max_skew_limit_seconds": max_book_skew,
            "refresh_attempts": total_shortlisted,
            "refresh_successes": refresh_successes,
            "refresh_failures": refresh_failures,
            "fresh_evaluations": fresh_evaluations,
            "candidates_checked": freshness_checked,
            "candidates_rejected": freshness_rejected,
            "rejection_reasons": freshness_reasons,
            "profit_recalculated": True,
            "fresh_profit_diagnostics": fresh_profit_summary,
            "by_exchange": exchange_freshness,
            "selected_paper_exchange": (
                paper_trade.get("paper_venue") if paper_trade else None
            ),
            "no_trade_reason": no_trade_reason,
            "paper_execution_requires_fresh_books": True,
            "shared_virtual_wallet_warning": False
        }

        assets = defaultdict(dict)
        for exchange_id, venue_markets in markets.items():
            for symbol, market in venue_markets.items():
                base_id = market.get("baseId")
                if (
                    market.get("spot") is True
                    and market.get("active", True) is not False
                    and market.get("type", "spot") == "spot"
                    and market.get("quoteId") == "USDT"
                    and base_id
                ):
                    assets[base_id][exchange_id] = (symbol, market)
        shared = [asset for asset, venues in assets.items() if len(venues) > 1]
        cross_results = []
        for index, asset in enumerate(shared, 1):
            for size in sizes:
                candidates = evaluate_cross(
                    asset, assets[asset], exchanges, caches, stats, errors,
                    size, fee, book_limit, buffer_pct, currencies,
                    fee_resolver=fee_resolver
                )
                cross_results.extend(candidates)
            if index % 20 == 0:
                print(f"[CROSS-PROGRESS] {index}/{len(shared)} активов", flush=True)
        cross_results.sort(key=lambda x: x["estimated_net_pct_after_buffer"], reverse=True)
        stats["cross_candidates"] = len(cross_results)
        stats["cross_price_risk_flags"] = sum(
            1 for x in cross_results if x.get("price_risk_flag") is True
        )
        # Backward-compatible counter: now counts price anomalies independently
        # of transfer verification status.
        stats["cross_suspicious_edges"] = stats["cross_price_risk_flags"]

        # V5.7: risk, transfer and exchange/asset diagnostics.
        risk_counts = {
            "NORMAL": 0,
            "SUSPICIOUS": 0,
            "EXTREME": 0
        }
        transfer_status_counts = {}
        exchange_summary = {}
        asset_summary = {}
        signal_summary = {
            "WATCH": 0,
            "REVIEW": 0,
            "REJECT": 0
        }

        for item in cross_results:
            level = item.get("price_risk_level", "NORMAL")
            risk_counts[level] = risk_counts.get(level, 0) + 1

            transfer = item.get("transfer_status", "UNKNOWN")
            transfer_status_counts[transfer] = (
                transfer_status_counts.get(transfer, 0) + 1
            )

            classification = item.get("signal_classification", "REVIEW")
            signal_summary[classification] = (
                signal_summary.get(classification, 0) + 1
            )

            buy_exchange = item.get("buy_exchange", "UNKNOWN")
            sell_exchange = item.get("sell_exchange", "UNKNOWN")

            for exchange_id in {buy_exchange, sell_exchange}:
                row = exchange_summary.setdefault(exchange_id, {
                    "candidate_count": 0,
                    "buy_candidate_count": 0,
                    "sell_candidate_count": 0,
                    "normal": 0,
                    "suspicious": 0,
                    "extreme": 0
                })
                row["candidate_count"] += 1
                row[level.lower()] = row.get(level.lower(), 0) + 1

            buy_row = exchange_summary[buy_exchange]
            buy_row["buy_candidate_count"] += 1

            sell_row = exchange_summary[sell_exchange]
            sell_row["sell_candidate_count"] += 1

            asset_id = item.get("asset", "UNKNOWN")
            row = asset_summary.setdefault(asset_id, {
                "candidate_count": 0,
                "normal": 0,
                "suspicious": 0,
                "extreme": 0
            })
            row["candidate_count"] += 1
            row[level.lower()] = row.get(level.lower(), 0) + 1

        stats["cross_risk_levels"] = risk_counts
        stats["cross_transfer_statuses"] = transfer_status_counts
        stats["cross_exchange_summary"] = exchange_summary
        stats["cross_asset_summary"] = asset_summary
        stats["cross_signal_summary"] = signal_summary
        stats["cross_not_executable"] = len(cross_results)

        # V5.10: independent sell-attempt diagnostics.
        cross_sell_diagnostics = stats.pop("cross_sell_diagnostics", [])
        diagnostic_reasons = {}
        diagnostic_outcomes = {"SUCCESS": 0, "REJECTED": 0}
        for diagnostic in cross_sell_diagnostics:
            outcome = diagnostic.get("consume_result", "UNKNOWN")
            diagnostic_outcomes[outcome] = (
                diagnostic_outcomes.get(outcome, 0) + 1
            )
            for reason in diagnostic.get("diagnostic_reasons", []):
                diagnostic_reasons[reason] = (
                    diagnostic_reasons.get(reason, 0) + 1
                )

        stats["cross_sell_diagnostic_summary"] = {
            "attempts": len(cross_sell_diagnostics),
            "outcomes": diagnostic_outcomes,
            "reason_counts": diagnostic_reasons,
        }

        # V5.13A EXECUTION QUALITY AGGREGATION
        cross_quality_attempts = stats.pop(
            "cross_execution_quality_attempts", []
        )
        quality_outcomes = {}
        quality_reasons = {}
        quality_by_exchange = {}
        quality_by_asset = {}
        completeness_counts = {}
        quality_score_sum = 0.0
        quality_score_count = 0
        quality_score_missing = 0

        for attempt in cross_quality_attempts:
            outcome = attempt.get("overall_result", "UNKNOWN")
            quality_outcomes[outcome] = quality_outcomes.get(outcome, 0) + 1

            completeness = attempt.get("execution_completeness", "UNKNOWN")
            completeness_counts[completeness] = (
                completeness_counts.get(completeness, 0) + 1
            )

            score = attempt.get("execution_quality_score")
            try:
                if score is not None:
                    score_value = float(score)
                    quality_score_sum += score_value
                    quality_score_count += 1
                else:
                    quality_score_missing += 1
            except (TypeError, ValueError):
                quality_score_missing += 1

            for side_name in ("buy", "sell"):
                side = attempt.get(side_name + "_diagnostic") or {}
                exchange_id = attempt.get(
                    side_name + "_exchange", "UNKNOWN"
                )
                exrow = quality_by_exchange.setdefault(exchange_id, {
                    "attempts": 0,
                    "precision_residual_by_asset": {},
                    "reason_counts": {}
                })
                exrow["attempts"] += 1

                asset_key = attempt.get("asset", "UNKNOWN")
                residuals = exrow["precision_residual_by_asset"]
                asset_residuals = residuals.setdefault(
                    asset_key, {"buy": 0.0, "sell": 0.0}
                )
                asset_residuals[side_name] += float(
                    side.get("precision_residual") or 0.0
                )

                for reason in side.get("diagnostic_reasons", []):
                    quality_reasons[reason] = (
                        quality_reasons.get(reason, 0) + 1
                    )
                    exrow["reason_counts"][reason] = (
                        exrow["reason_counts"].get(reason, 0) + 1
                    )

            asset_id = attempt.get("asset", "UNKNOWN")
            arow = quality_by_asset.setdefault(asset_id, {
                "attempts": 0, "reason_counts": {}
            })
            arow["attempts"] += 1

            for side_name in ("buy", "sell"):
                side = attempt.get(side_name + "_diagnostic") or {}
                for reason in side.get("diagnostic_reasons", []):
                    arow["reason_counts"][reason] = (
                        arow["reason_counts"].get(reason, 0) + 1
                    )

        stats["cross_execution_quality_summary"] = {
            "attempts": len(cross_quality_attempts),
            "outcomes": quality_outcomes,
            "execution_completeness": completeness_counts,
            "scored_attempts": quality_score_count,
            "unscored_attempts": quality_score_missing,
            "reason_counts": quality_reasons,
            "by_exchange": quality_by_exchange,
            "by_asset": quality_by_asset,
            "average_execution_quality_score": (
                quality_score_sum / quality_score_count
                if quality_score_count else None
            ),
            "score_method": (
                "Equal 25% weights: buy precision retention, "
                "buy depth fill, sell precision retention, "
                "sell depth fill; 20-point penalty per side "
                "with diagnostic reasons."
            ),
            "score_is_profit_estimate": False,
        }

        state["lifetime"]["scans"] += 1

        wallet_valuations = {}
        for venue, wallet in state["wallets"].items():
            if venue in exchanges and venue in markets:
                wallet_valuations[venue] = value_wallet_in_usdt(
                    exchanges[venue], wallet, markets[venue],
                    caches[venue], stats, errors,
                    fee=fee, book_limit=book_limit,
                    max_age=max_book_age
                )
            else:
                wallet_valuations[venue] = {
                    "equity_usdt": float(wallet.get("USDT", 0)),
                    "valued_assets": {},
                    "unpriced_assets": {
                        asset: {
                            "quantity": float(quantity),
                            "reason": "EXCHANGE_UNAVAILABLE"
                        }
                        for asset, quantity in wallet.items()
                        if asset != "USDT" and float(quantity) > 1e-12
                    }
                }

        equity = sum(
            float(item["equity_usdt"])
            for item in wallet_valuations.values()
        )

        state["equity_history"].append({
            "timestamp": stamp(),
            "equity_usdt": equity,
            "wallets": copy.deepcopy(state["wallets"]),
            "wallet_valuations": copy.deepcopy(wallet_valuations)
        })
        os.makedirs(REPORTS, exist_ok=True)
        report_path = os.path.join(REPORTS, "scan_" + datetime.now().strftime("%Y%m%d_%H%M%S") + ".json")
        stats.pop("_book_timestamps", None)
        report = {
            "timestamp": stamp(),
            "paper_mode": True,
            "starting_capital_usdt": state["starting_capital_usdt"],
            "starting_capital_per_exchange_usdt": state["starting_capital_per_exchange_usdt"],
            "wallets": state["wallets"],
            "wallet_valuations": wallet_valuations,
            "equity_usdt": equity,
            "execution_exchange": execution_exchange,
            "triangle_candidates": triangle_results,
            "cross_sell_diagnostics": cross_sell_diagnostics,
            "cross_execution_quality_diagnostics": cross_quality_attempts,
            "cross_execution_quality_summary": stats.get(
                "cross_execution_quality_summary", {}
            ),
            "cross_exchange_candidates": cross_results,
            "paper_trade_this_scan": paper_trade,
            "paper_trades_this_scan": paper_trades,
            "stats_this_scan": stats,
            "lifetime": state["lifetime"],
            "errors": errors
        }
        write_json(report_path, report)
        write_json(STATE, state)

        print("\n=== ИТОГ СКАНИРОВАНИЯ ===", flush=True)
        print(f"Треугольных результатов: {len(triangle_results)}", flush=True)
        print(f"Межбиржевых кандидатов: {len(cross_results)}", flush=True)
        print(
            "Ценовой риск: "
            f"NORMAL={risk_counts['NORMAL']}; "
            f"SUSPICIOUS={risk_counts['SUSPICIOUS']}; "
            f"EXTREME={risk_counts['EXTREME']}",
            flush=True
        )
        print(f"Непригодных для исполнения cross-кандидатов: {stats['cross_not_executable']}", flush=True)
        print(f"Paper-сделок в этом запуске: {stats['paper_trades_this_scan']}", flush=True)
        print(
            f"Общий виртуальный баланс (оценённые активы): "
            f"{equity:.6f} USDT",
            flush=True
        )
        for venue, wallet in state["wallets"].items():
            valuation = wallet_valuations.get(venue, {})
            print(f"  {venue}:", flush=True)

            for asset, quantity in wallet.items():
                item = valuation.get("valued_assets", {}).get(asset)
                if item:
                    print(
                        f"    {asset}: {float(quantity):.10f} "
                        f"(~{float(item['value_usdt']):.6f} USDT)",
                        flush=True
                    )
                elif float(quantity) > 1e-12:
                    reason = valuation.get(
                        "unpriced_assets", {}
                    ).get(asset, {}).get("reason", "NOT_VALUED")
                    print(
                        f"    {asset}: {float(quantity):.10f} "
                        f"(не оценён: {reason})",
                        flush=True
                    )
        print(f"Запросов стаканов: {stats['book_requests']}; ошибок: {stats['book_errors']}", flush=True)
        print(f"Отчёт: {report_path}", flush=True)
        for trade in paper_trades:
            print(
                f"[PAPER] {trade['exchange']}: "
                f"{trade['profit_usdt']:.6f} USDT",
                flush=True
            )
        print("\nЛучшие треугольные результаты:", flush=True)
        for item in triangle_results[:10]:
            print(f"{item['exchange']}: USDT->{item['asset_a']}->{item['asset_b']}->USDT "
                  f"{item['profit_usdt']:.6f} USDT ({item['profit_pct']:.4f}%)", flush=True)
        print("\nЛучшие межбиржевые оценки (не исполняются):", flush=True)
        for item in cross_results[:10]:
            print(f"{item['asset']} {item['buy_exchange']}->{item['sell_exchange']}: "
                  f"{item['estimated_net_pct_after_buffer']:.4f}%", flush=True)
    finally:
        for ex in exchanges.values():
            try:
                ex.close()
            except Exception:
                pass


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--reset", action="store_true", help="Reset virtual wallet to starting capital")
    args = parser.parse_args()
    cfg = read_json(CFG, {})
    if not cfg:
        raise RuntimeError("Не удалось прочитать config.json")
    execution_exchange = cfg.get("paper_execution_exchange", "binance")
    if execution_exchange not in cfg.get("exchanges", []):
        raise RuntimeError("paper_execution_exchange должен присутствовать в exchanges")
    capital = float(cfg.get(
        "starting_capital_per_exchange_usdt",
        cfg.get("starting_capital_usdt", 100)
    ))
    exchange_ids = cfg["exchanges"]

    if args.reset or not os.path.exists(STATE):
        state = new_state(capital, execution_exchange, exchange_ids)
    else:
        state = read_json(
            STATE,
            new_state(capital, execution_exchange, exchange_ids)
        )
        state = migrate_multi_wallet_state(
            state, capital, execution_exchange, exchange_ids
        )

    run(cfg, state)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nОстановлено пользователем.")
    except Exception as exc:
        print("[FATAL]", exc)
        traceback.print_exc()
