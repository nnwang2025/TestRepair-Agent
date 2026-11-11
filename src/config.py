from __future__ import annotations
import os
from dataclasses import dataclass
from pathlib import Path
from dotenv import load_dotenv
import yaml

load_dotenv()

CONFIG_FILE = Path(__file__).resolve().parents[1] / "config" / "settings.yaml"

@dataclass
class Settings:
    openai_api_key: str | None
    openai_base_url: str | None
    model_name: str
    tool_only: bool
    default_port: int
    agent_engine: str = "auto"
    agent_max_steps: int = 60
    agent_worker_max_steps: int = 10
    agent_max_seconds: int = 300
    agent_max_context_chars: int = 80000
    agent_allow_commands: bool = True
    agent_python: str | None = None
    agent_test_backend: str = "local-trusted"
    agent_test_image: str = "python:3.12-slim"
    agent_test_docker: str | None = None
    agent_test_cpus: float = 1.0
    agent_test_memory: str = "512m"
    agent_test_pids: int = 128
    agent_db_path: str = ""
    agent_project_root: str = ""
    agent_task_timeout: int = 300
    agent_task_poll_seconds: float = 0.5
    agent_task_lease_seconds: int = 60
    agent_task_auto_resume: bool = False
    agent_sse_poll_seconds: float = 0.5
    agent_sse_heartbeat_seconds: float = 15.0
    llm_enable_thinking: bool | None = None
    llm_max_output_tokens: int | None = None


def load_settings() -> Settings:
    defaults = {
        "model_name": "Qwen/Qwen2.5-32B-Instruct",
        "tool_only": False,
        "default_port": 8000,
    }

    if CONFIG_FILE.exists():
        with open(CONFIG_FILE, "r", encoding="utf-8") as handle:
            raw = yaml.safe_load(handle) or {}
            defaults.update(raw)

    openai_api_key = os.getenv("OPENAI_API_KEY")
    openai_base_url = os.getenv("OPENAI_BASE_URL")
    model_name = os.getenv("MODEL_NAME", defaults["model_name"])
    tool_only = os.getenv("TOOL_ONLY", str(defaults["tool_only"])) in ["1", "true", "True"]
    default_port = int(os.getenv("APP_PORT", defaults["default_port"]))
    engine = os.getenv("AGENT_ENGINE", "auto")
    if engine not in {"auto", "multiagent", "autonomous", "legacy"}:
        raise ValueError("AGENT_ENGINE must be auto, multiagent, autonomous or legacy")
    test_backend = os.getenv("AGENT_TEST_BACKEND", "local-trusted").strip().lower()
    if test_backend not in {"local-trusted", "container"}:
        raise ValueError("AGENT_TEST_BACKEND must be local-trusted or container")
    test_image = os.getenv("AGENT_TEST_IMAGE", "python:3.12-slim").strip()
    if not test_image:
        raise ValueError("AGENT_TEST_IMAGE must be nonempty when the container backend is configured")
    try:
        test_cpus = float(os.getenv("AGENT_TEST_CPUS", "1.0"))
    except ValueError as exc:
        raise ValueError("AGENT_TEST_CPUS must be a positive number") from exc
    if test_cpus <= 0:
        raise ValueError("AGENT_TEST_CPUS must be a positive number")
    test_memory = os.getenv("AGENT_TEST_MEMORY", "512m").strip()
    if not test_memory:
        raise ValueError("AGENT_TEST_MEMORY must be nonempty")
    db_path = os.getenv("AGENT_DB_PATH") or str(
        Path.cwd() / ".minidevagent" / "tasks.sqlite3")
    project_root = os.getenv("AGENT_PROJECT_ROOT") or str(Path.cwd())
    try:
        poll_seconds = float(os.getenv("AGENT_TASK_POLL_SECONDS", "0.5"))
    except ValueError as exc:
        raise ValueError("AGENT_TASK_POLL_SECONDS must be a number") from exc
    if not 0.05 <= poll_seconds <= 30:
        raise ValueError("AGENT_TASK_POLL_SECONDS must be between 0.05 and 30")

    def seconds(name: str, default: float, minimum: float, maximum: float) -> float:
        try:
            value = float(os.getenv(name, str(default)))
        except ValueError as exc:
            raise ValueError(f"{name} must be a number") from exc
        if not minimum <= value <= maximum:
            raise ValueError(f"{name} must be between {minimum} and {maximum}")
        return value

    def budget(name: str, default: int, minimum: int, maximum: int) -> int:
        value = int(os.getenv(name, str(default)))
        if not minimum <= value <= maximum:
            raise ValueError(f"{name} must be between {minimum} and {maximum}")
        return value

    if not openai_api_key:
        tool_only = True

    thinking = os.getenv("LLM_ENABLE_THINKING", "auto").lower()
    if thinking not in {"auto", "true", "false"}:
        raise ValueError("LLM_ENABLE_THINKING must be auto, true or false")

    return Settings(
        openai_api_key=openai_api_key,
        openai_base_url=openai_base_url,
        model_name=model_name,
        tool_only=tool_only,
        default_port=default_port,
        agent_engine=engine,
        agent_max_steps=budget("AGENT_MAX_STEPS", 60, 1, 200),
        agent_worker_max_steps=budget("AGENT_WORKER_MAX_STEPS", 10, 1, 50),
        agent_max_seconds=budget("AGENT_MAX_SECONDS", 300, 1, 3600),
        agent_max_context_chars=budget("AGENT_MAX_CONTEXT_CHARS", 80000, 8000, 500000),
        agent_allow_commands=os.getenv("AGENT_ALLOW_COMMANDS", "true").lower() in {"1", "true", "yes"},
        agent_python=os.getenv("AGENT_PYTHON") or None,
        agent_test_backend=test_backend,
        agent_test_image=test_image,
        agent_test_docker=os.getenv("AGENT_TEST_DOCKER") or None,
        agent_test_cpus=test_cpus,
        agent_test_memory=test_memory,
        agent_test_pids=budget("AGENT_TEST_PIDS", 128, 1, 4096),
        agent_db_path=db_path,
        agent_project_root=project_root,
        agent_task_timeout=budget("AGENT_TASK_TIMEOUT", 300, 1, 3600),
        agent_task_poll_seconds=poll_seconds,
        agent_task_lease_seconds=budget("AGENT_TASK_LEASE_SECONDS", 60, 10, 3600),
        agent_task_auto_resume=os.getenv("AGENT_TASK_AUTO_RESUME", "false").lower()
        in {"1", "true", "yes"},
        agent_sse_poll_seconds=seconds("AGENT_SSE_POLL_SECONDS", 0.5, 0.05, 10),
        agent_sse_heartbeat_seconds=seconds(
            "AGENT_SSE_HEARTBEAT_SECONDS", 15.0, 0.05, 120),
        llm_enable_thinking=None if thinking == "auto" else thinking == "true",
        llm_max_output_tokens=budget("LLM_MAX_OUTPUT_TOKENS", 4096, 128, 32768)
        if os.getenv("LLM_MAX_OUTPUT_TOKENS") else None,
    )
