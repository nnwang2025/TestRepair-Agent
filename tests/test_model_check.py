from __future__ import annotations

from contextlib import redirect_stdout
import io
import json
from pathlib import Path
from types import SimpleNamespace as NS
import tempfile
import unittest
from unittest.mock import patch

from scripts.check_model import (classify_error, default_report_path, diagnose,
                                 main as check_main, safe_configuration, sanitize_report)
from scripts import live_agent_smoke


def settings(**overrides):
    values = dict(openai_api_key="test-secret-key", openai_base_url="https://user:secret@example.test/v1?token=private",
                  model_name="test-model", tool_only=False, agent_max_steps=47, agent_max_seconds=220,
                  agent_worker_max_steps=8, agent_max_context_chars=50000, agent_allow_commands=True,
                  agent_python=None)
    values.update(overrides)
    return NS(**values)


def response(message):
    return NS(choices=[NS(message=message)], usage=NS(prompt_tokens=3, completion_tokens=2, total_tokens=5))


class FakeSDK:
    """Respond to actual request data; the receipt is never known before turn two."""
    def __init__(self, mode="valid", error=None):
        self.mode, self.error = mode, error
        self.requests = []
        self.factory_arguments = None
        self.closed = False
        self.chat = NS(completions=NS(create=self.create))

    def factory(self, **kwargs):
        self.factory_arguments = kwargs
        return self

    def close(self):
        self.closed = True

    def create(self, **kwargs):
        # Copy to ensure the script cannot mutate earlier captured request history.
        self.requests.append(json.loads(json.dumps(kwargs)))
        if self.error is not None:
            raise self.error
        if len(self.requests) == 1:
            if self.mode == "no_tool":
                return response(NS(content="I cannot use tools", tool_calls=[]))
            nonce = kwargs["messages"][-1]["content"].rsplit(" ", 1)[-1].rstrip(".")
            args = json.dumps({"nonce": nonce})
            if self.mode == "invalid_json":
                args = "{broken"
            elif self.mode == "extra_argument":
                args = json.dumps({"nonce": nonce, "execute": "arbitrary"})
            call = NS(id="call-test", function=NS(name="echo_nonce", arguments=args))
            return response(NS(content=None, tool_calls=[call]))
        observation = json.loads(kwargs["messages"][-1]["content"])
        answer = observation["echo"] if self.mode == "echo_prompt" else observation["receipt"]
        return response(NS(content=answer, tool_calls=[]))


class ModelCheckTests(unittest.TestCase):
    def test_default_local_inspection_never_constructs_sdk(self):
        def forbidden(**kwargs):
            self.fail("Local configuration inspection must not construct a network client")
        report = diagnose(settings(), sdk_factory=forbidden)
        self.assertEqual(report["status"], "configuration_ready")
        self.assertFalse(report["executed"])
        self.assertEqual(report["steps"], [])
        self.assertEqual(report["configuration"], {"model": "test-model", "endpoint_host": "example.test", "enabled": True})
        self.assertNotIn("test-secret-key", json.dumps(report))
        self.assertNotIn("token=", json.dumps(report))

    def test_two_round_handshake_uses_actual_tool_result_and_no_hidden_options(self):
        sdk = FakeSDK()
        report = diagnose(settings(), execute=True, timeout_seconds=13, sdk_factory=sdk.factory)
        self.assertTrue(report["handshake_passed"])
        self.assertEqual(len(sdk.requests), 2)
        self.assertEqual(sdk.factory_arguments["timeout"], 13)
        self.assertEqual(sdk.factory_arguments["max_retries"], 0)
        self.assertEqual(set(sdk.requests[0]), {"model", "messages", "tools", "tool_choice"})
        self.assertEqual(sdk.requests[0]["tool_choice"], "required")
        self.assertEqual(sdk.requests[1]["tool_choice"], "none")
        self.assertEqual(len(sdk.requests[0]["messages"]), 2)
        second = sdk.requests[1]["messages"]
        self.assertEqual(second[-1]["role"], "tool")
        self.assertEqual(second[-1]["tool_call_id"], second[-2]["tool_calls"][0]["id"])
        observation = json.loads(second[-1]["content"])
        self.assertNotEqual(observation["echo"], observation["receipt"])
        self.assertNotIn(observation["receipt"], json.dumps(sdk.requests[0]))
        self.assertTrue(sdk.closed)
        self.assertEqual(report["steps"][1]["usage"]["total_tokens"], 5)

    def test_echoing_prompt_nonce_cannot_fake_tool_result_consumption(self):
        sdk = FakeSDK("echo_prompt")
        report = diagnose(settings(), execute=True, sdk_factory=sdk.factory)
        self.assertFalse(report["handshake_passed"])
        self.assertEqual(report["error"]["category"], "handshake_failed")

    def test_explicit_compatibility_options_are_passed_to_both_requests(self):
        for thinking in (False, True):
            with self.subTest(thinking=thinking):
                sdk = FakeSDK()
                config = settings(llm_enable_thinking=thinking, llm_max_output_tokens=512)
                report = diagnose(config, execute=True, sdk_factory=sdk.factory)
                self.assertTrue(report["handshake_passed"])
                self.assertEqual(report["configuration"]["enable_thinking"], thinking)
                self.assertEqual(report["configuration"]["max_output_tokens"], 512)
                for request in sdk.requests:
                    self.assertEqual(request["extra_body"], {"enable_thinking": thinking})
                    self.assertEqual(request["max_tokens"], 512)

    def test_explicit_auto_options_remain_omitted(self):
        sdk = FakeSDK()
        config = settings(llm_enable_thinking=None, llm_max_output_tokens=None)
        report = diagnose(config, execute=True, sdk_factory=sdk.factory)
        self.assertTrue(report["handshake_passed"])
        self.assertNotIn("enable_thinking", report["configuration"])
        self.assertNotIn("max_output_tokens", report["configuration"])
        for request in sdk.requests:
            self.assertNotIn("extra_body", request)
            self.assertNotIn("max_tokens", request)

    def test_invalid_or_extra_arguments_are_not_executed(self):
        for mode in ("invalid_json", "extra_argument"):
            with self.subTest(mode=mode):
                sdk = FakeSDK(mode)
                report = diagnose(settings(), execute=True, sdk_factory=sdk.factory)
                self.assertEqual(report["error"]["category"], "schema_error")
                self.assertEqual(len(sdk.requests), 1)

    def test_no_tool_call_is_identified(self):
        sdk = FakeSDK("no_tool")
        report = diagnose(settings(), execute=True, sdk_factory=sdk.factory)
        self.assertEqual(report["error"]["category"], "tools_unsupported")

    def test_failure_categories_never_include_raw_provider_body(self):
        cases = [(TimeoutError("secret test-secret-key"), "timeout"),
                 (ConnectionError("https://user:secret@example.test/v1?token=private"), "connection_error")]
        for status, message, category in [(401, "bad key test-secret-key", "authentication_error"),
                                          (429, "private-quota-diagnostic", "rate_limit"),
                                          (404, "missing", "model_unavailable"),
                                          (400, "tools not supported", "tools_unsupported"),
                                          (422, "invalid schema parameter", "schema_error")]:
            error = RuntimeError(message)
            error.status_code = status
            cases.append((error, category))
        for error, category in cases:
            with self.subTest(category=category):
                sdk = FakeSDK(error=error)
                report = diagnose(settings(), execute=True, sdk_factory=sdk.factory)
                self.assertEqual(report["error"]["category"], category)
                self.assertNotIn(str(error), json.dumps(report))
                self.assertEqual(len(sdk.requests), 1)

    def test_disabled_execution_and_bad_endpoint_never_create_sdk(self):
        for config, category in [(settings(tool_only=True), "local_configuration"),
                                 (settings(openai_api_key=None), "local_configuration"),
                                 (settings(openai_base_url="not-a-url"), "configuration_error")]:
            sdk = FakeSDK()
            report = diagnose(config, execute=True, sdk_factory=sdk.factory)
            self.assertEqual(report["error"]["category"], category)
            self.assertIsNone(sdk.factory_arguments)

    def test_safe_host_excludes_userinfo_query_and_known_secret(self):
        config = settings()
        self.assertEqual(set(safe_configuration(config)), {"model", "endpoint_host", "enabled"})
        safe = sanitize_report({"nested": [config.openai_api_key, config.openai_base_url]}, config)
        self.assertEqual(safe, {"nested": ["[redacted]", "[redacted]"]})

    def test_check_cli_always_saves_configuration_exception(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "diagnostic.json"
            with patch("src.config.load_settings", side_effect=ValueError("test-secret-key")), redirect_stdout(io.StringIO()) as stdout:
                code = check_main(["--output", str(output)])
            report = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(code, 1)
            self.assertEqual(report["error"]["category"], "local_configuration")
            self.assertNotIn("test-secret-key", output.read_text())
            self.assertNotIn("test-secret-key", stdout.getvalue())

    def test_timestamp_default_will_not_replace_old_smoke_report(self):
        first, second = default_report_path("live-smoke"), default_report_path("live-smoke")
        self.assertNotEqual(first.name, "live-smoke.json")
        self.assertNotEqual(first, second)

    def test_live_script_uses_settings_budget_and_explicit_overrides(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "live.json"
            captured = {}
            def fake_execute(args, config, budget, report):
                captured.update(budget)
                report.update(status="completed", independent_passed=True)
            with patch("src.config.load_settings", return_value=settings()), \
                    patch.object(live_agent_smoke, "_execute_smoke", side_effect=fake_execute), redirect_stdout(io.StringIO()):
                code = live_agent_smoke.main(["--execute", "--max-seconds", "33", "--output", str(output)])
            self.assertEqual(code, 0)
            self.assertEqual(captured, {"max_steps": 47, "max_seconds": 33.0,
                                       "max_context_chars": 50000, "max_worker_steps": 8})
            report = json.loads(output.read_text(encoding="utf-8"))
            self.assertIn("timestamp", report)
            self.assertIn("finished_at", report)
            self.assertEqual(report["configuration"]["model"], "test-model")

    def test_live_script_saves_exception_without_secrets(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "live.json"
            with patch("src.config.load_settings", return_value=settings()), \
                    patch.object(live_agent_smoke, "_execute_smoke", side_effect=TimeoutError("test-secret-key")), \
                    redirect_stdout(io.StringIO()) as stdout:
                code = live_agent_smoke.main(["--execute", "--output", str(output)])
            report = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(code, 1)
            self.assertEqual(report["error"]["category"], "timeout")
            self.assertFalse(report["independent_passed"])
            self.assertNotIn("test-secret-key", output.read_text())
            self.assertNotIn("test-secret-key", stdout.getvalue())

    def test_live_script_without_execute_does_not_even_load_settings(self):
        with patch("src.config.load_settings") as load, redirect_stdout(io.StringIO()):
            self.assertEqual(live_agent_smoke.main([]), 0)
        load.assert_not_called()


if __name__ == "__main__":
    unittest.main()
