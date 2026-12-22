import unittest
from decimal import Decimal

from mexc_beast.exchange.mexc.contract_specs import (
    ContractSpecError, MexcContractSpec,
)


class MexcContractSpecTests(unittest.TestCase):
    def setUp(self):
        self.spec = MexcContractSpec(
            "BTC_USDT", Decimal("0.0001"), Decimal("1"), Decimal("1"),
            Decimal("1000000"),
        )

    def test_parses_official_contract_metadata_fields(self):
        spec = MexcContractSpec.from_payload({
            "symbol": "BTC_USDT", "contractSize": "0.0001",
            "minVol": "1", "volUnit": "1", "maxVol": "1000000",
        })
        self.assertEqual(spec.contract_size, Decimal("0.0001"))

    def test_rounds_contract_count_down_to_volume_step(self):
        contracts, base = self.spec.quantity_for_notional(
            Decimal("100.19"), Decimal("100"),
        )
        self.assertEqual(contracts, Decimal("10019"))
        self.assertEqual(base, Decimal("1.0019"))

    def test_rejects_quantity_below_exchange_minimum(self):
        with self.assertRaisesRegex(ContractSpecError, "BELOW_MEXC_MIN"):
            self.spec.quantity_for_notional(Decimal("0.001"), Decimal("100"))

    def test_caps_quantity_to_exchange_maximum(self):
        contracts, base = self.spec.quantity_for_notional(
            Decimal("100000000"), Decimal("100"),
        )
        self.assertEqual(contracts, Decimal("1000000"))
        self.assertEqual(base, Decimal("100"))

    def test_converts_contract_depth_to_usdt_notional(self):
        result = self.spec.depth_to_usdt_notional(
            Decimal("10000"), Decimal("100000"),
        )
        self.assertEqual(result, Decimal("100000"))

    def test_missing_contract_multiplier_fails_closed(self):
        with self.assertRaises(ContractSpecError):
            MexcContractSpec.from_payload({
                "symbol": "BTC_USDT", "minVol": "1", "volUnit": "1",
            })


if __name__ == "__main__":
    unittest.main()
