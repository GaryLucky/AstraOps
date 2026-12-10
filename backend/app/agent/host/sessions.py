"""Shared display for live and offline session listings."""
from __future__ import annotations

from contextlib import closing
from pathlib import Path
from typing import Any

from backend.app.infra.checkpointer import DurableSqliteSaver
from backend.app.infra.text import extract_message_text


def format_session_row(
    thread_id: str, values: dict[str, Any], *, active: bool, interrupted: bool
) -> str:
    messages = values.get("messages", [])
    status = "interrupted" if interrupted else values.get("status", "idle")
    goal = (values.get("goal_active") or {}).get("condition")
    tokens = values.get("token_usage", 0)
    marker = "* " if active else "  "
    line = f"{marker}{thread_id:<18} msgs={len(messages):<3} status={status:<11} tokens={tokens}"
    if goal:
        line += f' | goal="{goal[:40]}"'
    if messages:
        preview = " ".join(extract_message_text(messages[-1]).split())[:60]
        line += f' | last="{preview}"'
    return line


def format_sessions(rows: list[str]) -> str:
    if not rows:
        return "(no saved sessions in this workspace yet)"
    return "\n".join(["Saved sessions in workspace (.agent/checkpoints.sqlite):", *rows])


def list_saved_sessions(workspace: Path, active_thread_id: str) -> str:
    db_path = workspace / ".agent" / "checkpoints.sqlite"
    rows = []
    try:
        db_path.stat()
    except FileNotFoundError:
        return format_sessions(rows)
    states = DurableSqliteSaver.iter_latest_session_states(
        db_path, channels=("messages", "status", "goal_active", "token_usage"),
    )
    with closing(states):
        for tid, values, interrupted in states:
            rows.append(format_session_row(
                tid, values, active=tid == active_thread_id, interrupted=interrupted,
            ))
    return format_sessions(rows)
