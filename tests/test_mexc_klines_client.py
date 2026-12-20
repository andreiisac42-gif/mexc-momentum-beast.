import unittest
from unittest.mock import patch

from mexc_beast.exchange.mexc.public_client import MexcPublicClient


class MexcKlineClientTests(unittest.TestCase):
    def setUp(self):
        self.client = MexcPublicClient("https://api.mexc.com")

    def test_kline_request_uses_public_contract_endpoint(self):
        with patch.object(self.client, "_get", return_value={"time": []}) as request:
            self.client.get_klines("BTC_USDT", "Min5", start=600, end=1200)
        request.assert_called_once_with(
            "/api/v1/contract/kline/BTC_USDT?interval=Min5&start=600&end=1200"
        )

    def test_invalid_symbol_is_rejected_before_request(self):
        with patch.object(self.client, "_get") as request:
            with self.assertRaises(ValueError):
                self.client.get_klines("../BTC_USDT")
        request.assert_not_called()

    def test_invalid_time_range_is_rejected(self):
        with self.assertRaises(ValueError):
            self.client.get_klines("BTC_USDT", start=1200, end=600)


if __name__ == "__main__":
    unittest.main()
