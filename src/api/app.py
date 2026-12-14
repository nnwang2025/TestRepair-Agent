from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from ..config import Settings, load_settings
from ..persistence.repository import TaskRepository
from ..runtime.harness import HarnessRuntime
from ..runtime.task_manager import TaskManager
from . import VERSION
from .routes import router
from .task_routes import router as task_router
from .ui_routes import WEB_ROOT
from .ui_routes import router as ui_router


def create_app(*, settings: Settings | None = None,
               task_manager: TaskManager | None = None,
               start_worker: bool = True) -> FastAPI:
    settings = settings or load_settings()
    owns_repository = task_manager is None
    harness = HarnessRuntime()
    if task_manager is None:
        repository = TaskRepository(settings.agent_db_path)
        task_manager = TaskManager(
            repository, harness=harness, settings=settings,
            start_worker=start_worker)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        task_manager.start()
        try:
            yield
        finally:
            task_manager.stop()
            # A blocking model call cannot be killed.  Keep the engine open for
            # that daemon thread; startup recovery will classify the run.
            if owns_repository and not task_manager.is_running:
                task_manager.repository.close()

    app = FastAPI(
        title="MiniDevAgent",
        version=VERSION,
        lifespan=lifespan,
        description=("面向 Python 仓库的自主工程执行：SQLite 任务持久化、单 Worker 异步执行、"
                     "中断恢复和人工补丁审批。仅用于可信本地环境；任务提交的项目路径受 "
                     "AGENT_PROJECT_ROOT 限制。"),
    )
    app.state.harness = harness
    app.state.task_manager = task_manager
    app.state.owns_task_repository = owns_repository
    app.include_router(router)
    app.include_router(task_router)
    app.include_router(ui_router)
    app.mount(
        "/ui/assets",
        StaticFiles(directory=WEB_ROOT / "assets"),
        name="ui-assets",
    )
    return app


app = create_app()
