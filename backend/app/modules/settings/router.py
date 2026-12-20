"""FastAPI routes for model connections and three-tier Skill management."""
from __future__ import annotations

import asyncio
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request

from backend.app.agent.config import AstraConfig
from backend.app.agent.engines.skills import SkillEngine, SkillSource
from backend.app.infra.locking import LockBusyError
from backend.app.infra.model_factory import build_chat_model
from backend.app.infra.text import extract_message_text

from ...core.errors import APIError
from ...core.model_connections import ModelConnection, ModelConnections
from ..chat.schemas import ErrorBody
from .schemas import (
    CopySkillRequest,
    DeleteSkillRequest,
    SaveSkillRequest,
    SetSkillEnabledRequest,
    SkillDetailResponse,
    SkillListingItem,
)

router = APIRouter(
    prefix="/api/v1",
    tags=["Settings and skills"],
    responses={code: {"model": ErrorBody} for code in (404, 409, 422, 500)},
)


@router.get("/model-connection")
async def model_connection(request: Request) -> dict:
    return request.app.state.connections.public()


def _resolve_model(request: Request, profile: ModelConnection) -> AstraConfig:
    config = request.app.state.connections.config_for(profile)
    if not config.api_key:
        raise APIError(422, "MODEL_KEY_REQUIRED", "请输入该协议和接口地址对应的 API Key。")
    return config


@router.post("/model-connection/test")
async def test_model_connection(body: ModelConnection, request: Request) -> dict:
    cfg = _resolve_model(request, body)
    try:
        model = build_chat_model(cfg.model_id, provider=cfg.provider, api_key=cfg.api_key,
                                 base_url=cfg.base_url, auth_mode=cfg.auth_mode, max_tokens=128)
        result = await asyncio.wait_for(model.ainvoke("Reply with only OK."), timeout=20)
    except Exception as exc:
        code = getattr(exc, "status_code", None)
        if isinstance(exc, TimeoutError):
            message = "连接超时，请检查接口地址和网络。"
        elif code in (401, 403):
            message = "认证失败，请检查密钥、认证方式和模型访问权限。"
        elif code == 429:
            message = "模型服务限流或额度不足。"
        elif isinstance(exc, ImportError):
            message = "缺少模型依赖，请安装项目的 web 扩展。"
        else:
            message = "调用失败，请核对协议、接口地址和模型 ID。"
        raise APIError(502, "MODEL_TEST_FAILED", message) from None
    if not extract_message_text(result).strip():
        raise APIError(502, "EMPTY_MODEL_REPLY", "模型未返回文本，请检查模型 ID 和协议。")
    return {"ok": True}


@router.post("/model-connection")
async def save_model_connection(body: ModelConnection, request: Request) -> dict:
    state = request.app.state
    connections: ModelConnections = state.connections
    cfg = _resolve_model(request, body)

    def persist() -> None:
        connections.save(body)

    try:
        chat = state.chat
        if chat is None:
            await state.start_chat(cfg, persist)
        else:
            async with chat.operation():
                if chat.runtime.team.has_active_workers():
                    raise APIError(409, "WORKSPACE_BUSY", "队友仍在执行任务，请稍后切换模型。")
                chat.runtime.switch_models(cfg, persist)
        state.config = cfg
    except APIError:
        raise
    except LockBusyError:
        raise APIError(409, "WORKSPACE_BUSY", "其他进程正在使用当前工作区。") from None
    except OSError:
        raise APIError(500, "MODEL_WRITE_FAILED", "无法保存模型配置，请检查工作区权限。") from None
    except Exception:
        raise APIError(422, "INVALID_MODEL", "模型初始化失败，请核对连接配置和模型依赖。") from None
    return connections.public()


def get_skill_engine(request: Request) -> SkillEngine:
    chat = getattr(request.app.state, "chat", None)
    if chat is not None:
        return chat.runtime.skills
    cfg: AstraConfig = request.app.state.config
    return SkillEngine(
        cfg.resolved_workspace(),
        fallback_dir=cfg.skills_fallback_dir,
        global_dir=cfg.global_skills_dir,
    )


SkillsDep = Annotated[SkillEngine, Depends(get_skill_engine)]


@router.get("/skills")
async def list_skills(engine: SkillsDep) -> dict:
    roots = engine.roots()
    items = [SkillListingItem.from_listing(item).model_dump() for item in engine.list_all()]
    return {
        "roots": {
            "builtin": str(roots["builtin"]) if roots["builtin"] else None,
            "workspace": str(roots["workspace"]) if roots["workspace"] else None,
            "global": str(roots["global"]) if roots["global"] else None,
        },
        "skills": items,
    }


@router.get("/skills/detail")
async def skill_detail(
    source: Annotated[SkillSource, Query()],
    name: Annotated[str, Query(min_length=1, max_length=64)],
    engine: SkillsDep,
) -> SkillDetailResponse:
    rec = engine.get_record(source, name.strip())
    listing = engine.get_listing(source, name.strip())
    if rec is None or listing is None:
        raise APIError(404, "SKILL_NOT_FOUND", f"找不到 {source} skill '{name}'。")
    return SkillDetailResponse.from_record_and_listing(rec, listing)


@router.post("/skills")
async def save_skill(body: SaveSkillRequest, engine: SkillsDep) -> SkillListingItem:
    try:
        saved = engine.save(
            body.source,
            body.name,
            body.description,
            body.body,
            overwrite=body.overwrite,
            actor="user",
        )
    except FileExistsError as exc:
        raise APIError(409, "SKILL_EXISTS", str(exc)) from exc
    except ValueError as exc:
        raise APIError(422, "INVALID_SKILL", str(exc)) from exc

    listing = engine.get_listing(saved.source, saved.name)
    if listing is None:
        raise APIError(500, "INTERNAL_ERROR", "保存 skill 后读取目录状态失败。")
    return SkillListingItem.from_listing(listing)


@router.post("/skills/enabled")
async def set_skill_enabled(body: SetSkillEnabledRequest, engine: SkillsDep) -> SkillListingItem:
    try:
        return SkillListingItem.from_listing(engine.set_enabled(body.source, body.name, body.enabled))
    except FileNotFoundError as exc:
        raise APIError(404, "SKILL_NOT_FOUND", str(exc)) from exc
    except ValueError as exc:
        raise APIError(422, "INVALID_SKILL", str(exc)) from exc
    except OSError as exc:
        raise APIError(500, "SKILL_WRITE_FAILED", "无法写入技能状态，请检查目录权限。") from exc


@router.post("/skills/delete")
async def delete_skill(body: DeleteSkillRequest, engine: SkillsDep) -> dict:
    try:
        deleted = engine.delete(body.source, body.name, actor="user")
    except ValueError as exc:
        raise APIError(422, "INVALID_SKILL", str(exc)) from exc
    if not deleted:
        raise APIError(404, "SKILL_NOT_FOUND", f"找不到 {body.source} skill '{body.name}'。")
    return {"deleted": True}


@router.post("/skills/copy")
async def copy_skill(body: CopySkillRequest, engine: SkillsDep) -> SkillListingItem:
    if body.from_source == body.to_source:
        raise APIError(422, "INVALID_SKILL", "源层级与目标层级不能相同。")
    try:
        copied = engine.copy_skill(
            body.name,
            from_source=body.from_source,
            to_source=body.to_source,
            overwrite=body.overwrite,
            actor="user",
        )
    except FileNotFoundError as exc:
        raise APIError(404, "SKILL_NOT_FOUND", str(exc)) from exc
    except FileExistsError as exc:
        raise APIError(409, "SKILL_EXISTS", str(exc)) from exc
    except ValueError as exc:
        raise APIError(422, "INVALID_SKILL", str(exc)) from exc

    listing = engine.get_listing(copied.source, copied.name)
    if listing is None:
        raise APIError(500, "INTERNAL_ERROR", "复制 skill 后读取目录状态失败。")
    return SkillListingItem.from_listing(listing)
