"""Web-only command views and bounded history, independent of LangGraph's messages."""
from collections.abc import Awaitable, Callable
from contextlib import closing
from pathlib import Path
import sqlite3
import time
from typing import Any

from backend.app.agent.engines.skills import SkillEngine
from backend.app.agent.engines.skills.catalog import skill_heading, skill_summaries
from backend.app.agent.host.commands import Command

from .schemas import CommandCard, CommandRecord, GoalEvent, GoalPanel, Message, Session, SessionSummary


class CommandLog:
    """Keep UI snapshots out of prompts and avoid writing to interrupted checkpoints."""

    def __init__(self, workspace: Path) -> None:
        self.path = workspace / ".agent" / "web_commands.sqlite"
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS commands (
                id INTEGER PRIMARY KEY AUTOINCREMENT, thread_id TEXT NOT NULL, anchor TEXT, card TEXT NOT NULL
            )""")
            db.execute("CREATE INDEX IF NOT EXISTS by_thread ON commands(thread_id, id)")

    def append(self, thread_id: str, anchor: str | None, card: CommandCard) -> None:
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT INTO commands(thread_id, anchor, card) VALUES (?, ?, ?)",
                       (thread_id, anchor, card.model_dump_json(exclude_defaults=True)))
            db.execute("""DELETE FROM commands WHERE thread_id = ? AND id NOT IN (
                SELECT id FROM commands WHERE thread_id = ? ORDER BY id DESC LIMIT 30
            )""", (thread_id, thread_id))

    def read(self, thread_id: str, message_ids: list[str | None]) -> list[CommandRecord]:
        positions = {mid: i + 1 for i, mid in enumerate(message_ids) if mid}
        with closing(sqlite3.connect(self.path)) as db:
            rows = db.execute("SELECT id, anchor, card FROM commands WHERE thread_id = ? ORDER BY id", (thread_id,))
            return [
                CommandRecord(id=key, position=positions.get(anchor, 0), card=CommandCard.model_validate_json(card))
                for key, anchor, card in rows
            ]


def goal_event(raw: dict[str, Any]) -> GoalEvent:
    reason = raw.get("reason", "")
    if raw.get("met"):
        state = "achieved"
    elif raw.get("failed"):
        state = "failed"
    elif not raw.get("active"):
        state = "replaced" if reason == "replaced by a new goal" else "cleared"
        reason = "已切换到新目标" if state == "replaced" else "目标已清除"
    elif raw.get("error"):
        state, reason = "error", "目标核验出错，请检查服务日志。"
    else:
        state = "active"
        if reason == "goal set":
            reason = "已设置目标"
    return GoalEvent(
        condition=raw["condition"], state=state, reason=reason[:1500],
        iterations=raw.get("iterations", 0), duration=int(raw.get("duration", 0)), tokens=raw.get("tokens", 0),
    )


def goal_panels(state: dict, indexes: dict[str, int]) -> list[GoalPanel]:
    groups: list[GoalPanel] = []
    for event in state.get("goal_events", []):
        if event.get("type") != "goal_status":
            continue
        # Old checkpoints lack message IDs and the error flag. An exception leaves the
        # iteration counter unchanged, and its reason may contain raw provider details.
        starting = event.get("reason") == "goal set" and not event.get("iterations")
        if not groups or starting:
            groups.append(GoalPanel(message_index=indexes.get(event.get("message_id")), events=[]))
        events = groups[-1].events
        if "error" not in event and event.get("active") and not starting:
            if not events or event.get("iterations", 0) <= events[-1].iterations:
                event = {**event, "error": True}
        events.append(goal_event(event))
    if groups and (active := state.get("goal_active")):
        latest = groups[-1].events[-1]
        latest.duration = max(0, int(time.time() - active["set_at"]))
        latest.tokens = max(0, state.get("token_usage", 0) - active.get("tokens_at_start", 0))
    return [panel for panel in groups if panel.message_index is not None or panel is groups[-1]]


async def command_card(
    command: Command, prompt: str, session: Session, *,
    turns: int, cleared: bool, list_sessions: Callable[[int], Awaitable[list[SessionSummary]]],
    model_id: str, get_graph: Callable, permissions, skills: SkillEngine, session_titles=None,
) -> CommandCard:
    name, arg = command.name, command.arg
    goal = session.goals[-1] if session.goals else None
    card = CommandCard(name=name, prompt=prompt, summary="")
    if name == "permissions":
        card.summary = permissions.describe(session.thread_id, arg)
        if session.pending_approval:
            card.summary += f" · 主代理等待审批 {session.pending_approval.tool}"
    elif name == "status":
        card.summary = "会话状态"
        card.model_id, card.message_count = model_id, session.message_count
        card.status, card.turns, card.tokens = session.status, turns, session.tokens
        card.scheduled_jobs, card.goal = session.scheduled_jobs, goal
    elif name == "goal":
        if command.clears_goal:
            card.summary = "已清除目标" if cleared else "当前没有可清除的目标"
        else:
            card.summary = "目标详情" if goal else "尚未设置目标，输入 /goal 加上完成条件即可开始。"
        card.goal = goal
    elif name == "history":
        card.history = [Message(role=m.role, content=m.content[:500]) for m in session.messages[-int(arg or 10):]]
        card.summary = f"最近 {len(card.history)} 条对话 · 每条最多显示 500 字" if card.history else "暂无历史消息"
    elif name == "weixin":
        card.summary = "个人微信机器人"
    elif name == "skill":
        card.skills = skill_summaries(skills)
        card.summary = skill_heading(card.skills)
    elif name == "sessions":
        card.sessions = await list_sessions(100)
        card.summary = f"最近的会话 · {len(card.sessions)}"
    elif name == "new" or name == "use":
        card.summary = ("已创建会话" if name == "new" else "已打开会话") + " · " + session.thread_id
    elif name == "rename":
        new_title = session_titles.set_custom(session.thread_id, arg) if session_titles else arg
        card.summary = f"已重命名会话 · {new_title}"
    elif name in {"trace", "stream"} and arg:
        card.enabled = arg == "on"
        card.summary = ("调用过程" if name == "trace" else "流式文本") + ("已开启" if card.enabled else "已关闭")
    elif name == "trace":
        card.events = [event for turn in session.activity for event in turn.events]
        card.summary = "会话调用记录" if card.events else "暂无调用记录"
    elif name == "graph":
        graph = get_graph()
        card.mermaid = graph.draw_mermaid()
        card.graph = {node: [] for node in graph.nodes}
        for edge in graph.edges:
            card.graph[edge.source].append(edge.target)
        card.summary = f"主 Agent 运行图 · {len(card.graph)} 个节点"
    elif name == "help":
        card.summary = "可用命令 · 点击填入输入框"
    else:
        raise ValueError(f"Missing command view for {name}")
    return card
