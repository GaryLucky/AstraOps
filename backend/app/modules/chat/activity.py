"""Project runtime trace events into the session activity shown in the chat."""
from collections import defaultdict, deque
import json
from pathlib import Path
from typing import Any

from .schemas import ActivityEvent, ActivityKind, TurnActivity

MAX_TRACE_BYTES = 256 * 1024
MAX_ACTIVITY_EVENTS = 160
EVENT_KINDS: dict[tuple[str, str], ActivityKind] = {
    ("main_graph", "graph.context"): "context",
    ("main_graph", "llm.request"): "model_start",
    ("main_graph", "llm.response"): "model_result",
    ("main_graph", "llm.error"): "model_error",
    ("main_graph", "tool.start"): "tool_start",
    ("main_graph", "tool.executed"): "tool_result",
    ("main_graph", "goal.evaluating"): "goal_check",
    ("main_graph", "graph.turn_end"): "turn_end",
    ("main_graph", "loop.limit_reached"): "turn_limit",
    ("web", "chat.approval_wait"): "approval_wait",
}


def project_activity(topic: str, source: str, payload: dict[str, Any]) -> ActivityEvent | None:
    kind = EVENT_KINDS.get((source, topic))
    if source == "permission_gate" and topic == "policy.decision" and payload.get("action") == "deny":
        kind = "tool_blocked"
    elif source == "web" and topic == "chat.approval_decision":
        kind = "approval_allow" if payload.get("action") == "allow" else "approval_reject"
    elif kind == "tool_result" and payload.get("status") == "error":
        kind = "tool_error"
    if source == "permissions" and topic == "permission.reviewed":
        outcome = payload.get("outcome")
        kind = (
            "review_allow"
            if outcome == "allow"
            else ("review_reject" if outcome == "deny" else "review_escalate")
        )
    elif source == "permissions" and payload.get("role") == "teammate":
        if topic == "permission.requested":
            kind = "approval_wait"
        elif topic in {"permission.resolved", "permission.expired"} and payload.get("request_id"):
            kind = "approval_allow" if payload.get("outcome") in {"once", "task", "file"} else "approval_reject"
    if kind is None:
        return None

    tool = payload.get("tool")
    duration = payload.get("duration_ms")
    tokens = payload.get("tokens")
    return ActivityEvent(
        kind=kind,
        actor=payload.get("actor") if source == "permissions" else None,
        tool=tool[:100] if isinstance(tool, str) else None,
        duration_ms=duration if type(duration) is int and duration >= 0 else None,
        tokens=tokens if kind == "model_result" and type(tokens) is int and tokens >= 0 else None,
    )


def read_activity(path: Path, thread_id: str, message_indexes: dict[str, int]) -> list[TurnActivity]:
    events: deque[tuple[int | None, ActivityEvent]] = deque(maxlen=MAX_ACTIVITY_EVENTS)
    message_index = None
    try:
        if path.resolve() != path:
            return []
        with path.open("rb") as log:
            size = log.seek(0, 2)
            log.seek(max(0, size - MAX_TRACE_BYTES))
            if size > MAX_TRACE_BYTES:
                log.readline()
            for line in log:
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(record, dict) or record.get("thread_id") != thread_id:
                    continue
                topic, source, payload = record.get("topic"), record.get("source"), record.get("payload")
                if not isinstance(topic, str) or not isinstance(source, str) or not isinstance(payload, dict):
                    continue
                if (topic == "user.prompt_submit" and source == "host") or (
                    topic == "cron.prompt_submit" and source == "main_graph"
                ):
                    message_id = payload.get("message_id")
                    message_index = message_indexes.get(message_id) if isinstance(message_id, str) else None
                    continue
                event = project_activity(topic, source, payload)
                if event:
                    events.append((message_index, event))
    except (OSError, RuntimeError):
        return []

    grouped: dict[int | None, list[ActivityEvent]] = defaultdict(list)
    for index, event in events:
        grouped[index].append(event)
    return [TurnActivity(message_index=index, events=items) for index, items in grouped.items()]
