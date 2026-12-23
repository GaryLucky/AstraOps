"""CompactionEngine: Facade & Pipeline Runner over pluggable CompactionStage components."""
from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import BaseMessage
from langchain_core.tools import BaseTool, tool

from backend.app.agent.engines.bus.events import EventBus
from backend.app.agent.engines.compaction.estimators import CharBudgetEstimator
from backend.app.agent.engines.compaction.protocols import (
    ARCHIVE_PREFIX,
    PERSISTED_MARKER,
    BudgetEstimator,
    CompactionContext,
    CompactionProfile,
    CompactionStage,
    ModelAwareComponent,
    SpillStore,
    TranscriptArchiver,
)
from backend.app.agent.engines.compaction.stages import (
    ArchiveSnipStage,
    HistorySummaryStage,
    LargeOutputSpillStage,
    MicroCompactToolStage,
    ProportionalFitStage,
    safe_tail_boundary,
)
from backend.app.agent.engines.compaction.stores import (
    FileSpillStore,
    JsonlTranscriptArchiver,
    NoOpTranscriptArchiver,
)


class _EstimateSizeDescriptor:
    """Supports both `CompactionEngine.estimate_size(msgs)` and instance-level custom estimators."""

    def __get__(self, instance: CompactionEngine | None, owner: type[CompactionEngine]) -> Any:
        if instance is None:
            default_est = CharBudgetEstimator()
            return default_est.estimate_messages
        return instance.estimator.estimate_messages


def _messages_changed(before: Sequence[BaseMessage], after: Sequence[BaseMessage]) -> bool:
    if len(before) != len(after):
        return True
    return any(
        type(a) is not type(b) or a.content != b.content or a.id != b.id
        for a, b in zip(before, after)
    )


class CompactionEngine:
    """Configurable Chain-of-Responsibility context compaction facade.

    Preserves 100% of the legacy 5-tier public API while delegating every concern
    to pluggable `BudgetEstimator`, `SpillStore`, `TranscriptArchiver`, and `CompactionStage` objects.
    """

    estimate_size = _EstimateSizeDescriptor()

    def __init__(
        self,
        workspace: Path,
        *,
        model: BaseChatModel | None = None,
        event_bus: EventBus | None = None,
        context_limit: int = 50_000,
        persist_threshold: int = 30_000,
        keep_recent_tool_results: int = 3,
        profile: CompactionProfile = "full",
        estimator: BudgetEstimator | None = None,
        spill_store: SpillStore | None = None,
        archiver: TranscriptArchiver | None = None,
        stages: Sequence[CompactionStage] | None = None,
    ) -> None:
        self.workspace = workspace.resolve()
        self.transcripts_dir = self.workspace / ".transcripts"
        self.tool_results_dir = self.workspace / ".task_outputs" / "tool-results"
        self._model = model
        self.event_bus = event_bus
        self.context_limit = context_limit
        self.persist_threshold = persist_threshold
        self.keep_recent_tool_results = keep_recent_tool_results
        self.profile: CompactionProfile = profile

        self.estimator: BudgetEstimator = estimator or CharBudgetEstimator()
        self.spill_store: SpillStore = spill_store or FileSpillStore(self.workspace)
        self.archiver: TranscriptArchiver = archiver or (
            NoOpTranscriptArchiver() if profile == "off" else JsonlTranscriptArchiver(self.workspace)
        )

        self._spill_stage = LargeOutputSpillStage(self.spill_store)
        self._snip_stage = ArchiveSnipStage()
        self._micro_stage = MicroCompactToolStage()
        self._fit_stage = ProportionalFitStage()
        self._summary_stage = HistorySummaryStage(
            self.archiver, model=self._model, event_bus=self.event_bus
        )

        if stages is not None:
            self._stages: list[CompactionStage] = list(stages)
        else:
            self._stages = self._default_stages_for_profile(profile)

    def _default_stages_for_profile(self, profile: CompactionProfile) -> list[CompactionStage]:
        if profile == "off":
            return []
        if profile == "fast_no_llm":
            return [
                self._spill_stage,
                self._snip_stage,
                self._micro_stage,
                self._fit_stage,
            ]
        return [
            self._spill_stage,
            self._snip_stage,
            self._micro_stage,
            self._fit_stage,
            self._summary_stage,
        ]

    @classmethod
    def from_profile(
        cls,
        profile: CompactionProfile,
        workspace: Path,
        *,
        model: BaseChatModel | None = None,
        event_bus: EventBus | None = None,
        context_limit: int = 50_000,
        persist_threshold: int = 30_000,
        keep_recent_tool_results: int = 3,
        estimator: BudgetEstimator | None = None,
    ) -> CompactionEngine:
        return cls(
            workspace,
            model=model if profile == "full" else None,
            event_bus=event_bus,
            context_limit=context_limit,
            persist_threshold=persist_threshold,
            keep_recent_tool_results=keep_recent_tool_results,
            profile=profile,
            estimator=estimator,
        )

    @property
    def model(self) -> BaseChatModel | None:
        return self._model

    @model.setter
    def model(self, value: BaseChatModel | None) -> None:
        self._model = value
        self._summary_stage.set_model(value)
        for stage in self._stages:
            if isinstance(stage, ModelAwareComponent):
                stage.set_model(value)

    @property
    def stages(self) -> tuple[CompactionStage, ...]:
        return tuple(self._stages)

    def register_stage(self, stage: CompactionStage, *, index: int | None = None) -> None:
        if isinstance(stage, ModelAwareComponent) and self._model is not None:
            stage.set_model(self._model)
        if index is None:
            self._stages.append(stage)
        else:
            self._stages.insert(index, stage)

    def replace_stage(self, name: str, replacement: CompactionStage) -> bool:
        if isinstance(replacement, ModelAwareComponent) and self._model is not None:
            replacement.set_model(self._model)
        for idx, existing in enumerate(self._stages):
            if existing.name == name:
                self._stages[idx] = replacement
                return True
        return False

    def remove_stage(self, name: str) -> bool:
        before = len(self._stages)
        self._stages = [stage for stage in self._stages if stage.name != name]
        return len(self._stages) < before

    def make_context(self, active_request: str = "", *, reserved_budget: int = 0) -> CompactionContext:
        return CompactionContext(
            workspace=self.workspace,
            estimator=self.estimator,
            active_request=active_request,
            context_limit=self.context_limit,
            reserved_budget=max(0, reserved_budget),
            persist_threshold=self.persist_threshold,
            keep_recent_tool_results=self.keep_recent_tool_results,
        )

    # --- Legacy / direct stage facade methods ---

    def persist_large_outputs(self, messages: list[BaseMessage]) -> list[BaseMessage]:
        return self._spill_stage.spill_messages(messages, self.persist_threshold)

    def snip_compact(self, messages: list[BaseMessage]) -> list[BaseMessage]:
        return self._snip_stage.snip(messages)

    def micro_compact(self, messages: list[BaseMessage], target_chars: int) -> list[BaseMessage]:
        return self._micro_stage.compact(messages, target_chars, self.make_context())

    def fit_tool_results(self, messages: list[BaseMessage], target_chars: int) -> list[BaseMessage]:
        return self._fit_stage.fit(messages, target_chars, self.make_context())

    def write_transcript(self, messages: list[BaseMessage]) -> Path:
        archived = self.archiver.archive(messages)
        if archived is not None:
            return archived
        return JsonlTranscriptArchiver(self.workspace).archive(messages)

    @staticmethod
    def _safe_tail_boundary(messages: list[BaseMessage], keep_tail: int = 4) -> list[BaseMessage]:
        return safe_tail_boundary(messages, keep_tail=keep_tail)

    async def compact_history(
        self, messages: list[BaseMessage], active_request: str = ""
    ) -> list[BaseMessage]:
        if self.profile == "off":
            return list(messages)
        return await self._summary_stage.summarize(
            messages, workspace=self.workspace, active_request=active_request
        )

    async def reactive_compact(
        self, messages: list[BaseMessage], active_request: str = ""
    ) -> list[BaseMessage]:
        """Emergency compaction triggered on prompt_too_long errors."""
        if self.profile == "off":
            return list(messages)
        step1 = self.persist_large_outputs(messages)
        step2 = self.fit_tool_results(step1, max(4_000, self.context_limit // 2))
        if self.profile == "fast_no_llm":
            return self.micro_compact(step2, max(2_000, self.context_limit // 2))
        return await self.compact_history(step2, active_request)

    async def prepare_messages(
        self,
        messages: list[BaseMessage],
        active_request: str = "",
        *,
        reserved_budget: int = 0,
    ) -> tuple[list[BaseMessage], bool]:
        """Execute the configured CompactionStage chain; returns (processed_messages, was_mutated)."""
        if not self._stages:
            return list(messages), False
        ctx = self.make_context(active_request=active_request, reserved_budget=reserved_budget)
        current = list(messages)
        applied_stages: list[str] = []
        for stage in self._stages:
            next_msgs = await stage.apply(current, ctx)
            if _messages_changed(current, next_msgs):
                applied_stages.append(stage.name)
            current = next_msgs
        mutated = _messages_changed(messages, current)
        if mutated and applied_stages and self.event_bus is not None:
            await self.event_bus.apublish(
                "compaction.pipeline",
                {
                    "stages": applied_stages,
                    "before_count": len(messages),
                    "after_count": len(current),
                    "budget_used": ctx.estimate(current),
                    "effective_limit": ctx.effective_limit,
                },
                source="compaction",
                ephemeral=True,
            )
        return current, mutated

    def build_compact_tool(self) -> BaseTool | None:
        """Expose the manual `compact` tool only when history compaction is enabled."""
        if self.profile == "off":
            return None

        @tool
        def compact() -> str:
            """Request immediate conversation history compaction after this turn completes."""
            return "[Compaction requested. Completed turn will be summarized.]"

        return compact
