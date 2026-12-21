import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mexc_beast.bybit_demo import (
    BybitDemoError,
    BybitDemoReadOnlyClient,
    DEMO_BASE_URL,
    load_private_credentials,
)


class _Response:
    def __init__(self, payload):
        self.payload = json.dumps(payload).encode()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, limit):
        return self.payload


class BybitDemoReadOnlyTests(unittest.TestCase):
    def test_credentials_require_private_permissions(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / ".env"
            path.write_text(
                "BYBIT_DEMO_API_KEY=demo-key\nBYBIT_DEMO_API_SECRET=demo-secret\n"
            )
            path.chmod(0o600)
            self.assertEqual(
                load_private_credentials(path), ("demo-key", "demo-secret")
            )
            path.chmod(0o640)
            with self.assertRaisesRegex(BybitDemoError, "permissions"):
                load_private_credentials(path)

    def test_signed_get_is_pinned_to_demo_host(self):
        client = BybitDemoReadOnlyClient("key", "secret")
        payload = {"retCode": 0, "result": {"readOnly": 1}}
        with patch("mexc_beast.bybit_demo.urlopen", return_value=_Response(payload)) as mocked:
            result = client.query_api_key()
        self.assertEqual(result, {"readOnly": 1})
        request = mocked.call_args.args[0]
        self.assertEqual(request.full_url, DEMO_BASE_URL + "/v5/user/query-api")
        self.assertEqual(request.get_method(), "GET")
        self.assertTrue(request.get_header("X-bapi-sign"))
        self.assertEqual(request.get_header("X-bapi-sign-type"), "2")

    def test_unknown_or_write_endpoint_is_rejected(self):
        client = BybitDemoReadOnlyClient("key", "secret")
        with self.assertRaisesRegex(BybitDemoError, "allowlist"):
            client._get("/v5/order/create", {"category": "linear"})

    def test_exchange_error_is_reported_without_secret(self):
        client = BybitDemoReadOnlyClient("key", "very-secret")
        payload = {"retCode": 10004, "retMsg": "Error sign origin_string[123456demo-key5000]"}
        with patch("mexc_beast.bybit_demo.urlopen", return_value=_Response(payload)):
            with self.assertRaises(BybitDemoError) as caught:
                client.query_api_key()
        self.assertNotIn("very-secret", str(caught.exception))
        self.assertNotIn("demo-key", str(caught.exception))
        self.assertNotIn("origin_string", str(caught.exception))
        self.assertIn("10004", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
