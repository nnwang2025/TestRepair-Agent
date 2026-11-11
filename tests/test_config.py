import math
import os
import unittest
from unittest.mock import patch
from unittest.mock import Mock

from src.agents.planner_agent import PlannerAgent
from src.config import load_settings
from src.llm_client import LLMClient


class ConfigurationTests(unittest.TestCase):
    def test_tool_only_prevents_network_even_with_key_present(self):
        with patch.dict(os.environ, {"TOOL_ONLY": "true", "OPENAI_API_KEY": "not-a-real-key"}):
            client = LLMClient()
            self.assertFalse(client.enabled)
            self.assertIsNone(client._create_client())

    def test_invalid_budget_fails_early(self):
        for value in ("0", "100000", "not-an-int"):
            with patch.dict(os.environ, {"AGENT_MAX_STEPS": value}):
                with self.assertRaises(ValueError):
                    load_settings()

    def test_malformed_planner_confidence_falls_back(self):
        planner = PlannerAgent()
        for confidence in (None, "invalid", math.nan):
            with patch.object(planner.llm, "chat_json", return_value={"task_type": "code_edit", "confidence": confidence}):
                result = planner.plan("增加分页功能")
                self.assertEqual(result["task_type"], "code_edit")
                self.assertEqual(result["planner"], "rule")

    def test_provider_extensions_are_opt_in_and_validated(self):
        with patch.dict(os.environ, {"LLM_ENABLE_THINKING": "auto", "LLM_MAX_OUTPUT_TOKENS": ""}):
            self.assertEqual(LLMClient()._tool_options(), {})
        with patch.dict(os.environ, {"LLM_ENABLE_THINKING": "false", "LLM_MAX_OUTPUT_TOKENS": "512"}):
            self.assertEqual(LLMClient()._tool_options(), {"extra_body": {"enable_thinking": False}, "max_tokens": 512})
        for values in ({"LLM_ENABLE_THINKING": "wrong"}, {"LLM_MAX_OUTPUT_TOKENS": "0"}):
            with patch.dict(os.environ, values), self.assertRaises(ValueError):
                load_settings()

    def test_tool_request_failure_does_not_leak_provider_body(self):
        client = LLMClient()
        sdk = Mock()
        sdk.chat.completions.create.side_effect = RuntimeError("secret-api-key https://host/path?token=secret body")
        with patch.object(client, "_create_client", return_value=sdk), self.assertLogs("src.llm_client", level="WARNING") as logs:
            result = client.chat_with_tools_multi_turn([], [])
        self.assertEqual(result.finish_reason, "error")
        self.assertNotIn("secret", result.error)
        self.assertNotIn("https", str(logs.output))
