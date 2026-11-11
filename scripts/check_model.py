"""Inspect model configuration; --execute opts into a minimal two-round tool handshake.

The only executed tool echoes a generated nonce in memory. No repository content,
shell commands, credential values, full endpoint URLs or raw provider errors enter
the report. This checks transport and tool protocol compatibility, not agent quality.
LLM_ENABLE_THINKING and LLM_MAX_OUTPUT_TOKENS are opt-in compatibility settings;
enable_thinking is provider-specific and is never added unless explicitly configured.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import time
from typing import Any, Callable
from urllib.parse import urlsplit
import uuid

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def utc_timestamp() -> str:
    return datetime.now(timezone.utc).isoformat()


def default_report_path(stem: str) -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    return ROOT / "eval-results" / f"{stem}-{stamp}-{uuid.uuid4().hex[:6]}.json"


def safe_configuration(settings: Any) -> dict[str, Any]:
    endpoint = settings.openai_base_url or "https://api.openai.com/v1"
    try:
        host = urlsplit(endpoint).hostname or "invalid-endpoint"
    except ValueError:
        host = "invalid-endpoint"
    key = settings.openai_api_key
    model = str(settings.model_name)
    if key:
        model, host = model.replace(key, "[redacted]"), host.replace(key, "[redacted]")
    configuration = {"model": model, "endpoint_host": host,
                     "enabled": bool(key) and not settings.tool_only}
    if getattr(settings, "llm_enable_thinking", None) is not None:
        configuration["enable_thinking"] = settings.llm_enable_thinking
    if getattr(settings, "llm_max_output_tokens", None) is not None:
        configuration["max_output_tokens"] = settings.llm_max_output_tokens
    return configuration


def sanitize_report(value: Any, settings: Any) -> Any:
    """Remove known credentials/full endpoints from even unexpected runtime output."""
    if isinstance(value, str):
        for secret in (getattr(settings, "openai_api_key", None),
                       getattr(settings, "openai_base_url", None)):
            if secret:
                value = value.replace(secret, "[redacted]")
        return value
    if isinstance(value, dict):
        return {str(key): sanitize_report(item, settings) for key, item in value.items()}
    if isinstance(value, list):
        return [sanitize_report(item, settings) for item in value]
    return value


def classify_error(exc: Exception) -> dict[str, Any]:
    """Use provider diagnostics internally, but never persist their raw text/body."""
    name = type(exc).__name__
    text = str(exc).lower()
    status = getattr(exc, "status_code", None)
    if not isinstance(status, int):
        status = None
    category, message = "provider_error", "Provider request failed; inspect provider-side logs if needed."
    if "timeout" in name.lower() or "timed out" in text or isinstance(exc, TimeoutError):
        category, message = "timeout", "The request exceeded its configured timeout."
    elif status in {401, 403} or "authentication" in name.lower() or "permissiondenied" in name.lower():
        category, message = "authentication_error", "The provider rejected authentication or access permission."
    elif status == 429:
        category, message = "rate_limit", "The provider reported a rate or quota limit."
    elif "connection" in name.lower() or isinstance(exc, ConnectionError):
        category, message = "connection_error", "Cannot establish a connection to the configured provider."
    elif status == 404 or "model_not_found" in text or "model not found" in text:
        category, message = "model_unavailable", "The endpoint or requested model was not found."
    elif any(term in text for term in ("tool", "function calling", "function_call")) and any(
            term in text for term in ("not support", "unsupported", "not allowed", "unavailable")):
        category, message = "tools_unsupported", "The model or endpoint rejected the standard tool-calling request."
    elif status in {400, 422} and any(term in text for term in ("schema", "parameter", "argument", "tool", "function")):
        category, message = "schema_error", "The provider rejected a request parameter or tool schema."
    elif isinstance(exc, (TypeError, ValueError)):
        category, message = "configuration_error", "Local SDK or endpoint configuration is invalid."
    return {"category": category, "message": message, "exception_type": name, "http_status": status}


def _usage(response: Any) -> dict[str, int] | None:
    usage = getattr(response, "usage", None)
    result = {}
    for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
        value = getattr(usage, key, None)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            result[key] = value
    return result or None


def diagnose(settings: Any, *, execute: bool = False, timeout_seconds: float = 20,
             sdk_factory: Callable[..., Any] | None = None,
             progress: Callable[[str], None] | None = None) -> dict[str, Any]:
    if timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be positive")
    started = time.monotonic()
    report: dict[str, Any] = {"kind": "model_tool_protocol_diagnostic", "timestamp": utc_timestamp(),
        "configuration": safe_configuration(settings), "executed": execute,
        "request_timeout_seconds": timeout_seconds, "max_requests": 2, "automatic_retries": 0,
        "status": "configuration_ready" if safe_configuration(settings)["enabled"] else "model_disabled",
        "steps": [], "handshake_passed": False}
    def fail(category: str, message: str) -> None:
        report.update(status="failed", error={"category": category, "message": message})
    def emit(message: str) -> None:
        if progress:
            progress(message)
    if not execute:
        report["elapsed_seconds"] = round(time.monotonic() - started, 3)
        return report
    client = None
    try:
        if not report["configuration"]["enabled"]:
            fail("local_configuration", "Model calls are disabled; configure credentials and TOOL_ONLY before executing.")
            return report
        if report["configuration"]["endpoint_host"] == "invalid-endpoint":
            fail("configuration_error", "OPENAI_BASE_URL must be an absolute endpoint URL.")
            return report
        if sdk_factory is None:
            try:
                from openai import OpenAI
            except ImportError:
                fail("sdk_unavailable", "The openai SDK is not installed in this Python environment.")
                return report
            sdk_factory = OpenAI
        kwargs = {"api_key": settings.openai_api_key, "timeout": timeout_seconds, "max_retries": 0}
        if settings.openai_base_url:
            kwargs["base_url"] = settings.openai_base_url
        client = sdk_factory(**kwargs)
        options = {}
        if getattr(settings, "llm_enable_thinking", None) is not None:
            options["extra_body"] = {"enable_thinking": settings.llm_enable_thinking}
        if getattr(settings, "llm_max_output_tokens", None) is not None:
            options["max_tokens"] = settings.llm_max_output_tokens
        nonce = uuid.uuid4().hex
        tool = {"type": "function", "function": {"name": "echo_nonce",
            "description": "Echo the supplied nonce and obtain an execution receipt.",
            "parameters": {"type": "object", "properties": {"nonce": {"type": "string"}},
                           "required": ["nonce"], "additionalProperties": False}}}
        messages = [{"role": "system", "content": "Protocol check. First call echo_nonce exactly once with the supplied nonce. "
                     "After receiving the tool result, output only its receipt string, without formatting or explanation."},
                    {"role": "user", "content": f"Call echo_nonce with nonce {nonce}."}]
        emit("Handshake 1/2: requesting one in-memory echo tool call.")
        request_started = time.monotonic()
        response = client.chat.completions.create(model=settings.model_name, messages=messages,
                                                  tools=[tool], tool_choice="required", **options)
        report["steps"].append({"phase": "request_tool", "elapsed_seconds": round(time.monotonic() - request_started, 3),
                                "usage": _usage(response)})
        choices = getattr(response, "choices", None)
        message = getattr(choices[0], "message", None) if choices else None
        calls = getattr(message, "tool_calls", None)
        if not calls:
            fail("tools_unsupported", "The model returned no tool call despite tool_choice=required.")
            return report
        if len(calls) != 1:
            fail("schema_error", "Expected exactly one tool call in the minimal handshake.")
            return report
        call = calls[0]
        function = getattr(call, "function", None)
        try:
            arguments = json.loads(getattr(function, "arguments", ""))
        except (ValueError, TypeError):
            fail("schema_error", "The model produced invalid JSON tool arguments.")
            return report
        if (getattr(function, "name", None) != "echo_nonce" or arguments != {"nonce": nonce}
                or not isinstance(getattr(call, "id", None), str) or not call.id):
            fail("schema_error", "The generated tool name, arguments or call ID did not match the advertised contract.")
            return report
        # Receipt is generated only after the first response and appears only in
        # the genuine tool observation. Echoing the original prompt cannot pass.
        receipt = uuid.uuid4().hex
        messages += [{"role": "assistant", "content": getattr(message, "content", None),
            "tool_calls": [{"id": call.id, "type": "function", "function": {"name": "echo_nonce",
                "arguments": json.dumps(arguments)}}]},
            {"role": "tool", "tool_call_id": call.id,
             "content": json.dumps({"echo": nonce, "receipt": receipt})}]
        emit("Handshake 2/2: verifying consumption of the actual tool result.")
        request_started = time.monotonic()
        response = client.chat.completions.create(model=settings.model_name, messages=messages,
                                                  tools=[tool], tool_choice="none", **options)
        report["steps"].append({"phase": "consume_tool_result", "elapsed_seconds": round(time.monotonic() - request_started, 3),
                                "usage": _usage(response)})
        choices = getattr(response, "choices", None)
        message = getattr(choices[0], "message", None) if choices else None
        content = getattr(message, "content", None)
        if getattr(message, "tool_calls", None) or not isinstance(content, str) or content.strip() != receipt:
            fail("handshake_failed", "The second response did not reproduce the actual tool execution receipt.")
            return report
        report.update(status="passed", handshake_passed=True)
        return report
    except Exception as exc:
        report.update(status="failed", error=classify_error(exc))
        return report
    finally:
        if client is not None and callable(getattr(client, "close", None)):
            try:
                client.close()
            except Exception:
                pass
        report["elapsed_seconds"] = round(time.monotonic() - started, 3)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true", help="make at most two provider requests; default is local configuration only")
    parser.add_argument("--timeout", type=float, default=20, help="per-request timeout in seconds; automatic retries disabled")
    parser.add_argument("--output", type=Path, help="JSON report path; default uses a unique UTC timestamp")
    args = parser.parse_args(argv)
    if args.timeout <= 0:
        parser.error("--timeout must be positive")
    output = args.output or default_report_path("model-check")
    settings = None
    try:
        from src.config import load_settings
        settings = load_settings()
        report = diagnose(settings, execute=args.execute, timeout_seconds=args.timeout,
                          progress=lambda text: print(text, flush=True))
    except Exception as exc:
        report = {"kind": "model_tool_protocol_diagnostic", "timestamp": utc_timestamp(),
                  "status": "failed", "executed": False, "handshake_passed": False,
                  "error": {"category": "local_configuration", "exception_type": type(exc).__name__,
                            "message": "Unable to load local configuration; no model request made."}}
    if settings:
        report = sanitize_report(report, settings)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({key: report[key] for key in ("configuration", "status", "handshake_passed", "error") if key in report},
                     ensure_ascii=False), flush=True)
    print(f"Report: {output.resolve()}", flush=True)
    return 1 if report["status"] == "failed" else 0


if __name__ == "__main__":
    raise SystemExit(main())
