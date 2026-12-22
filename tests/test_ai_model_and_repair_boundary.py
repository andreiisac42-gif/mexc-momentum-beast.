import unittest
from unittest.mock import patch

from mexc_beast.ai_model import AIModelError, _configuration
from mexc_beast.safe_repair import RepairError, validate_repair_patch


class AIModelConfigTests(unittest.TestCase):
    def test_default_endpoint_is_used_when_optional_url_is_empty(self):
        config = _configuration({
            "BEAST_AI_API_KEY": "test-key",
            "BEAST_AI_MODEL": "test-model",
            "BEAST_AI_BASE_URL": "",
        })
        self.assertEqual(config, ("test-key", "test-model", "https://api.openai.com/v1"))

    def test_model_and_key_are_required(self):
        with self.assertRaises(AIModelError):
            _configuration({"BEAST_AI_API_KEY": "key"})
        with self.assertRaises(AIModelError):
            _configuration({"BEAST_AI_MODEL": "model"})


class RepairExecutionBoundaryTests(unittest.TestCase):
    def test_repair_execution_is_restricted_to_ephemeral_actions(self):
        with patch.dict("os.environ", {"GITHUB_ACTIONS": "false"}):
            with self.assertRaisesRegex(RepairError, "ephemeral GitHub Actions"):
                validate_repair_patch("--- a/src/mexc_beast/a.py\n+++ b/src/mexc_beast/a.py\n")


if __name__ == "__main__":
    unittest.main()
