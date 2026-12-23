"""FastAPI routes for workspace-scoped model connections, Skills, Context Engineering, and Cron tasks."""
from __future__ import annotations

import asyncio
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request

from backend.app.agent.config import AstraConfig
from backend.app.agent.engines.bus import AstraBus
from backend.app.agent.engines.cron import (
    CronEngine,
    CronJob,
    describe_cron_expression,
    next_cron_occurrence,
    validate_cron_expression,
)
from backend.app.agent.engines.memory import MarkdownMemoryRepository
from backend.app.agent.engines.skills import SkillEngine, SkillSource
from backend.app.agent.host.sessions import SessionTitleStore
from backend.app.infra.locking import LockBusyError
from backend.app.infra.model_factory import build_chat_model
from backend.app.infra.storage import read_json_or_default
from backend.app.infra.text import extract_message_text

from ...core.context_settings import (
    ContextSettings,
    build_context_catalog,
)
from ...core.errors import APIError
from ...core.model_connections import ModelConnection
from ...core.workspaces import WorkspaceSlot, resolve_workspace_slot
from ..chat.schemas import ErrorBody
from .schemas import (
    CancelCronJobRequest,
    CopySkillRequest,
    CreateCronJobRequest,
    CronJobItem,
    DeleteMemoryRecordRequest,
    DeleteSkillRequest,
    EmptyActionRequest,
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

SlotDep = Annotated[WorkspaceSlot, Depends(resolve_workspace_slot)]


@router.get("/model-connection")
async def model_connection(slot: SlotDep) -> dict:
    return slot.connections.public()


def _resolve_model(slot: WorkspaceSlot, profile: ModelConnection) -> AstraConfig:
    config = slot.connections.config_for(profile)
    if not config.api_key:
        raise APIError(422, "MODEL_KEY_REQUIRED", "请输入该协议和接口地址对应的 API Key。")
    return config


@router.post("/model-connection/test")
async def test_model_connection(body: ModelConnection, slot: SlotDep) -> dict:
    cfg = _resolve_model(slot, body)
    try:
        model = build_chat_model(
            cfg.model_id,
            provider=cfg.provider,
            api_key=cfg.api_key,
            base_url=cfg.base_url,
            auth_mode=cfg.auth_mode,
            max_tokens=128,
        )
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
async def save_model_connection(body: ModelConnection, slot: SlotDep) -> dict:
    cfg = _resolve_model(slot, body)

    def persist() -> None:
        slot.connections.save(body)

    try:
        chat = slot.chat
        if chat is None:
            await slot.start_chat(cfg, persist)
        else:
            async with chat.operation():
                if chat.runtime.team.has_active_workers():
                    raise APIError(409, "WORKSPACE_BUSY", "队友仍在执行任务，请稍后切换模型。")
                chat.runtime.switch_models(cfg, persist)
            slot.config = cfg
            slot._on_state_changed(slot)
    except APIError:
        raise
    except LockBusyError:
        raise APIError(409, "WORKSPACE_BUSY", "其他进程正在使用当前工作区。") from None
    except OSError:
        raise APIError(500, "MODEL_WRITE_FAILED", "无法保存模型配置，请检查工作区权限。") from None
    except Exception:
        raise APIError(422, "INVALID_MODEL", "模型初始化失败，请核对连接配置和模型依赖。") from None
    return slot.connections.public()


async def get_skill_engine(slot: SlotDep) -> SkillEngine:
    if slot.chat is not None:
        return slot.chat.runtime.skills
    cfg = slot.config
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


def _context_stats(slot: WorkspaceSlot, current: ContextSettings) -> dict:
    if slot.chat is not None:
        rt = slot.chat.runtime
        return {
            "active_stages": [s.name for s in rt.compaction.stages],
            "teammate_compaction_active": rt.team.compaction_engine is not None,
            "compact_tool_bound": any(t.name == "compact" for t in rt._base_tools),
            "memory": rt.memory.cache_stats(),
        }
    active_stages = [name for name, on in current.compaction.stages.items() if on]
    rec_count = 0
    ws = slot.entry.path
    if current.memory.mode != "off" and current.memory.repository == "markdown" and (ws / ".memory").is_dir():
        rec_count = len(MarkdownMemoryRepository(ws).list_records())
    return {
        "active_stages": active_stages,
        "teammate_compaction_active": bool(current.compaction.teammate_compaction and active_stages),
        "compact_tool_bound": bool(active_stages),
        "memory": {
            "enabled": current.memory.enable_turn_cache and current.memory.mode != "off",
            "hits": 0,
            "misses": 0,
            "revision": 0,
            "record_count": rec_count,
        },
    }


def _memory_records_list(slot: WorkspaceSlot, current: ContextSettings) -> list[dict[str, str]]:
    if slot.chat is not None:
        return slot.chat.runtime.memory.list_records()
    ws = slot.entry.path
    if current.memory.mode == "off" or current.memory.repository != "markdown" or not (ws / ".memory").is_dir():
        return []
    return MarkdownMemoryRepository(ws).list_records()


@router.get("/context-settings")
async def get_context_settings(slot: SlotDep) -> dict:
    current = slot.context_settings.load()
    return {
        "catalog": build_context_catalog(),
        "settings": current.model_dump(),
        "stats": _context_stats(slot, current),
    }


@router.post("/context-settings")
async def save_context_settings(body: ContextSettings, slot: SlotDep) -> dict:
    store = slot.context_settings
    chat = slot.chat
    try:
        if chat is None:
            saved = store.save(body)
        else:
            async with chat.operation():
                saved = store.save(body)
                chat.runtime.apply_context_settings(saved)
    except APIError:
        raise
    except ValueError as exc:
        raise APIError(422, "INVALID_CONTEXT_SETTINGS", str(exc)) from exc
    except OSError as exc:
        raise APIError(500, "CONTEXT_SETTINGS_WRITE_FAILED", "无法保存上下文工程配置，请检查工作区权限。") from exc
    return {
        "catalog": build_context_catalog(),
        "settings": saved.model_dump(),
        "stats": _context_stats(slot, saved),
    }


@router.post("/context-settings/reset")
async def reset_context_settings(_body: EmptyActionRequest, slot: SlotDep) -> dict:
    store = slot.context_settings
    chat = slot.chat
    if chat is None:
        defaults = store.reset()
    else:
        async with chat.operation():
            defaults = store.reset()
            chat.runtime.apply_context_settings(defaults)
    return {
        "catalog": build_context_catalog(),
        "settings": defaults.model_dump(),
        "stats": _context_stats(slot, defaults),
    }


@router.post("/memory/cache/clear")
async def clear_memory_cache(_body: EmptyActionRequest, slot: SlotDep) -> dict:
    current = slot.context_settings.load()
    if slot.chat is not None:
        slot.chat.runtime.memory.clear_cache()
    return {
        "cleared": True,
        "stats": _context_stats(slot, current),
    }


@router.get("/memory/records")
async def list_memory_records(slot: SlotDep) -> dict:
    current = slot.context_settings.load()
    return {
        "records": _memory_records_list(slot, current),
        "stats": _context_stats(slot, current),
    }


@router.post("/memory/delete")
async def delete_memory_record(body: DeleteMemoryRecordRequest, slot: SlotDep) -> dict:
    fname = body.filename.strip()
    if not fname:
        raise APIError(422, "INVALID_MEMORY_RECORD", "记忆文件名不能为空。")
    current = slot.context_settings.load()
    ws = slot.entry.path
    if slot.chat is not None:
        deleted = slot.chat.runtime.memory.delete_record(fname)
    elif current.memory.repository == "markdown" and current.memory.mode != "off" and (ws / ".memory").is_dir():
        deleted = MarkdownMemoryRepository(ws).delete_record(fname)
    else:
        deleted = False
    if not deleted:
        raise APIError(404, "MEMORY_NOT_FOUND", f"找不到记忆记录 '{fname}'。")
    return {
        "deleted": True,
        "records": _memory_records_list(slot, current),
        "stats": _context_stats(slot, current),
    }


@router.post("/memory/consolidate")
async def consolidate_memory(_body: EmptyActionRequest, slot: SlotDep) -> dict:
    chat = slot.chat
    if chat is None:
        raise APIError(503, "SETUP_REQUIRED", "请先配置模型和 API Key 后再执行记忆合并。")
    if chat.runtime.memory.mode == "off":
        raise APIError(422, "MEMORY_DISABLED", "长期记忆当前已关闭，无法执行合并。")
    current = slot.context_settings.load()
    async with chat.operation():
        try:
            count = await chat.runtime.memory.consolidate(force=True)
        except ValueError as exc:
            raise APIError(422, "CONSOLIDATE_FAILED", f"记忆合并校验未通过：{exc}") from exc
    return {
        "consolidated": count,
        "records": _memory_records_list(slot, current),
        "stats": _context_stats(slot, current),
    }


def _fallback_session_title(thread_id: str) -> str:
    if thread_id == "default":
        return "默认会话 (default)"
    return "新会话" if thread_id.startswith("web_") else thread_id


def _build_cron_snapshot(slot: WorkspaceSlot) -> dict:
    ws = slot.entry.path
    store_path = str(ws / ".scheduled_tasks.json")
    if slot.chat is not None:
        rt = slot.chat.runtime
        scheduler_running = rt.cron.is_running
        raw_jobs = rt.cron.list_jobs()
        is_queued = rt.cron.has_queued_event
        known_tids = rt.list_thread_ids()

        def lookup_title(tid: str) -> str:
            return rt.session_titles.get(tid) or _fallback_session_title(tid)
    else:
        scheduler_running = False
        titles_db = ws / ".agent" / "sessions.sqlite"
        offline_titles = SessionTitleStore(ws) if titles_db.is_file() else None
        raw_list = read_json_or_default(ws / ".scheduled_tasks.json", [])
        raw_jobs = []
        if isinstance(raw_list, list):
            for item in raw_list:
                if not isinstance(item, dict) or not {"id", "cron", "prompt"} <= item.keys():
                    continue
                try:
                    norm = validate_cron_expression(str(item["cron"]))
                except ValueError:
                    continue
                raw_jobs.append(
                    CronJob(
                        id=str(item["id"]),
                        cron=norm,
                        prompt=str(item["prompt"]),
                        recurring=bool(item.get("recurring", True)),
                        durable=bool(item.get("durable", True)),
                        thread_id=str(item.get("thread_id", "default")),
                        last_fired_minute=str(item.get("last_fired_minute", "")),
                        pending_delivery=bool(item.get("pending_delivery", False)),
                    )
                )

        def is_queued(_job_id: str) -> bool:
            return False

        known_tids = []

        def lookup_title(tid: str) -> str:
            saved = offline_titles.get(tid) if offline_titles is not None else None
            return saved or _fallback_session_title(tid)

    seen_tids: list[str] = []
    for tid in known_tids:
        if tid not in seen_tids:
            seen_tids.append(tid)
    for job in raw_jobs:
        if job.thread_id not in seen_tids:
            seen_tids.append(job.thread_id)
    if not seen_tids:
        seen_tids.append("default")

    sessions = [{"thread_id": tid, "title": lookup_title(tid)} for tid in seen_tids]

    items: list[dict] = []
    for job in raw_jobs:
        queued = is_queued(job.id)
        if job.pending_delivery:
            next_fire_at: str | None = None
            status = "pending_delivery"
        else:
            occ = next_cron_occurrence(job.cron)
            next_fire_at = occ.strftime("%Y-%m-%d %H:%M") if occ is not None else None
            status = "active" if scheduler_running else "paused"
        items.append(
            CronJobItem(
                id=job.id,
                cron=job.cron,
                cron_readable=describe_cron_expression(job.cron),
                prompt=job.prompt,
                recurring=job.recurring,
                durable=job.durable,
                thread_id=job.thread_id,
                thread_title=lookup_title(job.thread_id),
                last_fired_minute=job.last_fired_minute,
                next_fire_at=next_fire_at,
                pending_delivery=job.pending_delivery,
                queued_in_ingress=queued,
                status=status,
            ).model_dump()
        )

    items.sort(
        key=lambda r: (
            0 if r["pending_delivery"] else 1,
            r["next_fire_at"] or "9999-99-99 99:99",
            r["id"],
        )
    )
    return {
        "workspace_id": slot.entry.id,
        "workspace_name": slot.entry.name,
        "scheduler_running": scheduler_running,
        "store_path": store_path,
        "sessions": sessions,
        "jobs": items,
    }


@router.get("/crons")
async def list_crons(slot: SlotDep) -> dict:
    return _build_cron_snapshot(slot)


@router.post("/crons")
async def create_cron(body: CreateCronJobRequest, slot: SlotDep) -> dict:
    target_tid = body.thread_id.strip() or "default"
    try:
        if slot.chat is not None:
            job = slot.chat.runtime.cron.schedule(
                body.cron,
                body.prompt,
                recurring=body.recurring,
                durable=True,
                thread_id=target_tid,
            )
        else:
            ws = slot.config.resolved_workspace()
            temp_engine = CronEngine(ws, AstraBus(ws))
            job = temp_engine.schedule(
                body.cron,
                body.prompt,
                recurring=body.recurring,
                durable=True,
                thread_id=target_tid,
            )
    except ValueError as exc:
        raise APIError(422, "INVALID_CRON", f"定时任务配置无效：{exc}") from exc
    except OSError as exc:
        raise APIError(500, "CRON_WRITE_FAILED", "无法保存定时任务，请检查工作区权限。") from exc
    return {
        "created_id": job.id,
        **_build_cron_snapshot(slot),
    }


@router.post("/crons/cancel")
async def cancel_cron(body: CancelCronJobRequest, slot: SlotDep) -> dict:
    job_id = body.job_id.strip()
    if not job_id:
        raise APIError(422, "INVALID_CRON", "定时任务 ID 不能为空。")
    if slot.chat is not None:
        cancelled = slot.chat.runtime.cron.cancel(job_id)
    else:
        ws = slot.entry.path
        if (ws / ".scheduled_tasks.json").is_file():
            temp_engine = CronEngine(ws, AstraBus(ws))
            cancelled = temp_engine.cancel(job_id)
        else:
            cancelled = False
    if not cancelled:
        raise APIError(404, "CRON_NOT_FOUND", f"找不到定时任务 '{job_id}'。")
    return {
        "cancelled": True,
        **_build_cron_snapshot(slot),
    }
