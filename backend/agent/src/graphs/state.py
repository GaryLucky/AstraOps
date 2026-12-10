"""LangGraph AgentState schema and atomic compaction message reducer."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated, Any, TypedDict

from langchain_core.messages import BaseMessage
from langgraph.graph.message import add_messages


@dataclass(frozen=True)
class ReplaceMessages:
    """Sentinel wrapper allowing CompactionEngine to atomically replace checkpointed messages."""

    messages: list[BaseMessage]


def messages_reducer(
    existing: list[BaseMessage] | None,
    update: list[BaseMessage] | BaseMessage | ReplaceMessages | None,
) -> list[BaseMessage]:
    base = list(existing or [])
    if update is None:
        return base
    if isinstance(update, ReplaceMessages):
        return list(update.messages)
    return add_messages(base, update)  # type: ignore[arg-type, return-value]


class AgentState(TypedDict, total=False):
    messages: Annotated[list[BaseMessage], messages_reducer]
    active_request: str
    turn_count: int
    max_turns: int
    token_usage: int
    rounds_since_todo: int
    todos: list[dict[str, str]]

    # Goal loop state (serializable in SQLite Checkpointer)
    goal_active: dict[str, Any] | None
    goal_events: list[dict[str, Any]]
    goal_consecutive_blocks: int

    # Permission gate -> tool execution handoff
    approved_tool_call_ids: list[str]
    denied_tool_results: dict[str, str]
    compact_requested: bool

    # Ingress ack/nack tracking
    leased_ingress_ids: list[str]

    # Terminal/turn outcome
    status: str
    stop_reason: str
