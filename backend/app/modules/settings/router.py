"""FastAPI routes for three-tier Skill inspection, creation, editing, copying, and deletion."""
from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request

from backend.app.agent.config import AstraConfig
from backend.app.agent.engines.skills import SkillEngine, SkillSource

from ...core.errors import APIError
from ..chat.schemas import ErrorBody
from .schemas import (
    CopySkillRequest,
    DeleteSkillRequest,
    SaveSkillRequest,
    SkillDetailResponse,
    SkillListingItem,
)

router = APIRouter(
    prefix="/api/v1",
    tags=["Settings and skills"],
    responses={code: {"model": ErrorBody} for code in (404, 409, 422, 500)},
)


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
