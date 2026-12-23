"""Build and manage the Web service's multi-workspace Agent runtimes."""
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI

from backend.app.agent.config import AstraConfig
from backend.app.agent.engines.hooks_policy.roles import CONFIRM_TOOLS as CONFIRM_TOOLS
from backend.app.agent.host import AstraRuntime

from .config import load_runtime_config
from .paths import default_global_connections_file, default_workspaces_file
from .workspaces import WorkspaceManager


def build_runtime(config: AstraConfig) -> AstraRuntime:
    return AstraRuntime(config, shell_approval="always")


@asynccontextmanager
async def runtime_lifespan(
    app: FastAPI,
    *,
    config: AstraConfig | None,
    runtime_factory: Callable[[AstraConfig], AstraRuntime],
    workspaces_file: Path | None = None,
    global_connections_file: Path | None = None,
) -> AsyncIterator[None]:
    is_live_env = config is None
    base_cfg = config or load_runtime_config()
    eff_ws_file = workspaces_file if workspaces_file is not None else (
        default_workspaces_file() if is_live_env else None
    )
    eff_conn_file = global_connections_file if global_connections_file is not None else (
        default_global_connections_file() if is_live_env else None
    )
    manager = WorkspaceManager(
        app,
        base_config=base_cfg,
        runtime_factory=runtime_factory,
        include_environment=is_live_env,
        workspaces_file=eff_ws_file,
        global_connections_file=eff_conn_file,
    )
    await manager.startup()
    try:
        yield
    finally:
        await manager.shutdown()
