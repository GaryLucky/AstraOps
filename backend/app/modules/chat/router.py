"""FastAPI routes for session listing, chat and approvals."""
from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import StreamingResponse

from backend.app.agent.host.commands import CommandSpec, WEB_COMMANDS

from ...core.errors import APIError
from ...core.workspaces import resolve_workspace_slot
from .schemas import (
    ApprovalRequest,
    PermissionDecision,
    PermissionModeUpdate,
    GrantRevoke,
    ChatRequest,
    CreateSession,
    ErrorBody,
    RenameSession,
    Session,
    SessionList,
    SessionRequest,
    ThreadID,
    TurnResult,
)
from .service import ChatService
from .stream import TurnStreamResponse
from .weixin import PairRequest
from .weixin_chat import ChatSwitch

router = APIRouter(
    prefix="/api/v1", tags=["Sessions and chat"],
    responses={code: {"model": ErrorBody} for code in (404, 409, 422, 500, 503)},
)


async def get_chat_service(request: Request) -> ChatService:
    slot = await resolve_workspace_slot(request)
    if slot.chat is None:
        raise APIError(503, "SETUP_REQUIRED", "请在「设置 → 模型与连接」配置模型和 API Key。")
    return slot.chat


RuntimeService = Annotated[ChatService, Depends(get_chat_service)]


async def chat_service(service: RuntimeService) -> AsyncIterator[ChatService]:
    async with service.operation():
        yield service


Service = Annotated[ChatService, Depends(chat_service)]


# Teammates must be reachable while a model stream holds ChatService.operation().
@router.get("/permissions/pending")
async def pending_permissions(thread_id: ThreadID, service: RuntimeService) -> dict:
    broker = service.runtime.permissions
    main = service._approval(await service.runtime.session_snapshot(thread_id))
    workers = broker.pending(thread_id)
    for card in workers:
        card["id"] = card["request_id"]
        card.pop("fingerprint", None)
    items = workers + ([main.model_dump()] if main else [])
    return {
        "mode": broker.get_mode(thread_id),
        "pending": sorted(items, key=lambda card: card["created"]),
        "grants": broker.grants(thread_id),
    }


@router.post("/permissions/mode")
async def update_permission_mode(body: PermissionModeUpdate, service: RuntimeService) -> dict:
    mode = service.runtime.permissions.set_mode(body.thread_id, body.mode)
    return {"thread_id": body.thread_id, "mode": mode}


@router.post("/permissions/decision")
async def decide_permission(body: PermissionDecision, service: RuntimeService) -> dict:
    try:
        if service.runtime.permissions.decide(body.thread_id, body.request_id, body.approved, body.scope):
            return {"resolved": True}
    except ValueError as exc:
        raise APIError(422, "INVALID_SCOPE", str(exc)) from exc
    main = service._approval(await service.runtime.session_snapshot(body.thread_id))
    if main and body.request_id in {main.id, main.request_id}:
        async with service.operation():
            result = await service.approve(body.thread_id, main.id, body.approved, body.scope)
            return {"resolved": True, "result": result}
    raise APIError(409, "STALE_APPROVAL", "该审批已处理或失效。")


@router.get("/permissions/grants")
async def list_grants(thread_id: ThreadID, service: RuntimeService) -> dict:
    return {"grants": service.runtime.permissions.grants(thread_id)}


@router.post("/permissions/revoke")
async def revoke_grant(body: GrantRevoke, service: RuntimeService) -> dict:
    if not service.runtime.permissions.revoke(body.thread_id, body.grant_id):
        raise APIError(409, "STALE_GRANT", "授权已失效。")
    return {"revoked": True}


@router.get("/permissions/audit")
async def permission_audit(thread_id: ThreadID, service: RuntimeService,
                           limit: Annotated[int, Query(ge=1, le=100)] = 50,
                           offset: Annotated[int, Query(ge=0)] = 0) -> dict:
    return {"events": service.runtime.permissions.history(thread_id, limit, offset)}


@router.post("/weixin/pair")
async def weixin_pair(body: PairRequest, service: RuntimeService) -> dict:
    if body.action == "rebind" and service.weixin_chat.status()["enabled"]:
        raise APIError(409, "WEIXIN_CHAT_ACTIVE", "请先关闭微信对话再重新扫码。")
    result = await service.weixin.handle(body)
    if result["status"] == "message":
        service.weixin_chat.thread_id = ""
    return result


@router.get("/weixin/chat")
async def weixin_chat_status(service: RuntimeService) -> dict:
    return service.weixin_chat.status()


@router.post("/weixin/chat")
async def weixin_chat_switch(body: ChatSwitch, service: Service) -> dict:
    if body.enabled and service.weixin.active:
        raise APIError(409, "WEIXIN_PAIRING", "请等微信绑定完成后再开启对话。")
    return await service.weixin_chat.configure(body.enabled)


@router.get("/commands")
async def commands() -> list[CommandSpec]:
    return list(WEB_COMMANDS)


@router.get("/sessions")
async def list_sessions(service: Service, limit: Annotated[int, Query(ge=1, le=100)] = 30) -> SessionList:
    return SessionList(sessions=await service.sessions(limit))


@router.post("/sessions", status_code=201)
async def create_session(body: CreateSession, service: Service) -> Session:
    return await service.create()


@router.get("/sessions/detail")
async def session_detail(thread_id: ThreadID, service: Service) -> Session:
    return await service.detail(thread_id)


@router.post("/sessions/rename")
async def rename_session(body: RenameSession, service: RuntimeService) -> dict:
    title = await service.rename(body.thread_id, body.title)
    return {"thread_id": body.thread_id, "title": title}


@router.post("/chat")
async def chat(body: ChatRequest, service: Service) -> TurnResult:
    return await service.chat(body.thread_id or "", body.prompt)


@router.post("/chat/approval")
async def approve(body: ApprovalRequest, service: Service) -> TurnResult:
    return await service.approve(body.thread_id, body.interrupt_id, body.approved, body.scope)


@router.post("/chat/poll")
async def poll(body: SessionRequest, service: Service) -> TurnResult:
    return await service.poll(body.thread_id)


@router.post("/chat/stream", status_code=200, response_class=TurnStreamResponse)
async def stream_chat(body: ChatRequest, service: RuntimeService) -> StreamingResponse:
    return TurnStreamResponse(service, body.thread_id or "", lambda: service.chat(body.thread_id or "", body.prompt))


@router.post("/chat/approval/stream", status_code=200, response_class=TurnStreamResponse)
async def stream_approval(body: ApprovalRequest, service: RuntimeService) -> StreamingResponse:
    return TurnStreamResponse(
        service, body.thread_id, lambda: service.approve(body.thread_id, body.interrupt_id, body.approved, body.scope),
    )


@router.post("/chat/poll/stream", status_code=200, response_class=TurnStreamResponse)
async def stream_poll(body: SessionRequest, service: RuntimeService) -> StreamingResponse:
    return TurnStreamResponse(service, body.thread_id, lambda: service.poll(body.thread_id))
