"""FastAPI entry point for the local AstraOps API."""
from collections.abc import Callable
from functools import partial
import logging

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import Response
from starlette.exceptions import HTTPException
from starlette.middleware.trustedhost import TrustedHostMiddleware

from backend.app.agent import __version__
from backend.app.agent.config import AstraConfig
from backend.app.agent.host import AstraRuntime

from .core.config import WEB_ALLOWED_HOSTS, WEB_LOCAL_PEERS
from .core.errors import APIError
from .core.runtime import build_runtime, runtime_lifespan
from .modules.chat.router import router
from .modules.chat.schemas import Health
from .modules.settings.router import router as settings_router

logger = logging.getLogger(__name__)


def create_app(
    config: AstraConfig | None = None,
    *,
    runtime_factory: Callable[[AstraConfig], AstraRuntime] = build_runtime,
) -> FastAPI:
    lifespan = partial(runtime_lifespan, config=config, runtime_factory=runtime_factory)
    app = FastAPI(title="AstraOps Web", version=__version__, lifespan=lifespan)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=WEB_ALLOWED_HOSTS)

    @app.middleware("http")
    async def enforce_local_access(request: Request, call_next) -> Response:
        if request.client is None or request.client.host not in WEB_LOCAL_PEERS:
            return APIError(403, "LOCAL_ONLY", "此服务仅接受本机访问。").response()
        if not request.url.path.startswith("/api/"):
            return await call_next(request)
        if request.method == "POST":
            origin = request.headers.get("origin")
            if origin is not None and origin != f"{request.url.scheme}://{request.url.netloc}":
                return APIError(403, "CROSS_ORIGIN", "请通过前端站点的 API 代理访问。").response()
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
    app.include_router(settings_router)

    return app


app = create_app()
