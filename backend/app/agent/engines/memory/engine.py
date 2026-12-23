"""MemoryEngine: Composition facade uniting Repository, Retriever, FilterChain, Extractor, and Consolidator."""
from __future__ import annotations

from collections.abc import Sequence
import json
from pathlib import Path
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import BaseMessage
from langgraph.store.base import BaseStore

from backend.app.agent.engines.bus.events import EventBus
from backend.app.agent.engines.memory.documents import (
    MarkdownMemoryRepository,
    NullMemoryRepository,
)
from backend.app.agent.engines.memory.filters import (
    TEMPORARY_MEMORY_MARKERS,
    MemoryFilterChain,
    validate_memory_record,
)
from backend.app.agent.engines.memory.lifecycle import (
    LLMMemoryConsolidator,
    LLMMemoryExtractor,
    NullMemoryConsolidator,
    NullMemoryExtractor,
)
from backend.app.agent.engines.memory.protocols import (
    MemoryConsolidator,
    MemoryExtractor,
    MemoryMode,
    MemoryRepository,
    MemoryRetriever,
    ModelAwareMemoryComponent,
)
from backend.app.agent.engines.memory.retrievers import (
    KeywordMemoryRetriever,
    LLMRerankRetriever,
    NullMemoryRetriever,
    TurnCachedRetriever,
    keyword_select_records,
    recent_user_query,
)


class MemoryEngine:
    """Componentized durable memory facade using Strategy + Decorator + Null Object composition."""

    def __init__(
        self,
        workspace: Path,
        *,
        model: BaseChatModel | None = None,
        event_bus: EventBus | None = None,
        recall_char_limit: int = 20000,
        consolidate_threshold: int = 10,
        consolidate_input_limit: int = 20000,
        mode: MemoryMode = "hybrid",
        repository: MemoryRepository | None = None,
        retriever: MemoryRetriever | None = None,
        extractor: MemoryExtractor | None = None,
        consolidator: MemoryConsolidator | None = None,
        filter_chain: MemoryFilterChain | None = None,
        enable_turn_cache: bool = True,
    ) -> None:
        self.workspace = workspace.resolve()
        self._model = model
        self.event_bus = event_bus
        self.recall_char_limit = recall_char_limit
        self._consolidate_threshold = consolidate_threshold
        self._consolidate_input_limit = consolidate_input_limit
        self.mode: MemoryMode = mode
        self.filter_chain = filter_chain or MemoryFilterChain()

        if repository is not None:
            self.repository: MemoryRepository = repository
        elif mode == "off":
            self.repository = NullMemoryRepository(self.workspace)
        else:
            self.repository = MarkdownMemoryRepository(self.workspace)

        if retriever is not None:
            base_retriever = retriever
        elif mode == "off":
            base_retriever = NullMemoryRetriever()
        elif mode == "keyword":
            base_retriever = KeywordMemoryRetriever()
        else:
            base_retriever = LLMRerankRetriever(self._model, fallback=KeywordMemoryRetriever())

        if enable_turn_cache and mode != "off" and not isinstance(base_retriever, TurnCachedRetriever):
            self.retriever: MemoryRetriever = TurnCachedRetriever(
                base_retriever, revision_getter=lambda: self.repository.revision
            )
        else:
            self.retriever = base_retriever

        if extractor is not None:
            self.extractor: MemoryExtractor = extractor
        elif mode == "off":
            self.extractor = NullMemoryExtractor()
        else:
            self.extractor = LLMMemoryExtractor(self._model, filter_chain=self.filter_chain)

        if consolidator is not None:
            self.consolidator: MemoryConsolidator = consolidator
        elif mode == "off":
            self.consolidator = NullMemoryConsolidator()
        else:
            self.consolidator = LLMMemoryConsolidator(
                self._model,
                consolidate_threshold=self._consolidate_threshold,
                consolidate_input_limit=self._consolidate_input_limit,
            )

    @classmethod
    def from_mode(
        cls,
        mode: MemoryMode,
        workspace: Path,
        *,
        model: BaseChatModel | None = None,
        event_bus: EventBus | None = None,
        recall_char_limit: int = 20000,
        consolidate_threshold: int = 10,
        consolidate_input_limit: int = 20000,
    ) -> MemoryEngine:
        return cls(
            workspace,
            model=model,
            event_bus=event_bus,
            recall_char_limit=recall_char_limit,
            consolidate_threshold=consolidate_threshold,
            consolidate_input_limit=consolidate_input_limit,
            mode=mode,
        )

    @property
    def model(self) -> BaseChatModel | None:
        return self._model

    @model.setter
    def model(self, value: BaseChatModel | None) -> None:
        self._model = value
        for comp in (self.retriever, self.extractor, self.consolidator):
            if isinstance(comp, ModelAwareMemoryComponent):
                comp.set_model(value)

    @property
    def consolidate_threshold(self) -> int:
        return self._consolidate_threshold

    @consolidate_threshold.setter
    def consolidate_threshold(self, value: int) -> None:
        self._consolidate_threshold = value
        if isinstance(self.consolidator, LLMMemoryConsolidator):
            self.consolidator.consolidate_threshold = value

    @property
    def consolidate_input_limit(self) -> int:
        return self._consolidate_input_limit

    @consolidate_input_limit.setter
    def consolidate_input_limit(self, value: int) -> None:
        self._consolidate_input_limit = value
        if isinstance(self.consolidator, LLMMemoryConsolidator):
            self.consolidator.consolidate_input_limit = value

    # --- Repository forwarding properties & methods ---

    @property
    def memory_dir(self) -> Path:
        return self.repository.memory_dir

    @property
    def index_path(self) -> Path:
        return self.repository.index_path

    @property
    def store(self) -> BaseStore:
        return self.repository.store

    def list_records(self) -> list[dict[str, str]]:
        return self.repository.list_records()

    def read_index(self) -> str:
        return self.repository.read_index()

    def read_record(self, filename: str) -> str | None:
        return self.repository.read_record(filename)

    def write_record(self, name: str, mem_type: str, description: str, body: str) -> Path:
        return self.repository.write_record(name, mem_type, description, body)

    def delete_record(self, filename: str) -> bool:
        return self.repository.delete_record(filename)

    def rebuild_index(self) -> None:
        self.repository.rebuild_index()

    def clear_cache(self) -> None:
        if isinstance(self.retriever, TurnCachedRetriever):
            self.retriever.invalidate()

    def cache_stats(self) -> dict[str, int | bool]:
        cached = self.retriever if isinstance(self.retriever, TurnCachedRetriever) else None
        return {
            "enabled": cached is not None,
            "hits": cached.hits if cached is not None else 0,
            "misses": cached.misses if cached is not None else 0,
            "revision": self.repository.revision,
            "record_count": len(self.repository.list_records()),
        }

    # --- Static helpers preserved for backward compatibility ---

    @staticmethod
    def should_store(candidate: dict[str, Any], existing: list[dict[str, str]]) -> bool:
        return MemoryFilterChain().accept(candidate, existing)

    @staticmethod
    def validate_record(raw: Any, *, require_scope: bool = False) -> dict[str, str] | None:
        return validate_memory_record(raw, require_scope=require_scope)

    @staticmethod
    def keyword_select(records: list[dict[str, str]], query: str, max_items: int = 5) -> list[str]:
        return keyword_select_records(records, query, max_items=max_items)

    @staticmethod
    def _recent_user_query(messages: Sequence[BaseMessage | dict[str, Any]], max_turns: int = 3) -> str:
        return recent_user_query(messages, max_turns=max_turns)

    # --- High-level facade operations ---

    async def select_relevant(
        self, messages: Sequence[BaseMessage | dict[str, Any]], *, max_items: int = 5
    ) -> list[str]:
        records = self.repository.list_records()
        if not records:
            return []
        return await self.retriever.select(records, messages, max_items=max_items)

    async def recall_context(self, messages: Sequence[BaseMessage | dict[str, Any]]) -> str:
        if self.mode == "off":
            return ""
        selected = await self.select_relevant(messages)
        loaded: list[dict[str, str]] = []
        remaining = self.recall_char_limit
        for fname in selected:
            content = self.repository.read_record(fname)
            if not content or remaining <= 0:
                continue
            chunk = content[:remaining]
            loaded.append({"source": fname, "content": chunk})
            remaining -= len(chunk)
        return json.dumps(loaded, ensure_ascii=False, indent=2) if loaded else ""

    async def extract_from_turn(self, messages: Sequence[BaseMessage | dict[str, Any]]) -> int:
        if self.mode == "off":
            return 0
        existing = self.repository.list_records()
        try:
            candidates = await self.extractor.extract(messages, existing)
            stored = 0
            for item in candidates:
                self.repository.write_record(item["name"], item["type"], item["description"], item["body"])
                existing.append(item)
                stored += 1
            if stored and self.event_bus is not None:
                await self.event_bus.apublish("memory.stored", {"count": stored}, source="memory")
            if stored and len(existing) >= self.consolidate_threshold:
                await self.consolidate()
            return stored
        except Exception as exc:
            if self.event_bus is not None:
                await self.event_bus.apublish("memory.error", {"error": str(exc)}, source="memory")
            return 0

    async def consolidate(self, *, force: bool = False) -> int:
        if self.mode == "off":
            return 0
        if force and isinstance(self.consolidator, LLMMemoryConsolidator):
            prev = self.consolidator.consolidate_threshold
            self.consolidator.consolidate_threshold = min(2, prev)
            try:
                count = await self.consolidator.consolidate(self.repository)
            finally:
                self.consolidator.consolidate_threshold = prev
        else:
            count = await self.consolidator.consolidate(self.repository)
        if count and self.event_bus is not None:
            await self.event_bus.apublish("memory.consolidated", {"count": count}, source="memory")
        return count
