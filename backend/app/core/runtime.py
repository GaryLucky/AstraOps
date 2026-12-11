"""Build and manage the Web service's shared Agent runtime."""
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager

from fastapi import FastAPI

from backend.app.agent.config import AstraConfig
from backend.app.agent.engines.hooks_policy.roles import CONFIRM_TOOLS as CONFIRM_TOOLS
from backend.app.agent.host import AstraRuntime
from backend.app.infra.locking import file_lock

from ..modules.chat.service import ChatService
from .config import load_runtime_config


def build_runtime(config: AstraConfig) -> AstraRuntime:
    return AstraRuntime(config, shell_approval="always")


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
