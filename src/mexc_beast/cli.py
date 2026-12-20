from pathlib import Path
import argparse

from mexc_beast.core.config import load_config


def main() -> int:
    parser = argparse.ArgumentParser(prog="mexc-beast")
    parser.add_argument("command", choices=("status", "config-check"))
    parser.add_argument("--config", default="config/default.toml")
    args = parser.parse_args()
    config = load_config(Path(args.config))
    if args.command == "status":
        print(f"{config.app_name} v0.1.0")
        print(f"Mode: {config.mode}")
        print("Exchange: MEXC Futures")
        print("Live trading: DISABLED")
        print("Stage: foundation / paper-only")
    else:
        print("Configuration OK")
        print(f"Max leverage: {config.max_leverage}")
    return 0
