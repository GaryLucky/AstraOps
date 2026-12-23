"""Protocols and execution context for the componentized CompactionEngine pipeline."""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol, runtime_checkable

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import BaseMessage

ARCHIVE_PREFIX = "[Context Summary Archive]"
PERSISTED_MARKER = "[Persisted large tool output:"
CompactionProfile = Literal["full", "fast_no_llm", "off"]


@runtime_checkable
class BudgetEstimator(Protocol):
    """Strategy interface for estimating message and conversation context cost."""

    def estimate_message(self, message: BaseMessage) -> int: ...

    def estimate_messages(self, messages: Sequence[BaseMessage]) -> int: ...


@runtime_checkable
class SpillStore(Protocol):
    """Strategy interface for spilling oversized tool outputs out of prompt context."""

    def spill(self, tool_call_id: str, content: str) -> str: ...


@runtime_checkable
class TranscriptArchiver(Protocol):
    """Strategy interface for archiving full message transcripts prior to summarization."""

    def archive(self, messages: Sequence[BaseMessage]) -> Path | None: ...


@dataclass
class CompactionContext:
    """Per-invocation context shared across the CompactionStage chain."""

    workspace: Path
    estimator: BudgetEstimator
    active_request: str = ""
    context_limit: int = 50_000
    reserved_budget: int = 0
    persist_threshold: int = 30_000
    keep_recent_tool_results: int = 3
    target_ratio: float = 0.8
    min_effective_limit: int = 240

    @property
    def effective_limit(self) -> int:
        if self.reserved_budget <= 0:
            return max(1, self.context_limit)
        floor = min(self.context_limit, self.min_effective_limit)
        return max(floor, self.context_limit - self.reserved_budget)

    @property
    def target_budget(self) -> int:
        return max(1, int(self.effective_limit * self.target_ratio))

    def estimate(self, messages: Sequence[BaseMessage]) -> int:
        return self.estimator.estimate_messages(messages)

    def over_budget(self, messages: Sequence[BaseMessage]) -> bool:
        return self.estimate(messages) > self.effective_limit


@runtime_checkable
class CompactionStage(Protocol):
    """Chain-of-Responsibility stage transforming a message list toward budget compliance."""

    name: str

    async def apply(self, messages: list[BaseMessage], ctx: CompactionContext) -> list[BaseMessage]: ...


@runtime_checkable
class ModelAwareComponent(Protocol):
    """Mixin protocol for stages/strategies holding a hot-swappable chat model."""

    def set_model(self, model: BaseChatModel | None) -> None: ...
