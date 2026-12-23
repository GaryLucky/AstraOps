"""Protocols and domain constants for the componentized MemoryEngine."""
from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal, Protocol, runtime_checkable

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import BaseMessage
from langgraph.store.base import BaseStore

MEMORY_TYPES = ("user", "feedback", "project", "reference")
MemoryMode = Literal["hybrid", "keyword", "off"]


@runtime_checkable
class MemoryRepository(Protocol):
    """Persistence strategy for durable memory records and LangGraph BaseStore sync."""

    @property
    def memory_dir(self) -> Path: ...

    @property
    def index_path(self) -> Path: ...

    @property
    def revision(self) -> int: ...

    @property
    def store(self) -> BaseStore: ...

    def list_records(self) -> list[dict[str, str]]: ...

    def read_index(self) -> str: ...

    def read_record(self, filename: str) -> str | None: ...

    def write_record(self, name: str, mem_type: str, description: str, body: str) -> Path: ...

    def delete_record(self, filename: str) -> bool: ...

    def replace_records(
        self, records: list[dict[str, str]], consolidated: list[dict[str, str]]
    ) -> None: ...

    def rebuild_index(self) -> None: ...


@runtime_checkable
class MemoryFilter(Protocol):
    """Single validation/deduplication rule in the memory admission chain."""

    def accept(self, candidate: dict[str, Any], existing: Sequence[dict[str, str]]) -> bool: ...


@runtime_checkable
class MemoryRetriever(Protocol):
    """Strategy interface selecting relevant memory record filenames for a turn."""

    async def select(
        self,
        records: list[dict[str, str]],
        messages: Sequence[BaseMessage | dict[str, Any]],
        *,
        max_items: int = 5,
    ) -> list[str]: ...


@runtime_checkable
class MemoryExtractor(Protocol):
    """Strategy interface extracting durable memory candidates at turn completion."""

    async def extract(
        self,
        messages: Sequence[BaseMessage | dict[str, Any]],
        existing: list[dict[str, str]],
    ) -> list[dict[str, str]]: ...


@runtime_checkable
class MemoryConsolidator(Protocol):
    """Strategy interface merging and deduplicating memory records past threshold."""

    async def consolidate(self, repository: MemoryRepository) -> int: ...


@runtime_checkable
class ModelAwareMemoryComponent(Protocol):
    """Mixin protocol for memory strategies holding a hot-swappable chat model."""

    def set_model(self, model: BaseChatModel | None) -> None: ...
