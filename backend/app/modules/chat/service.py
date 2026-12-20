"""Drive the shared AstraOps runtime and project its checkpoints for Web clients."""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
import logging
from uuid import uuid4

from langgraph.types import StateSnapshot

from backend.app.agent.graphs.state import is_internal_message
from backend.app.agent.host import AstraRuntime, TurnOutcome
from backend.app.agent.engines.skills.catalog import format_skills
from backend.app.agent.host.commands import CommandError, continuation_target, parse_command
from backend.app.infra.text import extract_message_text, message_role

from ...core.errors import APIError
from .activity import read_activity
from .weixin import WeixinBinding
from .weixin_chat import WeixinChat
from .commands import CommandLog, command_card, goal_panels
from .schemas import Approval, Message, Outcome, Session, SessionSummary, TurnPlan, TurnResult


logger = logging.getLogger(__name__)
IMMEDIATE_INGRESS = {"cron.fired", "team.message"}


class ChatService:
    def __init__(self, runtime: AstraRuntime) -> None:
        self.runtime = runtime
        self.command_log = CommandLog(runtime.workspace)
        self.weixin = WeixinBinding(runtime.workspace)
        self._operation = asyncio.Lock()
        self.weixin_chat = WeixinChat(self, self._operation)
        self._worker_task: asyncio.Task[None] | None = None
        self._worker_running = False
        self._worker_paused = False

    def set_worker_paused(self, paused: bool) -> None:
        self._worker_paused = paused

    def start_event_loop(self, poll_seconds: float = 1.0) -> None:
        if self._worker_running:
            return
        self._worker_running = True
        self.weixin_chat.start()
        self._worker_task = asyncio.get_running_loop().create_task(self._event_loop(poll_seconds))

    async def stop_event_loop(self) -> None:
        await self.weixin_chat.stop()
        self._worker_running = False
        task, self._worker_task = self._worker_task, None
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    async def _drain_background_once(self, *, unattended_defer_age: float = 5.0) -> bool:
        if self._worker_paused or self._operation.locked():
            return False
        ready_threads = self.runtime.bus.ingress.pending_thread_ids(kinds=IMMEDIATE_INGRESS)
        fallback_threads = self.runtime.bus.ingress.pending_thread_ids(min_age_seconds=unattended_defer_age)
        candidates = list(dict.fromkeys([*ready_threads, *fallback_threads]))
        if not candidates:
            return False

        for tid in candidates:
            if self._operation.locked():
                return False
            async with self._operation:
                if not self.runtime.bus.ingress.has_pending(tid):
                    continue
                snapshot = await self.runtime.session_snapshot(tid)
                has_immediate = self.runtime.bus.ingress.has_pending(tid, kinds=IMMEDIATE_INGRESS)
                if snapshot.created_at is None:
                    if not self.runtime.bus.ingress.has_pending(tid, kinds={"cron.fired"}):
                        continue
                    await self.runtime.initialize_session(tid)
                    snapshot = await self.runtime.session_snapshot(tid)
                if snapshot.interrupts:
                    continue
                state_status = snapshot.values.get("status", "idle")
                if state_status in {"limit", "error", "failed"}:
                    continue
                if state_status != "defer" and not has_immediate:
                    continue
                result = await self.runtime.poll_ingress(thread_id=tid)
                if result is not None:
                    after = await self.runtime.session_snapshot(tid)
                    pending = self._approval(after)
                    if pending:
                        await self.runtime.bus.events.apublish(
                            "chat.approval_wait",
                            {"tool": pending.tool},
                            source="web",
                            thread_id=tid,
                        )
                    return True
        return False

    async def _event_loop(self, poll_seconds: float = 1.0) -> None:
        while self._worker_running:
            try:
                if await self._drain_background_once():
                    await asyncio.sleep(0)
                    continue
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Background ingress consumer failed")
            await asyncio.sleep(poll_seconds)

    @asynccontextmanager
    async def operation(self) -> AsyncIterator[None]:
        if self._operation.locked():
            raise APIError(409, "WORKSPACE_BUSY", "工作区正在处理另一请求，请稍后刷新。")
        async with self._operation:
            yield

    async def _snapshot(self, thread_id: str) -> StateSnapshot:
        snapshot = await self.runtime.session_snapshot(thread_id)
        if snapshot.created_at is None:
            raise APIError(404, "SESSION_NOT_FOUND", "找不到该会话。")
        return snapshot

    @staticmethod
    def _approval(snapshot: StateSnapshot) -> Approval | None:
        if not snapshot.interrupts:
            return None
        pending = snapshot.interrupts[0]
        value = pending.value
        raw_intent = value.get("intent")
        intent = raw_intent.strip() if isinstance(raw_intent, str) and raw_intent.strip() else None
        return Approval(
            id=f"{pending.id}:{value['tool_call_id']}",
            tool=value["tool"],
            intent=intent,
            reason=value["reason"],
            args=value["args"],
            **{k: value[k] for k in ("request_id", "actor", "role", "cwd", "task_id", "version", "target",
                                      "grantable", "directory", "sensitive", "diff", "created", "review_note") if k in value},
        )

    @staticmethod
    def _visible_messages(state: dict) -> tuple[list[Message], list[str | None]]:
        messages = []
        message_ids = []
        for item in state.get("messages", []):
            if is_internal_message(item):
                continue
            role = message_role(item)
            content = extract_message_text(item)
            if role in {"user", "assistant"} and content.strip():
                if role == "assistant" and content.startswith("[Error] "):
                    content = "模型请求失败，请检查服务日志。"
                if role == "user":
                    content = getattr(item, "response_metadata", {}).get("astra_command", content)
                messages.append(Message(role=role, content=content))
                message_ids.append(getattr(item, "id", None))
        return messages, message_ids

    async def _session(self, thread_id: str, snapshot: StateSnapshot, *, include_activity: bool = True) -> Session:
        state = snapshot.values
        messages, message_ids = self._visible_messages(state)
        default_title = "新会话" if thread_id.startswith("web_") else thread_id
        title = self.runtime.session_titles.resolve(
            thread_id, state.get("messages", []), default_title=default_title,
        )
        approval = self._approval(snapshot)
        activity = []
        plans = []
        commands = []
        goals = []
        if include_activity:
            commands = await asyncio.to_thread(self.command_log.read, thread_id, message_ids[-100:])
            message_indexes = {mid: index for index, mid in enumerate(message_ids[-100:]) if mid}
            activity = await asyncio.to_thread(
                read_activity, self.runtime.tracer.trace_path(thread_id), thread_id, message_indexes,
            )
            goals = goal_panels(state, message_indexes)
            saved_plans = state.get("todo_plans", {})
            plans = [
                TurnPlan.model_validate({"message_index": index, "items": saved_plans[mid]})
                for mid, index in message_indexes.items()
                if mid in saved_plans
            ]
        return Session(
            thread_id=thread_id,
            title=title,
            status="interrupted" if approval else state.get("status", "idle"),
            tokens=state.get("token_usage", 0),
            message_count=len(messages),
            messages=messages[-100:],
            goal=(state.get("goal_active") or {}).get("condition"),
            permission_mode=self.runtime.permissions.get_mode(thread_id),
            pending_approval=approval,
            scheduled_jobs=self.runtime.cron.count_for_thread(thread_id),
            team_sync=self.runtime.team.has_live_workers(thread_id) or (
                state.get("status") not in {"limit", "error", "failed"}
                and self.runtime.bus.ingress.has_pending(thread_id, kinds={"team.message"})
            ),
            activity=activity,
            plans=plans,
            commands=commands,
            goals=goals,
        )

    async def detail(self, thread_id: str) -> Session:
        return await self._session(thread_id, await self._snapshot(thread_id))

    async def sessions(self, limit: int) -> list[SessionSummary]:
        sessions = []
        for thread_id in self.runtime.list_thread_ids()[:limit]:
            session = await self._session(thread_id, await self._snapshot(thread_id), include_activity=False)
            sessions.append(SessionSummary.model_validate(session.model_dump()))
        return sessions

    async def create(self, name: str = "") -> Session:
        thread_id = name or f"web_{uuid4().hex}"
        if name and (await self.runtime.session_snapshot(name)).created_at is not None:
            raise APIError(409, "SESSION_EXISTS", "会话 ID 已存在，请用 /use 打开。")
        await self.runtime.initialize_session(thread_id)
        return await self.detail(thread_id)

    async def rename(self, thread_id: str, title: str) -> str:
        await self._snapshot(thread_id)
        try:
            return self.runtime.session_titles.set_custom(thread_id, title)
        except ValueError as exc:
            raise APIError(422, "INVALID_REQUEST", str(exc)) from exc

    async def _result(self, thread_id: str, result: TurnOutcome | None) -> TurnResult:
        snapshot = await self._snapshot(thread_id)
        outcome = None
        if result is not None and (pending := self._approval(snapshot)):
            await self.runtime.bus.events.apublish(
                "chat.approval_wait", {"tool": pending.tool}, source="web", thread_id=thread_id,
            )
        session = await self._session(thread_id, snapshot)
        if result is not None:
            reply_text = result.reply_text
            if result.status == "error":
                reply_text = "模型请求失败，请检查服务日志。"
                if session.goals and session.goals[-1].events[-1].state == "error":
                    reply_text = session.goals[-1].events[-1].reason
            outcome = Outcome(
                status=result.status, tokens=result.tokens, turns=result.turns,
                reply_text=reply_text,
            )
        return TurnResult(session=session, outcome=outcome)

    async def chat(self, thread_id: str, prompt: str) -> TurnResult:
        try:
            command = parse_command(prompt, web=True)
        except CommandError as exc:
            raise APIError(422, "INVALID_REQUEST", str(exc)) from exc

        # Navigation is scoped to the requesting browser, including on a fresh installation.
        if command and command.name == "new":
            thread_id = (await self.create(command.arg)).thread_id
        elif command and command.name == "use":
            thread_id = command.arg
        elif not thread_id:
            raise APIError(422, "INVALID_REQUEST", "请选择会话。")
        snapshot = await self._snapshot(thread_id)
        state = snapshot.values
        if not command or command.runs_model or command.clears_goal:
            if snapshot.interrupts:
                raise APIError(409, "APPROVAL_REQUIRED", "请先处理当前工具审批。")
            if state.get("status") == "defer":
                raise APIError(409, "PENDING_WORK", "请等待后台任务完成。")
            if command and command.name == "continue" and not continuation_target(state):
                raise APIError(422, "INVALID_REQUEST", "当前会话没有可继续的目标或请求，请先发送任务。")
            result = await self.runtime.submit(prompt, thread_id=thread_id)
            if not command or not command.clears_goal:
                return await self._result(thread_id, result)
            snapshot = await self._snapshot(thread_id)

        session = await self._session(thread_id, snapshot)
        card = await command_card(
            command, prompt, session, turns=state.get("turn_count", 0), cleared=bool(state.get("goal_active")),
            model_id=self.runtime.config.model_id,
            permissions=self.runtime.permissions,
            skills=self.runtime.skills,
            session_titles=self.runtime.session_titles,
            list_sessions=self.sessions, get_graph=self.runtime.graph.get_graph,
        )
        session.permission_mode = self.runtime.permissions.get_mode(thread_id)
        session.title = self.runtime.session_titles.resolve(
            thread_id,
            state.get("messages", []),
            default_title="新会话" if thread_id.startswith("web_") else thread_id,
        )
        _, ids = self._visible_messages(snapshot.values)
        await asyncio.to_thread(self.command_log.append, thread_id, ids[-1] if ids else None, card)
        session.commands = await asyncio.to_thread(self.command_log.read, thread_id, ids[-100:])
        return TurnResult(session=session, outcome=Outcome(
            status="command", reply_text=format_skills(card.skills) if card.name == "skill" else card.mermaid or card.summary,
            tokens=session.tokens, turns=0,
        ))

    async def approve(self, thread_id: str, interrupt_id: str, approved: bool, scope: str = "once") -> TurnResult:
        snapshot = await self._snapshot(thread_id)
        pending = self._approval(snapshot)
        if pending is None or pending.id != interrupt_id:
            raise APIError(409, "STALE_APPROVAL", "该审批已变化，请刷新会话。")
        if approved and scope != "once" and not pending.grantable:
            raise APIError(422, "INVALID_SCOPE", "该操作只能单次批准。")
        await self.runtime.bus.events.apublish(
            "chat.approval_decision", {"tool": pending.tool, "action": "allow" if approved else "deny"},
            source="web", thread_id=thread_id,
        )
        return await self._result(thread_id, await self.runtime.resume_interrupt(
            {"approved": approved, "scope": scope}, thread_id=thread_id))

    async def poll(self, thread_id: str) -> TurnResult:
        snapshot = await self._snapshot(thread_id)
        has_pending = self.runtime.bus.ingress.has_pending(thread_id)
        if snapshot.interrupts or (snapshot.values.get("status") != "defer" and not has_pending):
            return TurnResult(session=await self._session(thread_id, snapshot), outcome=None)
        return await self._result(thread_id, await self.runtime.poll_ingress(thread_id=thread_id))
