"""Chain-of-Responsibility filters validating and deduplicating extracted memory candidates."""
from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from backend.app.agent.engines.memory.documents import memory_slug
from backend.app.agent.engines.memory.protocols import MEMORY_TYPES, MemoryFilter

TEMPORARY_MEMORY_MARKERS = (
    "this session",
    "current session",
    "this turn",
    "current turn",
    "this task",
    "current task",
    "for now",
    "just this time",
    "today only",
    "本次会话",
    "当前会话",
    "这一轮",
    "当前轮次",
    "本次任务",
    "当前任务",
    "暂时",
    "今回だけ",
    "このセッション",
    "現在のタスク",
)


def norm_text(value: str) -> str:
    return " ".join(value.lower().split())


def validate_memory_record(raw: Any, *, require_scope: bool = False) -> dict[str, str] | None:
    if not isinstance(raw, dict):
        return None
    name = str(raw.get("name", "")).strip()
    mtype = str(raw.get("type", "")).strip()
    desc = str(raw.get("description", "")).strip()
    body = str(raw.get("body", "")).strip()
    scope = str(raw.get("scope", "")).strip()
    if not name or mtype not in MEMORY_TYPES or not desc or not body:
        return None
    if require_scope and scope not in ("persistent", "current_task"):
        return None
    out = {"name": name, "type": mtype, "description": desc, "body": body}
    if scope:
        out["scope"] = scope
    return out


class PersistentScopeFilter:
    """Rejects non-persistent candidates or malformed types/fields."""

    def accept(self, candidate: dict[str, Any], existing: Sequence[dict[str, str]]) -> bool:
        if not isinstance(candidate, dict):
            return False
        if candidate.get("scope") != "persistent":
            return False
        if candidate.get("type") not in MEMORY_TYPES:
            return False
        name = str(candidate.get("name", "")).strip()
        desc = str(candidate.get("description", "")).strip()
        body = str(candidate.get("body", "")).strip()
        return bool(name and desc and body)


class TemporaryMarkerFilter:
    """Rejects candidates containing ephemeral session/turn markers."""

    def __init__(self, markers: Sequence[str] = TEMPORARY_MEMORY_MARKERS) -> None:
        self.markers = tuple(m.lower() for m in markers)

    def accept(self, candidate: dict[str, Any], existing: Sequence[dict[str, str]]) -> bool:
        combined = norm_text(
            f"{candidate.get('name', '')}\n{candidate.get('description', '')}\n{candidate.get('body', '')}"
        )
        return not any(marker in combined for marker in self.markers)


class DuplicateContentFilter:
    """Rejects candidates colliding with an existing record's slug, description, or body."""

    def accept(self, candidate: dict[str, Any], existing: Sequence[dict[str, str]]) -> bool:
        slug = memory_slug(str(candidate.get("name", "")))
        ndesc = norm_text(str(candidate.get("description", "")))
        nbody = norm_text(str(candidate.get("body", "")))
        for mem in existing:
            if memory_slug(mem.get("name", "")) == slug:
                return False
            if norm_text(mem.get("description", "")) == ndesc:
                return False
            if norm_text(mem.get("body", "")) == nbody:
                return False
        return True


class MemoryFilterChain:
    """Evaluates an ordered sequence of MemoryFilter rules."""

    def __init__(self, filters: Sequence[MemoryFilter] | None = None) -> None:
        self.filters: list[MemoryFilter] = (
            list(filters)
            if filters is not None
            else [
                PersistentScopeFilter(),
                TemporaryMarkerFilter(),
                DuplicateContentFilter(),
            ]
        )

    def accept(self, candidate: dict[str, Any], existing: Sequence[dict[str, str]]) -> bool:
        return all(rule.accept(candidate, existing) for rule in self.filters)
