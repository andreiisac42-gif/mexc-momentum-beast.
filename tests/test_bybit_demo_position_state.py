import json
import tempfile
import unittest
from pathlib import Path

from mexc_beast.bybit_demo_runner import load_position_state, persist_position_state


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


if __name__ == "__main__":
    unittest.main()
