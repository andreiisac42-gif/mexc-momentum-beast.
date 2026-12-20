from decimal import Decimal
import json
from pathlib import Path
import argparse
import sys

from mexc_beast import __version__
from mexc_beast.core.config import load_config
from mexc_beast.exchange.mexc.depth_stream import MexcDepthStream, MexcStreamError
from mexc_beast.exchange.mexc.public_client import (
    MexcPublicAPIError,
    MexcPublicClient,
)
from mexc_beast.market.scanner import (
    build_scan_rows,
    filter_scan_rows,
    is_active_usdt_perpetual,
)


def run_market_scan(config, min_turnover: Decimal, max_spread_bps: Decimal, limit: int) -> int:
    client = MexcPublicClient(config.base_url, config.timeout)
    contracts = client.get_contracts()
    tickers = client.get_tickers()
    active_count = sum(1 for item in contracts if is_active_usdt_perpetual(item))
    rows = build_scan_rows(contracts, tickers)
    qualified = filter_scan_rows(rows, min_turnover, max_spread_bps)

    print("MEXC FUTURES PUBLIC MARKET SCAN")
    print(f"Active USDT perpetual contracts: {active_count}")
    print(f"Contracts with valid ticker/book: {len(rows)}")
    print(f"Passed liquidity/spread filters: {len(qualified)}")
    print(f"Filters: turnover >= {min_turnover} USDT; spread <= {max_spread_bps} bps")
    print("Mode: READ-ONLY / PAPER; no orders are sent")
    if not qualified:
        print("No contracts passed the current filters.")
        return 0

    print()
    print(f"{'SYMBOL':<18} {'LAST':>14} {'24H TURNOVER':>16} {'SPREAD BPS':>11} {'FUNDING':>11} {'24H CHANGE':>11}")
    for row in qualified[:limit]:
        print(
            f"{row.symbol:<18} {row.last_price:>14.8g} "
            f"{row.turnover_24h:>16.2f} {row.spread_bps:>11.2f} "
            f"{row.funding_rate * 100:>10.4f}% {row.change_24h * 100:>10.2f}%"
        )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(prog="mexc-beast")
    parser.add_argument(
        "command", choices=("status", "config-check", "market-scan", "ws-soak")
    )
    parser.add_argument("--config", default="config/default.toml")
    parser.add_argument("--min-turnover", type=Decimal, default=Decimal("100000"))
    parser.add_argument("--max-spread-bps", type=Decimal, default=Decimal("30"))
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--symbols", default="BTC_USDT", help="Comma-separated MEXC Futures symbols")
    parser.add_argument("--duration-seconds", type=float, default=60.0)
    parser.add_argument("--max-reconnects", type=int, default=5)
    args = parser.parse_args()

    if args.limit < 1 or args.limit > 100:
        parser.error("--limit must be between 1 and 100")
    if args.duration_seconds <= 0:
        parser.error("--duration-seconds must be positive")
    if args.max_reconnects < 0:
        parser.error("--max-reconnects cannot be negative")

    try:
        config = load_config(Path(args.config))
        if args.command == "status":
            print(f"{config.app_name} v{__version__}")
            print(f"Mode: {config.mode}")
            print("Exchange: MEXC Futures")
            print("Live trading: DISABLED")
            print("Stage: public market data / paper-only")
        elif args.command == "config-check":
            print("Configuration OK")
            print(f"Max leverage: {config.max_leverage}")
        elif args.command == "market-scan":
            return run_market_scan(
                config, args.min_turnover, args.max_spread_bps, args.limit
            )
        else:
            symbols = [item.strip().upper() for item in args.symbols.split(",") if item.strip()]
            stream = MexcDepthStream(
                client=MexcPublicClient(config.base_url, config.timeout),
                symbols=symbols,
                stale_after_ms=int(config.max_age * 1000),
            )
            stats = stream.run(
                duration_seconds=args.duration_seconds,
                max_reconnects=args.max_reconnects,
            )
            print("MEXC FUTURES PUBLIC DEPTH WEBSOCKET SOAK")
            print("Mode: READ-ONLY / PAPER; no orders are sent")
            print(json.dumps(stats.summary(), indent=2))
            return 0 if not stats.errors and all(
                item["synchronized"] and item["fresh"]
                for item in stats.summary()["books"].values()
            ) else 1
    except (MexcPublicAPIError, MexcStreamError, OSError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
