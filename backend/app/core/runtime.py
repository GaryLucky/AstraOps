"""Build and manage the Web service's shared Agent runtime."""
from collections.abc import AsyncIterator, Callable
from contextlib import AsyncExitStack, asynccontextmanager

from fastapi import FastAPI

from backend.app.agent.config import AstraConfig
from backend.app.agent.engines.hooks_policy.roles import CONFIRM_TOOLS as CONFIRM_TOOLS
from backend.app.agent.host import AstraRuntime
from backend.app.infra.locking import file_lock

from ..modules.chat.service import ChatService
from .config import load_runtime_config
from .model_connections import ModelConnections


def build_runtime(config: AstraConfig) -> AstraRuntime:
    return AstraRuntime(config, shell_approval="always")


@asynccontextmanager
async def runtime_lifespan(
    app: FastAPI,
    *,
    config: AstraConfig | None,
    runtime_factory: Callable[[AstraConfig], AstraRuntime],
) -> AsyncIterator[None]:
    connections = ModelConnections(config or load_runtime_config(), include_environment=config is None)
    settings = connections.startup_config()
    app.state.connections = connections
    app.state.config = settings
    app.state.chat = None
    async with AsyncExitStack() as lifetime:
        async def start_chat(cfg: AstraConfig, persist: Callable[[], None] | None = None) -> None:
            async with AsyncExitStack() as startup:
                lock = file_lock(cfg.workspace / ".agent" / "session.lock", non_blocking=True)
                startup.enter_context(lock)
                runtime = runtime_factory(cfg)
                startup.push_async_callback(runtime.aclose)
                chat = ChatService(runtime)
                if persist:
                    persist()
                runtime.cron.start()
                chat.start_event_loop()
                startup.push_async_callback(chat.stop_event_loop)
                lifetime.push_async_callback(startup.pop_all().aclose)
                app.state.chat = chat

        app.state.start_chat = start_chat
        if settings.api_key:
            await start_chat(settings)
        try:
            yield
        finally:
            app.state.chat = None
