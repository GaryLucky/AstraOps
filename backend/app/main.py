"""FastAPI entry point for the local AstraOps Web console."""
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
import logging

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException
from starlette.middleware.trustedhost import TrustedHostMiddleware

from astraops import __version__
from astraops.config import AstraConfig
from astraops.engines.bus import InterceptVerdict
from astraops.host.runtime import AstraRuntime
from astraops.infra.locking import file_lock

from .core.config import frontend_dir, load_runtime_config
from .core.errors import APIError
from .modules.chat.router import router
from .modules.chat.schemas import Health
from .modules.chat.service import ChatService

logger = logging.getLogger(__name__)


def build_runtime(config: AstraConfig) -> AstraRuntime:
    runtime = AstraRuntime(config, shell_approval="always")

    def authorize_delegation(context):
        tool = str(context.get("name", ""))
        if tool.lower() in {"subagent", "spawn_teammate", "connect_mcp", "workflow"}:
            return InterceptVerdict("confirm", f"请确认执行 {tool}。")
        return None

    runtime.bus.events.register_interceptor("pre_tool_use", authorize_delegation)
    return runtime


def create_app(
    config: AstraConfig | None = None,
    *,
    runtime_factory: Callable[[AstraConfig], AstraRuntime] = build_runtime,
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        settings = config if config is not None else load_runtime_config()
        app.state.config = settings
        app.state.chat = None
        if not settings.api_key:
            yield
            return
        lock_path = settings.workspace / ".agent" / "session.lock"
        with file_lock(lock_path, non_blocking=True):
            runtime = runtime_factory(settings)
            try:
                runtime.cron.start()
                app.state.chat = ChatService(runtime)
                yield
            finally:
                app.state.chat = None
                await runtime.aclose()

    app = FastAPI(title="AstraOps Web", version=__version__, lifespan=lifespan)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1"])

    @app.middleware("http")
    async def enforce_local_access(request: Request, call_next) -> Response:
        if request.client is None or request.client.host not in {"127.0.0.1", "::1"}:
            return APIError(403, "LOCAL_ONLY", "此服务仅接受本机访问。").response()
        if not request.url.path.startswith("/api/"):
            return await call_next(request)
        if request.method == "POST":
            origin = request.headers.get("origin")
            if origin is not None and origin != f"{request.url.scheme}://{request.url.netloc}":
                return APIError(403, "CROSS_ORIGIN", "请从 Web 服务本身打开页面。").response()
            if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
                return APIError(415, "JSON_REQUIRED", "请提交 application/json 请求。").response()
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(APIError)
    async def handle_api_error(request: Request, exc: APIError) -> Response:
        return exc.response()

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, exc: RequestValidationError) -> Response:
        return APIError(422, "INVALID_REQUEST", "请求字段缺失或格式不正确。").response()

    @app.exception_handler(HTTPException)
    async def handle_http_error(request: Request, exc: HTTPException) -> Response:
        return APIError(exc.status_code, "HTTP_ERROR", str(exc.detail)).response()

    @app.exception_handler(Exception)
    async def handle_unexpected_error(request: Request, exc: Exception) -> Response:
        logger.error("Web operation failed: %s %s", request.method, request.url.path, exc_info=exc)
        return APIError(500, "INTERNAL_ERROR", "服务处理请求失败，请检查日志。").response()

    @app.get("/api/v1/health", tags=["Health"])
    async def health(request: Request) -> Health:
        settings = request.app.state.config
        return Health(
            status="ok" if request.app.state.chat is not None else "setup_required",
            version=__version__, workspace=settings.workspace.resolve().name, model_id=settings.model_id,
        )

    @app.get("/health", include_in_schema=False)
    async def health_alias(request: Request) -> Health:
        return await health(request)

    app.include_router(router)
    static = frontend_dir()
    app.mount("/assets", StaticFiles(directory=static), name="assets")

    @app.get("/", include_in_schema=False)
    async def studio() -> FileResponse:
        return FileResponse(static / "studio.html", headers={"Cache-Control": "no-cache"})

    return app


app = create_app()
