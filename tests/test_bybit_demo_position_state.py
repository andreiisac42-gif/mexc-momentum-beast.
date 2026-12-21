import json
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from mexc_beast.bybit_demo_runner import (
    load_pending_entry_state,
    load_position_state,
    persist_pending_entry_state,
    persist_position_state,
    run_cycle,
)


class DemoPositionStateTests(unittest.TestCase):
    def test_round_trip_restores_owned_direction_and_trailing_flag(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "position-state.json"
            owned = {"BTCUSDT": "LONG", "ETHUSDT": "SHORT"}
            armed = {"BTCUSDT"}
            persist_position_state(path, owned, armed)
            self.assertEqual(load_position_state(path), (owned, armed))

    def test_missing_state_starts_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(load_position_state(Path(tmp) / "missing.json"), ({}, set()))

    def test_corrupt_state_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "position-state.json"
            path.write_text("{broken", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "corrupt"):
                load_position_state(path)

    def test_unknown_schema_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "position-state.json"
            path.write_text(json.dumps({"schema_version": 99}), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "corrupt"):
                load_position_state(path)

    def test_trailing_state_cannot_reference_unowned_position(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "position-state.json"
            with self.assertRaisesRegex(ValueError, "unowned"):
                persist_position_state(path, {"BTCUSDT": "LONG"}, {"ETHUSDT"})

    def test_invalid_direction_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "position-state.json"
            with self.assertRaisesRegex(ValueError, "Invalid owned-position"):
                persist_position_state(path, {"BTCUSDT": "SIDEWAYS"}, set())

    def test_pending_entry_state_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "pending.json"
            pending = {"BTCUSDT": {
                "direction": "LONG", "order_link_id": "beast-restart-123",
            }}
            persist_pending_entry_state(path, pending)
            self.assertEqual(load_pending_entry_state(path), pending)

    def test_missing_pending_entry_state_starts_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(load_pending_entry_state(Path(tmp) / "missing.json"), {})

    def test_corrupt_pending_entry_state_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "pending.json"
            path.write_text("{broken", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "corrupt"):
                load_pending_entry_state(path)

    def test_pending_entry_state_rejects_invalid_link(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "pending.json"
            with self.assertRaisesRegex(ValueError, "Invalid pending-entry"):
                persist_pending_entry_state(path, {
                    "BTCUSDT": {"direction": "LONG", "order_link_id": "invalid id"},
                })


    def test_terminal_filled_entry_without_live_position_clears_stale_recovery_state(self):
        class Public:
            def get_instruments(self):
                return []

        class Private:
            def get_wallet_balance(self):
                return {
                    "usdt_equity": Decimal("100"),
                    "usdt_wallet_balance": Decimal("100"),
                    "account_equity_usd": Decimal("100"),
                    "account_wallet_balance_usd": Decimal("100"),
                    "account_available_balance_usd": Decimal("100"),
                    "usdt_unrealised_pnl": Decimal("0"),
                }

            def get_positions(self, symbol=None):
                return []

            def get_open_orders(self):
                return []

            def get_active_protective_orders(self, symbol=None):
                return []

            def get_order_status_by_link_id(self, symbol, order_link_id):
                return {"orderStatus": "Filled", "cumExecQty": "2"}

        class Ledger:
            session_start_equity = Decimal("100")

            def update(self, equity, *, account_equity_usd=None):
                return Decimal("0"), Decimal("0")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            position_path = root / "positions.json"
            pending_path = root / "pending.json"
            owned = {"BTCUSDT": "LONG"}
            pending = {"BTCUSDT": {
                "direction": "LONG", "order_link_id": "beast-restart-123",
            }}
            persist_position_state(position_path, owned, set())
            persist_pending_entry_state(pending_path, pending)

            with patch("mexc_beast.bybit_demo_runner.scan_bybit", return_value=()):
                result = run_cycle(
                    Public(), Private(), Ledger(), enable_orders=True,
                    owned_directions=owned, trailing_armed=set(),
                    position_state_path=position_path,
                    pending_entries=pending,
                    pending_entry_state_path=pending_path,
                )

            self.assertEqual(result, 0)
            self.assertEqual(owned, {})
            self.assertEqual(pending, {})
            self.assertEqual(load_position_state(position_path), ({}, set()))
            self.assertEqual(load_pending_entry_state(pending_path), {})



    def test_nonterminal_partial_fill_without_visible_position_keeps_intent_blocked(self):
        class Public:
            def get_instruments(self):
                return []

        class Private:
            def get_wallet_balance(self):
                return {
                    "usdt_equity": Decimal("100"),
                    "usdt_wallet_balance": Decimal("100"),
                    "account_equity_usd": Decimal("100"),
                    "account_wallet_balance_usd": Decimal("100"),
                    "account_available_balance_usd": Decimal("100"),
                    "usdt_unrealised_pnl": Decimal("0"),
                }

            def get_positions(self, symbol=None):
                return []

            def get_open_orders(self):
                return []

            def get_active_protective_orders(self, symbol=None):
                return []

            def get_order_status_by_link_id(self, symbol, order_link_id):
                return {"orderStatus": "PartiallyFilled", "cumExecQty": "0.5"}

        class Ledger:
            session_start_equity = Decimal("100")

            def update(self, equity, *, account_equity_usd=None):
                return Decimal("0"), Decimal("0")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            position_path = root / "positions.json"
            pending_path = root / "pending.json"
            owned = {}
            pending = {"BTCUSDT": {
                "direction": "SHORT", "order_link_id": "beast-partial-456",
            }}
            persist_position_state(position_path, owned, set())
            persist_pending_entry_state(pending_path, pending)

            with patch("mexc_beast.bybit_demo_runner.scan_bybit", return_value=()):
                result = run_cycle(
                    Public(), Private(), Ledger(), enable_orders=True,
                    owned_directions=owned, trailing_armed=set(),
                    position_state_path=position_path,
                    pending_entries=pending,
                    pending_entry_state_path=pending_path,
                )

            self.assertEqual(result, 0)
            self.assertEqual(owned, {"BTCUSDT": "SHORT"})
            self.assertEqual(pending["BTCUSDT"]["direction"], "SHORT")
            self.assertEqual(load_position_state(position_path), ({"BTCUSDT": "SHORT"}, set()))
            self.assertEqual(load_pending_entry_state(pending_path), pending)



if __name__ == "__main__":
    unittest.main()
