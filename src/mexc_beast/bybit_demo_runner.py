"""Continuous Bybit Demo scanner/execution loop.

Trading is disabled unless BOTH explicit CLI confirmation flags are supplied.
The client is pinned to api-demo.bybit.com and attaches exchange-side TP/SL
to every market entry. Local risk state is persisted atomically.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import tempfile
import time
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from mexc_beast.bybit_decision_engine import build_bybit_decision
from mexc_beast.bybit_demo_execution import BybitDemoExecutionClient
from mexc_beast.bybit_demo_risk import DemoRiskConfig
from mexc_beast.bybit_scan import scan_bybit
from mexc_beast.exchange.bybit_public import BybitPublicClient

D = Decimal
DEFAULT_STATE = Path("reports/bybit_demo_risk_state.json")


class DemoRiskLedger:
    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.data = self._load()

    def _load(self):
        today = datetime.now(timezone.utc).date().isoformat()
        if self.path.exists():
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
                peak = D(str(data["peak_equity"]))
                if not peak.is_finite() or peak <= 0:
                    raise ValueError("Invalid peak equity in Demo risk state")
                if data.get("utc_date") == today:
                    start = D(str(data["day_start_equity"]))
                    if not start.is_finite() or start <= 0 or peak < start:
                        raise ValueError("Invalid daily equity baseline in Demo risk state")
                    return {"utc_date": today, "day_start_equity": str(start),
                            "peak_equity": str(peak)}
                return {"utc_date": today, "day_start_equity": None,
                        "peak_equity": str(peak)}
            except (OSError, ValueError, TypeError, KeyError) as exc:
                raise ValueError("Demo risk state is corrupt; refusing trading") from exc
        return {"utc_date": today, "day_start_equity": None, "peak_equity": None}

    def update(self, equity: Decimal) -> tuple[Decimal, Decimal]:
        if not equity.is_finite() or equity <= 0:
            raise ValueError("Invalid Demo equity; refusing execution")
        start = D(self.data["day_start_equity"]) if self.data["day_start_equity"] else equity
        peak = max(D(self.data["peak_equity"]), equity) if self.data["peak_equity"] else equity
        self.data.update(day_start_equity=str(start), peak_equity=str(peak))
        payload = json.dumps(self.data, sort_keys=True)
        fd, temp_name = tempfile.mkstemp(prefix=self.path.name + ".", dir=str(self.path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp_name, self.path)
        finally:
            if os.path.exists(temp_name):
                os.unlink(temp_name)
        daily_loss = max(D("0"), (start - equity) / start * D("100"))
        drawdown = max(D("0"), (peak - equity) / peak * D("100"))
        return daily_loss, drawdown


def run_cycle(public: BybitPublicClient, private: BybitDemoExecutionClient,
              ledger: DemoRiskLedger, *, enable_orders: bool) -> int:
    instruments = {item.symbol: item for item in public.get_instruments()}
    rows = scan_bybit(public, limit=20)
    wallet = private.get_wallet_balance()
    positions = private.get_positions()
    open_orders = private.get_open_orders()
    daily_loss, drawdown = ledger.update(wallet["equity"])
    config = DemoRiskConfig(max_leverage=100)
    print(f"Equity={wallet['equity']} USDT available={wallet['available_balance']} "
          f"positions={len(positions)} daily_loss={daily_loss:.3f}% drawdown={drawdown:.3f}%")

    if daily_loss >= config.max_daily_loss_pct or drawdown >= config.max_drawdown_pct:
        print("RISK STOP: new entries disabled. Existing positions are left untouched;")
        print("manage them using their exchange-side SL/TP or close them manually.")
        return 0

    # Existing hedge-mode positions are not guessed around: require one-way mode.
    if any(int(p.get("positionIdx", 0)) != 0 for p in positions):
        print("HEDGE MODE DETECTED: refusing new entries until position mode is set to one-way.")
        return 0

    # Activate a server-side trailing stop after price has moved at least 1R.
    if enable_orders:
        rows_by_symbol = {row.symbol: row for row in rows}
        for position in positions:
            row = rows_by_symbol.get(str(position.get("symbol", "")))
            if row is None or row.atr_pct is None or D(str(position.get("trailingStop", "0"))) > 0:
                continue
            try:
                entry = D(str(position["avgPrice"]))
                mark = D(str(position["markPrice"]))
                initial_stop = D(str(position["stopLoss"]))
                direction = str(position["side"])
                risk_distance = abs(entry - initial_stop)
                favorable = mark - entry if direction == "Buy" else entry - mark
                if risk_distance > 0 and favorable >= risk_distance:
                    trail = entry * row.atr_pct / D("100")
                    private.set_trailing_stop(
                        symbol=str(position["symbol"]),
                        position_idx=int(position.get("positionIdx", 0)),
                        trailing_distance=trail,
                        active_price=mark,
                    )
                    print(f"TRAILING STOP ACTIVATED {position['symbol']} distance={trail}")
            except (KeyError, ValueError, ArithmeticError):
                print(f"TRAILING STOP SKIPPED {position.get('symbol')}: missing valid position context")

    # Do not create another entry while a prior order for the same contract is
    # still pending. This also makes restarts conservative after an accepted POST.
    active_symbols = {str(p.get("symbol", "")) for p in positions}
    active_symbols.update(str(order.get("symbol", "")) for order in open_orders)
    if open_orders:
        print(f"Pending/open orders={len(open_orders)}; their symbols are blocked.")
    if len(positions) >= config.max_open_positions:
        print("Position limit reached; no new entries this cycle.")
        return 0

    opened = 0
    for row in rows:
        if row.signal is None:
            continue
        instrument = instruments.get(row.symbol)
        if instrument is None or row.symbol in active_symbols:
            continue
        decision = build_bybit_decision(
            row, instrument, equity=wallet["equity"],
            available_balance=wallet["available_balance"],
            open_positions=len(positions) + opened,
            daily_loss_pct=daily_loss, drawdown_pct=drawdown,
            config=config,
        )
        plan = decision.plan
        if not decision.status == "PLAN_READY" or plan is None:
            print(f"SKIP {row.symbol}: {decision.reason}")
            continue
        print(f"PLAN {row.symbol} {plan.direction} score={row.signal.score} "
              f"lev={plan.leverage}x qty={plan.quantity} notional={plan.notional} "
              f"margin={plan.margin_required} risk={plan.risk_usdt} "
              f"SL={plan.stop_loss} TP={plan.take_profit}")
        if not enable_orders:
            continue
        if len(positions) + opened >= config.max_open_positions:
            break
        # The instrument's published leverageFilter is enforced again by the client.
        private.set_leverage(row.symbol, int(plan.leverage), instrument.max_leverage)
        response = private.place_market_entry(
            symbol=row.symbol, side=plan.order_side, quantity=plan.quantity,
            stop_loss=plan.stop_loss, take_profit=plan.take_profit,
            order_link_id="beast-" + hashlib.sha256(
                f"{row.symbol}:{plan.direction}:{int(time.time()) // 300}".encode("utf-8")
            ).hexdigest()[:24],
        )
        opened += 1
        print(f"DEMO ORDER ACCEPTED {row.symbol}: orderId={response.get('orderId', 'accepted')}")
    if not enable_orders:
        print("PLAN-ONLY cycle; no order was submitted.")
    return opened


def main() -> int:
    parser = argparse.ArgumentParser(description="Bybit Demo autonomous scanner and executor")
    parser.add_argument("--enable-demo-orders", action="store_true")
    parser.add_argument("--confirm-demo-only", action="store_true")
    parser.add_argument("--duration-seconds", type=int, default=3600)
    parser.add_argument("--interval-seconds", type=int, default=30)
    parser.add_argument("--state-file", type=Path, default=DEFAULT_STATE)
    args = parser.parse_args()
    if args.duration_seconds < 1 or args.interval_seconds < 5:
        parser.error("duration must be positive and interval must be at least 5 seconds")
    enabled = args.enable_demo_orders and args.confirm_demo_only
    if args.enable_demo_orders != args.confirm_demo_only:
        parser.error("order execution requires BOTH --enable-demo-orders and --confirm-demo-only")
    print("BYBIT DEMO AUTONOMOUS TRADING LOOP")
    print("Endpoint pinned to https://api-demo.bybit.com")
    print("Orders: ENABLED (Demo only)" if enabled else "Orders: DISABLED (plan-only)")
    print("Adaptive leverage: 0x / 10x / 20x / 50x / 100x, capped per contract")
    print("Risk: 0.25% per trade; max 2 positions; daily stop 3%; drawdown stop 5%")
    print("Every entry includes exchange-side MarkPrice SL/TP.")
    public = BybitPublicClient()
    private = BybitDemoExecutionClient.from_env_file()
    ledger = DemoRiskLedger(args.state_file)
    deadline = time.monotonic() + args.duration_seconds
    cycles = 0
    while time.monotonic() < deadline:
        try:
            run_cycle(public, private, ledger, enable_orders=enabled)
        except (OSError, ValueError, RuntimeError) as exc:
            # Fail closed for this cycle; never retry an ambiguous order POST.
            print(f"CYCLE ERROR (no blind order retry): {type(exc).__name__}: {exc}")
        cycles += 1
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(args.interval_seconds, remaining))
    print(f"Stopped cleanly after {cycles} cycles.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
