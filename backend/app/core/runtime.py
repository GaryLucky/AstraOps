"""Build and manage the Web service's shared Agent runtime."""
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI

from backend.app.agent.config import AstraConfig
from backend.app.agent.engines.bus import InterceptVerdict
from backend.app.agent.host import AstraRuntime
from backend.app.infra.locking import file_lock

from ..modules.chat.service import ChatService
from .config import load_runtime_config


CONFIRM_TOOLS = ("subagent", "spawn_teammate", "connect_mcp", "workflow")


def build_runtime(config: AstraConfig) -> AstraRuntime:
    runtime = AstraRuntime(config, shell_approval="always")
    runtime.policy.require_confirmation(*CONFIRM_TOOLS)

    def authorize_delegation(context: dict[str, Any]) -> InterceptVerdict | None:
        tool = str(context.get("name", ""))
        if tool.lower() in CONFIRM_TOOLS:
            return InterceptVerdict("confirm", f"请确认执行 {tool}。")
        return None

    runtime.bus.events.register_interceptor("pre_tool_use", authorize_delegation)
    return runtime


@asynccontextmanager
async def runtime_lifespan(
    app: FastAPI,
    *,
    config: AstraConfig | None,
    runtime_factory: Callable[[AstraConfig], AstraRuntime],
) -> AsyncIterator[None]:
    settings = config if config is not None else load_runtime_config()
    app.state.config = settings
    app.state.chat = None
    if not settings.api_key:
        yield
        return
    lock_path = settings.workspace / ".agent" / "session.lock"
    with file_lock(lock_path, non_blocking=True):
        runtime = runtime_factory(settings)
        chat: ChatService | None = None
        try:
            runtime.cron.start()
            chat = ChatService(runtime)
            chat.start_event_loop()
            app.state.chat = chat
            yield
        finally:
            app.state.chat = None
            if chat is not None:
                await chat.stop_event_loop()
            await runtime.aclose()
