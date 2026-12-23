"""MemoryRetriever strategies and TurnCachedRetriever decorator."""
from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Sequence
import hashlib
import re
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import BaseMessage, HumanMessage

from backend.app.agent.engines.compaction.protocols import ARCHIVE_PREFIX
from backend.app.agent.engines.memory.protocols import (
    MemoryRetriever,
    ModelAwareMemoryComponent,
)
from backend.app.infra.text import extract_json_array, extract_message_text, message_role


def recent_user_query(messages: Sequence[BaseMessage | dict[str, Any]], max_turns: int = 3) -> str:
    turns: list[str] = []
    for msg in reversed(messages):
        if message_role(msg) != "user":
            continue
        if isinstance(msg, BaseMessage) and getattr(msg, "response_metadata", {}).get("astraops_internal") is True:
            continue
        txt = extract_message_text(msg).strip()
        if not txt or txt.startswith(ARCHIVE_PREFIX):
            continue
        turns.append(txt)
        if len(turns) >= max_turns:
            break
    return "\n".join(reversed(turns))[:4000]


def keyword_select_records(records: list[dict[str, str]], query: str, max_items: int = 5) -> list[str]:
    words = set(re.findall(r"[a-z0-9_]{3,}|[\u4e00-\u9fff]{2,}", query.lower()))
    ranked: list[tuple[int, str]] = []
    for rec in records:
        text = f"{rec['name']} {rec['description']} {rec['body']}".lower()
        score = sum(w in text for w in words)
        if score > 0:
            ranked.append((score, rec["filename"]))
    ranked.sort(key=lambda item: (-item[0], item[1]))
    return [fname for _, fname in ranked[:max_items]]


class KeywordMemoryRetriever:
    """Zero-latency lexical scorer requiring no LLM calls."""

    async def select(
        self,
        records: list[dict[str, str]],
        messages: Sequence[BaseMessage | dict[str, Any]],
        *,
        max_items: int = 5,
    ) -> list[str]:
        query = recent_user_query(messages)
        if not records or not query:
            return []
        return keyword_select_records(records, query, max_items)


class LLMRerankRetriever:
    """Semantic catalog reranker backed by an auxiliary LLM with automatic fallback."""

    def __init__(
        self,
        model: BaseChatModel | None = None,
        *,
        fallback: MemoryRetriever | None = None,
    ) -> None:
        self.model = model
        self.fallback: MemoryRetriever = fallback or KeywordMemoryRetriever()

    def set_model(self, model: BaseChatModel | None) -> None:
        self.model = model
        if isinstance(self.fallback, ModelAwareMemoryComponent):
            self.fallback.set_model(model)

    async def select(
        self,
        records: list[dict[str, str]],
        messages: Sequence[BaseMessage | dict[str, Any]],
        *,
        max_items: int = 5,
    ) -> list[str]:
        query = recent_user_query(messages)
        if not records or not query:
            return []
        if self.model is None:
            return await self.fallback.select(records, messages, max_items=max_items)

        catalog = "\n".join(
            f"{i}: {' '.join(r['name'].split())} - {' '.join(r['description'].split())}"
            for i, r in enumerate(records)
        )
        prompt = (
            "Select memory records relevant to the current user request. "
            "Return ONLY a JSON array of catalog indices like [0, 2], or [] if none.\n\n"
            f"Current request:\n{query}\n\nMemory catalog:\n{catalog[:12000]}"
        )
        try:
            resp = await self.model.ainvoke([HumanMessage(content=prompt)])
            indices = extract_json_array(extract_message_text(resp))
            selected: list[str] = []
            for idx in indices:
                if isinstance(idx, int) and 0 <= idx < len(records):
                    fname = records[idx]["filename"]
                    if fname not in selected:
                        selected.append(fname)
                    if len(selected) >= max_items:
                        break
            if selected:
                return selected
            return await self.fallback.select(records, messages, max_items=max_items)
        except Exception:
            return await self.fallback.select(records, messages, max_items=max_items)


class TurnCachedRetriever:
    """Decorator caching memory selections per `(user_query_hash, repository_revision, max_items)`.

    Eliminates redundant LLM rerank requests across multi-step tool-execution loops within the
    same user request while automatically invalidating whenever a new prompt arrives or memory changes.
    """

    def __init__(
        self,
        inner: MemoryRetriever,
        *,
        revision_getter: Callable[[], int],
        max_entries: int = 32,
    ) -> None:
        self.inner = inner
        self.revision_getter = revision_getter
        self.max_entries = max(1, max_entries)
        self._cache: OrderedDict[tuple[str, int, int, int], list[str]] = OrderedDict()
        self.hits = 0
        self.misses = 0

    def invalidate(self) -> None:
        self._cache.clear()

    def set_model(self, model: BaseChatModel | None) -> None:
        self.invalidate()
        if isinstance(self.inner, ModelAwareMemoryComponent):
            self.inner.set_model(model)

    async def select(
        self,
        records: list[dict[str, str]],
        messages: Sequence[BaseMessage | dict[str, Any]],
        *,
        max_items: int = 5,
    ) -> list[str]:
        query = recent_user_query(messages)
        if not records or not query:
            return []
        q_hash = hashlib.sha256(query.encode("utf-8")).hexdigest()[:16]
        key = (q_hash, self.revision_getter(), max_items, len(records))
        cached = self._cache.get(key)
        if cached is not None:
            self._cache.move_to_end(key)
            self.hits += 1
            return list(cached)

        self.misses += 1
        selected = await self.inner.select(records, messages, max_items=max_items)
        self._cache[key] = list(selected)
        while len(self._cache) > self.max_entries:
            self._cache.popitem(last=False)
        return list(selected)


class NullMemoryRetriever:
    """Null Object retriever when memory is disabled."""

    async def select(
        self,
        records: list[dict[str, str]],
        messages: Sequence[BaseMessage | dict[str, Any]],
        *,
        max_items: int = 5,
    ) -> list[str]:
        return []
