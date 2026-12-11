"""LangGraph AgentState schema and atomic compaction message reducer."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated, Any, TypedDict

from langchain_core.messages import BaseMessage, HumanMessage
from langgraph.graph.message import add_messages

from backend.app.agent.engines.compaction import ARCHIVE_PREFIX
from backend.app.infra.text import extract_message_text

_INTERNAL_MESSAGE = "astraops_internal"


def internal_human_message(content: str) -> HumanMessage:
    """Keep a graph-generated prompt in model context without showing it as user input."""
    return HumanMessage(content=content, response_metadata={_INTERNAL_MESSAGE: True})


def is_internal_message(message: object) -> bool:
    if not isinstance(message, HumanMessage):
        return False
    if message.response_metadata.get(_INTERNAL_MESSAGE) is True:
        return True
    return extract_message_text(message).startswith(ARCHIVE_PREFIX)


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
    active_message_id: str
    turn_count: int
    max_turns: int
    token_usage: int
    rounds_since_todo: int
    todo_plans: dict[str, list[dict[str, str]]]

    # Goal loop state (serializable in SQLite Checkpointer)
    goal_active: dict[str, Any] | None
    goal_events: list[dict[str, Any]]
    goal_consecutive_blocks: int

    # Permission gate -> tool execution handoff
    permission_batch: str
    permission_tickets: dict[str, dict]
    approved_tool_call_ids: list[str]
    denied_tool_results: dict[str, str]
    compact_requested: bool

    # Ingress ack/nack & turn trigger tracking
    turn_trigger: str
    leased_ingress_ids: list[str]
    leased_cron_job_ids: list[str]

    # Terminal/turn outcome
    status: str
    stop_reason: str
