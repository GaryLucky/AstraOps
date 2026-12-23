"""Workspace-scoped persistence and component catalog for Context Engineering (Memory & Compaction)."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from backend.app.agent.config import AstraConfig
from backend.app.agent.engines.compaction.engine import CompactionEngine
from backend.app.agent.engines.compaction.registry import (
    build_archiver_by_name,
    build_estimator_by_name,
    build_spill_store_by_name,
    get_registered_profile,
    list_registered_archivers,
    list_registered_estimators,
    list_registered_profiles,
    list_registered_spill_stores,
    list_registered_stages,
)
from backend.app.agent.engines.memory.documents import (
    InMemoryMemoryRepository,
    MarkdownMemoryRepository,
    NullMemoryRepository,
)
from backend.app.agent.engines.memory.engine import MemoryEngine
from backend.app.agent.engines.memory.filters import (
    DuplicateContentFilter,
    MemoryFilter,
    MemoryFilterChain,
    PersistentScopeFilter,
    TemporaryMarkerFilter,
)
from backend.app.agent.engines.memory.protocols import MemoryMode, MemoryRepository
from backend.app.infra.storage import atomic_write_json, read_json_or_default

MEMORY_FILTER_SPECS: tuple[dict[str, Any], ...] = (
    {
        "name": "persistent_scope",
        "label": "持久作用域校验 (PersistentScope)",
        "description": "仅允许 scope='persistent' 且类型合法的跨会话知识落盘",
        "default_enabled": True,
    },
    {
        "name": "temporary_marker",
        "label": "临时会话词拦截 (TemporaryMarker)",
        "description": "自动过滤含“本次会话 / 当前任务 / for now”等 19 个临时标记词的短期指令",
        "default_enabled": True,
    },
    {
        "name": "duplicate_content",
        "label": "重复内容去重 (DuplicateContent)",
        "description": "按标题 slug、归一化描述与正文拦截已存在的重复记忆",
        "default_enabled": True,
    },
)

MEMORY_MODE_SPECS: tuple[dict[str, str], ...] = (
    {
        "name": "hybrid",
        "label": "LLM 语义选目录 + 关键词兜底 (hybrid)",
        "description": "先由模型读取记忆目录做自然语言意图筛选，异常或为空时自动降级至本地关键词匹配",
    },
    {
        "name": "keyword",
        "label": "纯关键词字面匹配 (keyword)",
        "description": "仅使用本地中英文分词打分召回，0 毫秒延迟、零检索 LLM Token 开销",
    },
    {
        "name": "off",
        "label": "关闭长期记忆 (off)",
        "description": "切换为空对象模式，不注入记忆索引、不抽取新记忆、零磁盘读写",
    },
)

MEMORY_REPO_SPECS: tuple[dict[str, str], ...] = (
    {
        "name": "markdown",
        "label": "工作区 Markdown 仓库 (.memory/*.md)",
        "description": "持久化为 Frontmatter Markdown 文档并同步镜像至 LangGraph BaseStore",
    },
    {
        "name": "in_memory",
        "label": "进程内存临时仓库 (InMemory)",
        "description": "仅在当前服务进程内存中读写记忆，不写入 .memory 磁盘目录",
    },
    {
        "name": "null",
        "label": "空对象仓库 (NullRepository)",
        "description": "完全忽略读写请求，适用于压测或无状态会话",
    },
)


def build_context_catalog() -> dict[str, Any]:
    stages = list_registered_stages()
    return {
        "compaction": {
            "profiles": [p.to_public(stages) for p in list_registered_profiles()],
            "stages": [s.to_public() for s in stages],
            "estimators": [e.to_public() for e in list_registered_estimators()],
            "spill_stores": [s.to_public() for s in list_registered_spill_stores()],
            "archivers": [a.to_public() for a in list_registered_archivers()],
        },
        "memory": {
            "modes": list(MEMORY_MODE_SPECS),
            "repositories": list(MEMORY_REPO_SPECS),
            "filters": list(MEMORY_FILTER_SPECS),
        },
    }


class CompactionSettingsModel(BaseModel):
    model_config = ConfigDict(extra="forbid")

    profile: str = "full"
    stages: dict[str, bool] = Field(default_factory=dict)
    estimator: str = "char"
    spill_store: str = "file"
    archiver: str = "jsonl"
    context_limit: int = Field(default=50_000, ge=2_000, le=500_000)
    persist_threshold: int = Field(default=30_000, ge=500, le=200_000)
    keep_recent_tool_results: int = Field(default=3, ge=0, le=20)
    teammate_compaction: bool = True

    @model_validator(mode="after")
    def normalize(self) -> CompactionSettingsModel:
        registered_stages = list_registered_stages()
        valid_estimators = {e.name for e in list_registered_estimators()}
        valid_spills = {s.name for s in list_registered_spill_stores()}
        valid_archivers = {a.name for a in list_registered_archivers()}

        if self.estimator not in valid_estimators:
            raise ValueError(f"未知的预算估算器：{self.estimator}")
        if self.spill_store not in valid_spills:
            raise ValueError(f"未知的外溢存储策略：{self.spill_store}")
        if self.archiver not in valid_archivers:
            raise ValueError(f"未知的历史归档策略：{self.archiver}")

        profile_spec = get_registered_profile(self.profile)
        if self.profile != "custom" and profile_spec is None:
            raise ValueError(f"未知的压缩流水线预设：{self.profile}")

        base_map = (
            profile_spec.resolve_stage_map(registered_stages)
            if profile_spec is not None
            else {s.name: s.default_enabled for s in registered_stages}
        )
        merged: dict[str, bool] = {}
        for spec in registered_stages:
            if spec.name in self.stages:
                merged[spec.name] = bool(self.stages[spec.name])
            else:
                merged[spec.name] = base_map[spec.name]
        self.stages = merged

        # Auto-detect whether stage toggles match a registered profile or represent a custom mix
        matched_profile = next(
            (p.name for p in list_registered_profiles() if p.resolve_stage_map(registered_stages) == merged),
            None,
        )
        if self.profile == "custom" and matched_profile is not None:
            self.profile = matched_profile
        elif profile_spec is not None and profile_spec.resolve_stage_map(registered_stages) != merged:
            self.profile = "custom"
        return self


class MemorySettingsModel(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: MemoryMode = "hybrid"
    repository: Literal["markdown", "in_memory", "null"] = "markdown"
    enable_turn_cache: bool = True
    filters: dict[str, bool] = Field(default_factory=dict)
    recall_char_limit: int = Field(default=20_000, ge=1_000, le=100_000)
    consolidate_threshold: int = Field(default=10, ge=2, le=100)

    @model_validator(mode="after")
    def normalize(self) -> MemorySettingsModel:
        merged: dict[str, bool] = {}
        for spec in MEMORY_FILTER_SPECS:
            key = spec["name"]
            merged[key] = bool(self.filters[key]) if key in self.filters else bool(spec["default_enabled"])
        self.filters = merged
        if self.mode == "off":
            self.repository = "null"
        elif self.repository == "null" and self.mode != "off":
            # Keep user's explicit null repo choice valid without crashing
            pass
        return self


class ContextSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    compaction: CompactionSettingsModel = Field(default_factory=CompactionSettingsModel)
    memory: MemorySettingsModel = Field(default_factory=MemorySettingsModel)

    @classmethod
    def from_astra_config(cls, config: AstraConfig) -> ContextSettings:
        return cls(
            compaction=CompactionSettingsModel(
                profile=config.compaction_mode,
                context_limit=config.context_limit,
                persist_threshold=config.persist_threshold,
                keep_recent_tool_results=config.keep_recent_tool_results,
                teammate_compaction=config.compaction_mode != "off",
            ),
            memory=MemorySettingsModel(
                mode=config.memory_mode,
                repository="null" if config.memory_mode == "off" else "markdown",
            ),
        )


def instantiate_compaction_engine(
    settings: CompactionSettingsModel,
    workspace: Path,
    *,
    model: Any = None,
    event_bus: Any = None,
) -> tuple[CompactionEngine, CompactionEngine | None]:
    estimator = build_estimator_by_name(settings.estimator)
    spill_store = build_spill_store_by_name(settings.spill_store, workspace)
    archiver = build_archiver_by_name(settings.archiver, workspace)

    any_enabled = any(settings.stages.values())
    effective_profile: Literal["full", "fast_no_llm", "off"] = (
        "off"
        if not any_enabled
        else ("fast_no_llm" if settings.profile == "fast_no_llm" else "full")
    )

    engine = CompactionEngine(
        workspace,
        model=model,
        event_bus=event_bus,
        context_limit=settings.context_limit,
        persist_threshold=settings.persist_threshold,
        keep_recent_tool_results=settings.keep_recent_tool_results,
        profile=effective_profile,
        estimator=estimator,
        spill_store=spill_store,
        archiver=archiver,
        stages=[],
    )
    for spec in list_registered_stages():
        if settings.stages.get(spec.name, spec.default_enabled):
            engine.register_stage(spec.factory(engine))

    teammate_engine = None
    if settings.teammate_compaction and any_enabled:
        teammate_engine = CompactionEngine.from_profile(
            "fast_no_llm",
            workspace,
            event_bus=event_bus,
            context_limit=settings.context_limit,
            persist_threshold=settings.persist_threshold,
            keep_recent_tool_results=settings.keep_recent_tool_results,
            estimator=build_estimator_by_name(settings.estimator),
        )
    return engine, teammate_engine


def instantiate_memory_engine(
    settings: MemorySettingsModel,
    workspace: Path,
    *,
    model: Any = None,
    event_bus: Any = None,
    previous_repository: MemoryRepository | None = None,
) -> MemoryEngine:
    repo: MemoryRepository
    if settings.mode == "off" or settings.repository == "null":
        repo = NullMemoryRepository(workspace)
    elif settings.repository == "in_memory":
        # Preserve existing in-memory records across live setting tweaks if already using InMemory!
        if isinstance(previous_repository, InMemoryMemoryRepository):
            repo = previous_repository
        else:
            repo = InMemoryMemoryRepository(workspace)
    else:
        repo = MarkdownMemoryRepository(workspace)

    active_filters: list[MemoryFilter] = []
    if settings.filters.get("persistent_scope", True):
        active_filters.append(PersistentScopeFilter())
    if settings.filters.get("temporary_marker", True):
        active_filters.append(TemporaryMarkerFilter())
    if settings.filters.get("duplicate_content", True):
        active_filters.append(DuplicateContentFilter())

    return MemoryEngine(
        workspace,
        model=model,
        event_bus=event_bus,
        recall_char_limit=settings.recall_char_limit,
        consolidate_threshold=settings.consolidate_threshold,
        mode=settings.mode,
        repository=repo,
        filter_chain=MemoryFilterChain(active_filters),
        enable_turn_cache=settings.enable_turn_cache,
    )


class ContextSettingsStore:
    """Persist workspace-scoped ContextSettings in `.agent/context-settings.json`."""

    def __init__(self, defaults: AstraConfig) -> None:
        self.defaults = defaults
        self.workspace = defaults.workspace.resolve()
        self.path = self.workspace / ".agent" / "context-settings.json"

    def has_saved_override(self) -> bool:
        return self.path.is_file()

    def default_settings(self) -> ContextSettings:
        return ContextSettings.from_astra_config(self.defaults)

    def load(self) -> ContextSettings:
        raw = read_json_or_default(self.path, None)
        if not isinstance(raw, dict):
            return self.default_settings()
        try:
            return ContextSettings.model_validate(raw)
        except Exception:
            return self.default_settings()

    def save(self, settings: ContextSettings) -> ContextSettings:
        validated = ContextSettings.model_validate(settings.model_dump())
        atomic_write_json(self.path, validated.model_dump())
        return validated

    def reset(self) -> ContextSettings:
        if self.path.is_file():
            self.path.unlink(missing_ok=True)
        return self.default_settings()
