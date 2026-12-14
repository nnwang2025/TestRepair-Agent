from __future__ import annotations

from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timezone
import json
from pathlib import Path
import threading
from typing import Any
import uuid

from ..agents.answer_agent import AnswerAgent
from ..agents.planner_agent import PlannerAgent
from ..config import load_settings
from ..ingestion.pipeline import IngestionPipeline
from ..memory.code_index import CodeIndex
from ..memory.cold_memory import ColdMemory
from ..memory.hot_memory import HotMemory
from ..memory.redis_backend import RedisMemoryBackend
from ..skills.registry import SkillRouter
from ..tools.file_tools import build_project_index, normalize_project_path
from ..utils.logger import get_logger
from .context_manager import ContextManager
from .state import SessionState
from .test_execution import create_test_backend


class SessionBusyError(RuntimeError):
    """A session cannot execute, replace or apply two tasks concurrently."""


class HarnessRuntime:
    """Session and delivery boundary for the adaptive engineering executor.

    Auto uses the multi-agent supervisor when a model is configured. Without one it retains
    read-only legacy analysis; demo-specific rule edits require explicit legacy
    selection. Only apply_pending_patch commits a reviewed change set.
    Sessions and locks are process local, including when Redis is enabled.
    """

    def __init__(self) -> None:
        self.logger = get_logger(__name__)
        self.sessions: dict[str, SessionState] = {}
        self.planner = PlannerAgent()
        self.skill_router = SkillRouter()
        self.answer_agent = AnswerAgent()
        self.settings = load_settings()
        self.test_backend = create_test_backend(
            self.settings.agent_test_backend,
            python_executable=self.settings.agent_python,
            allow_commands=self.settings.agent_allow_commands,
            docker_executable=self.settings.agent_test_docker,
            image=self.settings.agent_test_image,
            cpus=self.settings.agent_test_cpus,
            memory=self.settings.agent_test_memory,
            pids_limit=self.settings.agent_test_pids,
        )
        self._registry_lock = threading.Lock()
        self._locks: dict[str, threading.Lock] = {}

    @contextmanager
    def _session_guard(self, session_id: str):
        if not isinstance(session_id, str) or not session_id.strip() or len(session_id) > 128:
            raise ValueError("session_id must contain 1–128 characters")
        with self._registry_lock:
            lock = self._locks.setdefault(session_id, threading.Lock())
        if not lock.acquire(blocking=False):
            raise SessionBusyError("会话正在执行任务，请等待完成后再操作。")
        try:
            yield
        finally:
            lock.release()

    def create_session(self, project_path: str, session_id: str) -> dict[str, Any]:
        with self._session_guard(session_id):
            root = normalize_project_path(project_path)
            if not Path(root).is_dir():
                raise FileNotFoundError(f"项目路径不存在：{project_path}")
            if session_id in self.sessions:
                state = self.sessions[session_id]
                if state.project_path != root:
                    raise ValueError("会话已绑定其他项目，请使用新的 session_id。")
                return self._session_info(state)
            index = build_project_index(root)
            cold_memory = ColdMemory.from_project(root)
            ingested = IngestionPipeline().ingest_all(root)
            cold_memory.records.extend(ingested["records"])
            from ..memory.chunk_builder import build_episodic_chunks
            cold_memory.chunks = build_episodic_chunks(cold_memory.records)
            hot_memory = HotMemory()
            backend = RedisMemoryBackend.connect(session_id)
            if backend.is_redis:
                hot_memory.bind_redis(backend)
            state = SessionState(
                project_path=root, session_id=session_id, hot_memory=hot_memory,
                cold_memory=cold_memory, code_index=CodeIndex(root=root, files=index["files"]),
                metadata={"redis_backend": backend, "ingestion_summary": ingested["by_source"]},
            )
            self.sessions[session_id] = state
            return self._session_info(state, index)

    def close_session(self, session_id: str) -> bool:
        """Release a process-local session after an isolated task execution."""
        with self._session_guard(session_id):
            state = self.sessions.pop(session_id, None)
            if state is None:
                return False
            self._clear_pending(state)
            return True

    def _session_info(self, state: SessionState, index=None) -> dict[str, Any]:
        return {
            "session_id": state.session_id, "project_path": state.project_path,
            "project_index": index or build_project_index(state.project_path),
            "ingestion_summary": state.metadata.get("ingestion_summary", {}),
            "redis": state.metadata["redis_backend"].health(),
        }

    def ask(self, session_id: str, question: str, engine: str | None = None,
            repair_contract: Any | None = None,
            max_seconds: float | None = None,
            cancel_check: Any | None = None) -> dict[str, Any]:
        with self._session_guard(session_id):
            if session_id not in self.sessions:
                raise KeyError("会话不存在，请先创建会话。")
            if not isinstance(question, str) or not question.strip() or len(question) > 30000:
                raise ValueError("question must contain 1–30000 characters")
            selected = engine or self.settings.agent_engine
            if selected not in {"auto", "multiagent", "autonomous", "legacy"}:
                raise ValueError("engine must be auto, multiagent, autonomous or legacy")
            if repair_contract is not None and selected in {"autonomous", "legacy"}:
                raise ValueError("A RepairContract requires the multiagent TestRepair mode")
            state = self.sessions[session_id]
            if state.metadata.get("pending_patch"):
                raise ValueError("已有待审查补丁，请先应用或丢弃，再开始下一项任务。")
            state.agent_trace = []
            state.hot_memory.add_message(question)
            available = self.planner.llm.enabled
            if selected in {"multiagent", "autonomous"} or (selected == "auto" and available):
                active_engine = "multiagent" if selected == "auto" else selected
                if not available:
                    result = self._unavailable(active_engine)
                else:
                    if active_engine == "multiagent":
                        from .multiagent import MultiAgentRunner
                        runner_type = MultiAgentRunner
                        extra = {"max_worker_steps": self.settings.agent_worker_max_steps}
                    else:
                        from .autonomous import AutonomousRunner
                        runner_type = AutonomousRunner
                        extra = {}
                    runner_kwargs: dict[str, Any] = {}
                    if cancel_check is not None:
                        runner_kwargs["cancel_check"] = cancel_check
                    runner = runner_type(
                        llm=self.planner.llm, max_steps=self.settings.agent_max_steps,
                        max_seconds=(min(max_seconds, self.settings.agent_max_seconds)
                                     if max_seconds is not None
                                     else self.settings.agent_max_seconds),
                        max_context_chars=self.settings.agent_max_context_chars,
                        allow_commands=self.settings.agent_allow_commands,
                        python_executable=self.settings.agent_python,
                        test_backend=self.test_backend,
                        **extra, **runner_kwargs,
                    )
                    # Planning happens inside the loop, from repository observations.
                    run_kwargs: dict[str, Any] = {
                        "plan": {"recent_context": [m[:2000] for m in state.hot_memory.get_recent_context(5)],
                                 "active_files": state.hot_memory.get_active_files(10),
                                 "previous_result": state.metadata.get("previous_result", {})},
                        "memory_records": state.cold_memory.records,
                    }
                    if repair_contract is not None:
                        run_kwargs["repair_contract"] = repair_contract
                    result = runner.run(question, state.project_path, **run_kwargs)
            else:
                # A trusted RepairContract is only meaningful in the
                # multiagent TestRepair runtime.  When engine=auto falls back
                # to the model-free path, never silently run a generic legacy
                # skill while discarding the contract.
                if repair_contract is not None:
                    result = self._unavailable("multiagent")
                else:
                    plan = self.planner.plan(question)
                    if selected == "auto" and plan["task_type"] in {"code_edit", "code_fix"}:
                        result = self._unavailable()
                    else:
                        result = self._run_legacy(question, plan, state)
            result.setdefault("run_id", uuid.uuid4().hex)
            result.setdefault("engine", {"MultiAgentEngineering": "multiagent", "AutonomousEngineering": "autonomous"}.get(result.get("skill"), "legacy"))
            result.setdefault("status", "needs_review")
            state.agent_trace = result.get("agent_trace", [])
            state.metadata["previous_result"] = {"status": result["status"], "answer": result.get("answer", "")[:3000],
                                                 "files_used": result.get("files_used", [])[:20]}
            for file_path in result.get("files_used", []):
                state.hot_memory.add_file(file_path)
            if result.get("pending_patch"):
                state.metadata.update(
                    pending_patch=deepcopy(result["pending_patch"]), pending_status=result["status"],
                    pending_verification=deepcopy(result.get("verification", {})),
                    pending_run_id=result["run_id"],
                )
            self._persist_run(state, result)
            return result

    def _unavailable(self, engine: str = "multiagent") -> dict[str, Any]:
        return {
            "planner_type": "engineering", "skill": "MultiAgentEngineering" if engine == "multiagent" else "AutonomousEngineering",
            "engine": engine, "status": "blocked",
            "answer": "自主执行需要配置可用的大模型，并关闭 TOOL_ONLY。当前未执行修改。"
                      "可使用 legacy 模式体验原有规则流程；该模式不代表自主工程能力。",
            "files_used": [], "evidence": [], "related_records": [], "agent_trace": [],
            "pending_patch": None, "perr_rounds": 0, "metrics": {}, "verification": {},
        }

    def _run_legacy(self, question: str, plan: dict[str, Any], state: SessionState) -> dict[str, Any]:
        state.record_trace("规划", plan)
        skill_result = self.skill_router.dispatch(question, plan, state)
        state.record_trace("技能选择", {"skill": skill_result.get("skill"), "engine": "legacy"})
        state.record_trace("工具调用", {"tools": skill_result.get("tools_used", [])})
        state.record_trace("观察结果", skill_result.get("trace_observation", {}))
        compressed = ContextManager(state.hot_memory, state.cold_memory).compress(plan["task_type"], skill_result, question)
        state.record_trace("上下文压缩", compressed["trace"])
        answer = self.answer_agent.answer(question, {"plan": plan, "compressed_context": compressed["context"]}, skill_result)
        run_id = uuid.uuid4().hex
        patch = skill_result.get("pending_patch")
        verification = {}
        if patch:
            from .workspace import Workspace
            import ast
            with Workspace(state.project_path, run_id=run_id) as workspace:
                target = (workspace.root / patch["file"]).resolve()
                if not target.is_relative_to(workspace.root):
                    raise ValueError("Legacy patch path outside workspace")
                if target.read_text(encoding="utf-8") != patch["old_code"]:
                    raise ValueError("Legacy patch was generated from stale content")
                ast.parse(patch["new_code"], filename=patch["file"])
                with target.open("w", encoding="utf-8", newline="") as handle:
                    handle.write(patch["new_code"])
                patch = workspace.export_patch(patch.get("summary", ""))
                verification = {"success": True, "scope": "syntax_only", "behavior_verified": False,
                                "candidate_revision": workspace.revision()}
            answer["answer"] += "\n\n运行时状态：needs_review；仅通过候选 Python 语法检查，未验证行为。"
        return {
            **answer, "planner_type": plan["task_type"], "skill": skill_result.get("skill", ""),
            "engine": "legacy", "status": "needs_review", "run_id": run_id,
            "plan": plan, "verification": verification, "metrics": {},
            "agent_trace": state.agent_trace, "pending_patch": patch, "perr_rounds": 0,
        }

    def apply_pending_patch(self, session_id: str, patch_id: str | None = None) -> dict[str, Any]:
        with self._session_guard(session_id):
            state = self.sessions[session_id]
            patch = state.metadata.get("pending_patch")
            if not patch:
                return {"applied": False, "message": "没有待应用补丁。"}
            if not patch_id or patch_id != patch["patch_id"]:
                raise ValueError("必须提供当前预览的 patch_id；补丁不存在或已经变化。")
            if state.metadata.get("pending_status") not in {"completed", "needs_review"}:
                raise ValueError("任务未形成可交付结果；请先丢弃补丁并处理失败原因。")
            from .workspace import Workspace
            applied = Workspace.apply(state.project_path, patch)
            result = {
                "applied": True, "apply": applied, "status": "applied",
                "verification": state.metadata.get("pending_verification", {}),
                "run_id": state.metadata.get("pending_run_id"), "patch_id": patch_id,
            }
            self._clear_pending(state)
            try:
                self._record_patch_to_memory(state, patch, result)
                index = build_project_index(state.project_path)
                state.code_index = CodeIndex(root=state.project_path, files=index["files"])
                state.cold_memory.ast_cache.clear()
                state.cold_memory.skeleton_cache.clear()
                state.cold_memory.file_summaries.clear()
                state.cold_memory.relationships.clear()
            except Exception as exc:
                result["warning"] = f"补丁已应用，但索引或历史更新失败：{type(exc).__name__}"
            self._persist_run(state, result, suffix="apply")
            return result

    def discard_pending_patch(self, session_id: str, patch_id: str) -> dict[str, Any]:
        with self._session_guard(session_id):
            state = self.sessions[session_id]
            patch = state.metadata.get("pending_patch")
            if not patch or patch.get("patch_id") != patch_id:
                raise ValueError("patch_id does not match the current pending patch")
            run_id = state.metadata.get("pending_run_id")
            self._clear_pending(state)
            result = {"discarded": True, "patch_id": patch_id, "run_id": run_id}
            self._persist_run(state, result, suffix="discard")
            return result

    @staticmethod
    def _clear_pending(state: SessionState) -> None:
        for key in ("pending_patch", "pending_status", "pending_verification", "pending_run_id"):
            state.metadata.pop(key, None)

    def _persist_run(self, state: SessionState, result: dict[str, Any], suffix: str = "run") -> None:
        from .workspace import _safe_target
        try:
            run_id = result.get("run_id", "")
            if not isinstance(run_id, str) or not run_id or not all(c in "0123456789abcdef-" for c in run_id):
                raise ValueError("invalid run_id")
            directory = _safe_target(Path(state.project_path), ".minidevagent/runs", internal=True)
            directory.mkdir(parents=True, exist_ok=True)
            target = directory / f"{run_id}.{suffix}.json"
            if target.is_symlink() or target.exists():
                raise ValueError("audit target already exists")
            with target.open("x", encoding="utf-8") as handle:
                json.dump(result, handle, ensure_ascii=False, indent=2, default=str)
            result["audit_path"] = str(target)
        except Exception as exc:
            result["audit_warning"] = f"执行记录未持久化：{type(exc).__name__}"

    def _record_patch_to_memory(self, state: SessionState, patch: dict[str, Any], result: dict[str, Any]) -> None:
        from .workspace import _safe_target
        record = {
            "timestamp": datetime.now(timezone.utc).isoformat(), "kind": "patch",
            "text": patch.get("summary", ""), "summary": patch.get("summary", ""),
            "files": [c["file"] for c in patch["changes"]], "patch_id": patch["patch_id"],
            "apply_success": True, "verification": result.get("verification", {}),
        }
        path = _safe_target(Path(state.project_path), ".minidevagent/memory_records.json", internal=True)
        path.parent.mkdir(parents=True, exist_ok=True)
        records = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
        if not isinstance(records, list):
            raise ValueError("memory_records must be a list")
        records.append(record)
        path.write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")
        state.cold_memory.records.append(record)
        from ..memory.chunk_builder import build_episodic_chunks
        state.cold_memory.chunks = build_episodic_chunks(state.cold_memory.records)
