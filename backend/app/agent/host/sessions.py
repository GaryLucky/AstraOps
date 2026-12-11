"""Shared display and durable title storage for live and offline session listings."""
from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3
import time
from typing import Any

from backend.app.agent.engines.compaction import ARCHIVE_PREFIX
from backend.app.agent.graphs.state import is_internal_message
from backend.app.infra.checkpointer import DurableSqliteSaver
from backend.app.infra.text import extract_message_text, message_role

MAX_SESSION_TITLE_LENGTH = 80
AUTO_TITLE_LENGTH = 72
_TRANSCRIPT_RE = re.compile(r"\(full transcript:\s*([^)\r\n]+)\)")


def normalize_session_title(raw: str) -> str:
    clean = " ".join(raw.split()).strip()
    if not clean:
        raise ValueError("会话名称不能为空。")
    if len(clean) > MAX_SESSION_TITLE_LENGTH:
        raise ValueError(f"会话名称不能超过 {MAX_SESSION_TITLE_LENGTH} 个字符。")
    return clean


def _recover_title_from_archive_transcript(workspace: Path, raw_messages: list[Any]) -> str:
    if not raw_messages:
        return ""
    first_text = extract_message_text(raw_messages[0])
    if not first_text.startswith(ARCHIVE_PREFIX):
        return ""
    match = _TRANSCRIPT_RE.search(first_text)
    if not match:
        return ""
    rel_raw = match.group(1).strip().replace("\\", "/")
    transcripts_root = (workspace / ".transcripts").resolve()
    try:
        candidate = (workspace / rel_raw).resolve()
        if not candidate.is_relative_to(transcripts_root) or not candidate.is_file():
            return ""
        with candidate.open("r", encoding="utf-8") as handle:
            for line in handle:
                if not line.strip():
                    continue
                rec = json.loads(line)
                if rec.get("type") != "human":
                    continue
                content = str(rec.get("content") or "").strip()
                if not content or content.startswith((ARCHIVE_PREFIX, "<reminder>", "[Goal verification]")):
                    continue
                clean = " ".join(content.split()).strip()
                if clean:
                    return clean[:AUTO_TITLE_LENGTH]
    except (OSError, ValueError, json.JSONDecodeError):
        return ""
    return ""


def _extract_first_user_title(workspace: Path, raw_messages: list[Any]) -> str:
    recovered = _recover_title_from_archive_transcript(workspace, raw_messages)
    if recovered:
        return recovered
    for item in raw_messages:
        if is_internal_message(item) or message_role(item) != "user":
            continue
        meta = getattr(item, "response_metadata", None)
        raw_text = meta.get("astra_command") if isinstance(meta, dict) and meta.get("astra_command") else extract_message_text(item)
        clean = " ".join(str(raw_text).split()).strip()
        if clean:
            return clean[:AUTO_TITLE_LENGTH]
    return ""


class SessionTitleStore:
    """Persist session titles outside LangGraph checkpoints so compaction and interrupts never alter them."""

    def __init__(self, workspace: Path) -> None:
        self.workspace = workspace.resolve()
        self.path = self.workspace / ".agent" / "sessions.sqlite"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                """CREATE TABLE IF NOT EXISTS session_titles (
                    thread_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    is_custom INTEGER NOT NULL DEFAULT 0,
                    updated_at REAL NOT NULL
                )"""
            )

    def get_entry(self, thread_id: str) -> tuple[str, bool] | None:
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute(
                "SELECT title, is_custom FROM session_titles WHERE thread_id = ?",
                (thread_id,),
            ).fetchone()
        if not row:
            return None
        return str(row[0]), bool(row[1])

    def get(self, thread_id: str) -> str | None:
        entry = self.get_entry(thread_id)
        return entry[0] if entry else None

    def set_custom(self, thread_id: str, title: str) -> str:
        clean = normalize_session_title(title)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                """INSERT INTO session_titles(thread_id, title, is_custom, updated_at)
                   VALUES (?, ?, 1, ?)
                   ON CONFLICT(thread_id) DO UPDATE SET
                       title = excluded.title,
                       is_custom = 1,
                       updated_at = excluded.updated_at""",
                (thread_id, clean, time.time()),
            )
        return clean

    def ensure_initial(self, thread_id: str, raw_prompt: str) -> str | None:
        clean = " ".join(raw_prompt.split()).strip()[:AUTO_TITLE_LENGTH]
        if not clean:
            return self.get(thread_id)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                """INSERT OR IGNORE INTO session_titles(thread_id, title, is_custom, updated_at)
                   VALUES (?, ?, 0, ?)""",
                (thread_id, clean, time.time()),
            )
        return self.get(thread_id) or clean

    def resolve(self, thread_id: str, raw_messages: list[Any], *, default_title: str | None = None) -> str:
        stored = self.get(thread_id)
        if stored:
            return stored
        auto = _extract_first_user_title(self.workspace, raw_messages)
        if auto:
            return self.ensure_initial(thread_id, auto) or auto
        if default_title is not None:
            return default_title
        return "新会话" if thread_id.startswith("web_") else thread_id


def _read_custom_titles_readonly(workspace: Path) -> dict[str, str]:
    db_path = workspace / ".agent" / "sessions.sqlite"
    if not db_path.is_file():
        return {}
    try:
        with closing(sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)) as db:
            rows = db.execute("SELECT thread_id, title FROM session_titles WHERE is_custom = 1").fetchall()
        return {str(tid): str(title) for tid, title in rows}
    except sqlite3.Error:
        return {}


def format_session_row(
    thread_id: str,
    values: dict[str, Any],
    *,
    active: bool,
    interrupted: bool,
    custom_title: str | None = None,
) -> str:
    messages = values.get("messages", [])
    status = "interrupted" if interrupted else values.get("status", "idle")
    goal = (values.get("goal_active") or {}).get("condition")
    tokens = values.get("token_usage", 0)
    marker = "* " if active else "  "
    line = f"{marker}{thread_id:<18} msgs={len(messages):<3} status={status:<11} tokens={tokens}"
    if custom_title and custom_title != thread_id:
        line += f' | title="{custom_title[:40]}"'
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
    custom_titles = _read_custom_titles_readonly(workspace)
    states = DurableSqliteSaver.iter_latest_session_states(
        db_path, channels=("messages", "status", "goal_active", "token_usage"),
    )
    with closing(states):
        for tid, values, interrupted in states:
            rows.append(format_session_row(
                tid,
                values,
                active=tid == active_thread_id,
                interrupted=interrupted,
                custom_title=custom_titles.get(tid),
            ))
    return format_sessions(rows)
