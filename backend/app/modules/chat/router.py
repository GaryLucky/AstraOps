"""FastAPI routes for session listing, chat and approvals."""
from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import StreamingResponse

from ...core.errors import APIError
from .schemas import (
    ApprovalRequest,
    ChatRequest,
    CreateSession,
    ErrorBody,
    Session,
    SessionList,
    SessionRequest,
    ThreadID,
    TurnResult,
)
from .service import ChatService
from .stream import TurnStreamResponse

router = APIRouter(
    prefix="/api/v1", tags=["Sessions and chat"],
    responses={code: {"model": ErrorBody} for code in (404, 409, 422, 500, 503)},
)


async def get_chat_service(request: Request) -> ChatService:
    service = request.app.state.chat
    if service is None:
        raise APIError(503, "SETUP_REQUIRED", "请配置模型和 API Key，然后重启 Web 服务。")
    return service


RuntimeService = Annotated[ChatService, Depends(get_chat_service)]


async def chat_service(service: RuntimeService) -> AsyncIterator[ChatService]:
    async with service.operation():
        yield service


Service = Annotated[ChatService, Depends(chat_service)]


@router.get("/sessions")
async def list_sessions(service: Service, limit: Annotated[int, Query(ge=1, le=100)] = 30) -> SessionList:
    return SessionList(sessions=await service.sessions(limit))


@router.post("/sessions", status_code=201)
async def create_session(body: CreateSession, service: Service) -> Session:
    return await service.create()


@router.get("/sessions/detail")
async def session_detail(thread_id: ThreadID, service: Service) -> Session:
    return await service.detail(thread_id)


@router.post("/chat")
async def chat(body: ChatRequest, service: Service) -> TurnResult:
    return await service.chat(body.thread_id, body.prompt)


@router.post("/chat/approval")
async def approve(body: ApprovalRequest, service: Service) -> TurnResult:
    return await service.approve(body.thread_id, body.interrupt_id, body.approved)


@router.post("/chat/poll")
async def poll(body: SessionRequest, service: Service) -> TurnResult:
    return await service.poll(body.thread_id)


@router.post("/chat/stream", status_code=200, response_class=TurnStreamResponse)
async def stream_chat(body: ChatRequest, service: RuntimeService) -> StreamingResponse:
    return TurnStreamResponse(service, body.thread_id, lambda: service.chat(body.thread_id, body.prompt))


@router.post("/chat/approval/stream", status_code=200, response_class=TurnStreamResponse)
async def stream_approval(body: ApprovalRequest, service: RuntimeService) -> StreamingResponse:
    return TurnStreamResponse(
        service, body.thread_id, lambda: service.approve(body.thread_id, body.interrupt_id, body.approved),
    )


@router.post("/chat/poll/stream", status_code=200, response_class=TurnStreamResponse)
async def stream_poll(body: SessionRequest, service: RuntimeService) -> StreamingResponse:
    return TurnStreamResponse(service, body.thread_id, lambda: service.poll(body.thread_id))
