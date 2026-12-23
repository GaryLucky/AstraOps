"""Extensible component registry for CompactionEngine stages, profiles, estimators, and stores.

Registering a new `StageSpec` or `ProfileSpec` here automatically exposes it in both the
runtime factory and the `/api/v1/context-settings` frontend configuration catalog without
modifying Vue UI code.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from backend.app.agent.engines.compaction.estimators import (
    CharBudgetEstimator,
    WeightedTokenEstimator,
)
from backend.app.agent.engines.compaction.protocols import (
    BudgetEstimator,
    CompactionStage,
    SpillStore,
    TranscriptArchiver,
)
from backend.app.agent.engines.compaction.stages import (
    ArchiveSnipStage,
    HistorySummaryStage,
    LargeOutputSpillStage,
    MicroCompactToolStage,
    ProportionalFitStage,
)
from backend.app.agent.engines.compaction.stores import (
    FileSpillStore,
    InMemorySpillStore,
    JsonlTranscriptArchiver,
    NoOpTranscriptArchiver,
)

if TYPE_CHECKING:
    from backend.app.agent.engines.compaction.engine import CompactionEngine


@dataclass(frozen=True)
class StageSpec:
    name: str
    label: str
    description: str
    order: int
    factory: Callable[[CompactionEngine], CompactionStage]
    requires_llm: bool = False
    default_enabled: bool = True

    def to_public(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "label": self.label,
            "description": self.description,
            "order": self.order,
            "requires_llm": self.requires_llm,
            "default_enabled": self.default_enabled,
        }


@dataclass(frozen=True)
class ProfileSpec:
    name: str
    label: str
    description: str
    enabled_stages: frozenset[str] | None  # None = all default_enabled stages; empty = off
    exclude_llm_stages: bool = False

    def resolve_stage_map(self, stages: list[StageSpec]) -> dict[str, bool]:
        if self.enabled_stages is not None:
            return {s.name: (s.name in self.enabled_stages) for s in stages}
        return {
            s.name: (False if (self.exclude_llm_stages and s.requires_llm) else s.default_enabled)
            for s in stages
        }

    def to_public(self, stages: list[StageSpec]) -> dict[str, Any]:
        return {
            "name": self.name,
            "label": self.label,
            "description": self.description,
            "stages": self.resolve_stage_map(stages),
        }


@dataclass(frozen=True)
class ComponentOptionSpec:
    name: str
    label: str
    description: str
    factory: Callable[..., Any]

    def to_public(self) -> dict[str, str]:
        return {
            "name": self.name,
            "label": self.label,
            "description": self.description,
        }


_STAGES: dict[str, StageSpec] = {}
_PROFILES: dict[str, ProfileSpec] = {}
_ESTIMATORS: dict[str, ComponentOptionSpec] = {}
_SPILL_STORES: dict[str, ComponentOptionSpec] = {}
_ARCHIVERS: dict[str, ComponentOptionSpec] = {}


def register_compaction_stage(spec: StageSpec) -> None:
    _STAGES[spec.name] = spec


def unregister_compaction_stage(name: str) -> bool:
    return _STAGES.pop(name, None) is not None


def list_registered_stages() -> list[StageSpec]:
    return sorted(_STAGES.values(), key=lambda item: (item.order, item.name))


def register_compaction_profile(
    name: str,
    label: str,
    description: str,
    enabled_stages: set[str] | frozenset[str] | None = None,
    *,
    exclude_llm_stages: bool = False,
) -> None:
    _PROFILES[name] = ProfileSpec(
        name=name,
        label=label,
        description=description,
        enabled_stages=frozenset(enabled_stages) if enabled_stages is not None else None,
        exclude_llm_stages=exclude_llm_stages,
    )


def list_registered_profiles() -> list[ProfileSpec]:
    return list(_PROFILES.values())


def get_registered_profile(name: str) -> ProfileSpec | None:
    return _PROFILES.get(name)


def register_budget_estimator(
    name: str, label: str, description: str, factory: Callable[[], BudgetEstimator]
) -> None:
    _ESTIMATORS[name] = ComponentOptionSpec(name, label, description, factory)


def list_registered_estimators() -> list[ComponentOptionSpec]:
    return list(_ESTIMATORS.values())


def build_estimator_by_name(name: str) -> BudgetEstimator:
    spec = _ESTIMATORS.get(name) or _ESTIMATORS["char"]
    return spec.factory()


def register_spill_store(
    name: str, label: str, description: str, factory: Callable[[Path], SpillStore]
) -> None:
    _SPILL_STORES[name] = ComponentOptionSpec(name, label, description, factory)


def list_registered_spill_stores() -> list[ComponentOptionSpec]:
    return list(_SPILL_STORES.values())


def build_spill_store_by_name(name: str, workspace: Path) -> SpillStore:
    spec = _SPILL_STORES.get(name) or _SPILL_STORES["file"]
    return spec.factory(workspace)


def register_transcript_archiver(
    name: str, label: str, description: str, factory: Callable[[Path], TranscriptArchiver]
) -> None:
    _ARCHIVERS[name] = ComponentOptionSpec(name, label, description, factory)


def list_registered_archivers() -> list[ComponentOptionSpec]:
    return list(_ARCHIVERS.values())


def build_archiver_by_name(name: str, workspace: Path) -> TranscriptArchiver:
    spec = _ARCHIVERS.get(name) or _ARCHIVERS["jsonl"]
    return spec.factory(workspace)


# --- Built-in registrations ---

register_compaction_stage(
    StageSpec(
        name="large_output_spill",
        label="大工具结果外溢",
        description="单条工具输出超出阈值时落盘外溢，上下文仅保留头尾预览",
        order=10,
        requires_llm=False,
        default_enabled=True,
        factory=lambda eng: LargeOutputSpillStage(eng.spill_store),
    )
)
register_compaction_stage(
    StageSpec(
        name="archive_snip",
        label="旧归档锚点剪枝",
        description="存在多次历史摘要归档时，自动裁掉最新归档点之前的冗余旧消息",
        order=20,
        requires_llm=False,
        default_enabled=True,
        factory=lambda _eng: ArchiveSnipStage(),
    )
)
register_compaction_stage(
    StageSpec(
        name="micro_compact_tools",
        label="旧工具结果单行折叠",
        description="总预算超限时将较早的工具返回折叠为单行摘要，保护最近 N 条完整输出",
        order=30,
        requires_llm=False,
        default_enabled=True,
        factory=lambda _eng: MicroCompactToolStage(),
    )
)
register_compaction_stage(
    StageSpec(
        name="proportional_fit_tools",
        label="近期大输出头尾裁剪",
        description="折叠旧工具后仍超限时，对近期超大工具输出执行前 500 + 后 200 裁剪",
        order=40,
        requires_llm=False,
        default_enabled=True,
        factory=lambda _eng: ProportionalFitStage(),
    )
)
register_compaction_stage(
    StageSpec(
        name="history_summary",
        label="全文归档与 LLM 历史摘要",
        description="前序阶段仍超限时归档完整对话，调用模型生成结构化摘要并保持工具调用配对",
        order=50,
        requires_llm=True,
        default_enabled=True,
        factory=lambda eng: HistorySummaryStage(
            eng.archiver, model=eng.model, event_bus=eng.event_bus
        ),
    )
)

register_compaction_profile(
    name="full",
    label="完整 5 级流水线",
    description="依次执行本地外溢/剪枝/折叠/裁剪，仍超限时启用 LLM 摘要归档（主 Agent 推荐）",
    enabled_stages=None,
)
register_compaction_profile(
    name="fast_no_llm",
    label="快速本地裁剪（无 LLM）",
    description="仅执行所有非 LLM 本地压缩阶段，零额外模型延迟与 Token 开销",
    enabled_stages=None,
    exclude_llm_stages=True,
)
register_compaction_profile(
    name="off",
    label="关闭自动压缩",
    description="停用全部压缩阶段并移除手动 compact 工具",
    enabled_stages=frozenset(),
)

register_budget_estimator(
    "char",
    "字符长度估算器 (CharBudget)",
    "按消息序列化字符数 + 16 帧开销统计预算（默认兼容模式）",
    lambda: CharBudgetEstimator(),
)
register_budget_estimator(
    "weighted_token",
    "中英文加权 Token 估算器 (WeightedToken)",
    "按中文约 1.5 字/Token、英文与代码约 3.8 字符/Token 折算近似预算",
    lambda: WeightedTokenEstimator(),
)

register_spill_store(
    "file",
    "工作区文件落盘 (.task_outputs)",
    "将超长工具输出保存至 .task_outputs/tool-results/ 供模型按需回查",
    lambda ws: FileSpillStore(ws),
)
register_spill_store(
    "in_memory",
    "纯内存外溢存储 (InMemory)",
    "仅在进程内存中暂存大输出，不在工作区写入临时结果文件",
    lambda _ws: InMemorySpillStore(),
)

register_transcript_archiver(
    "jsonl",
    "JSONL 对话归档 (.transcripts)",
    "执行历史摘要前将完整对话写入 .transcripts/transcript_*.jsonl",
    lambda ws: JsonlTranscriptArchiver(ws),
)
register_transcript_archiver(
    "noop",
    "不落盘归档 (NoOp)",
    "摘要压缩时不向磁盘写入 .transcripts 历史快照文件",
    lambda _ws: NoOpTranscriptArchiver(),
)
