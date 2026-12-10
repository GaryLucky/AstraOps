"""Drive the shared AstraOps runtime and project its checkpoints for Web clients."""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from uuid import uuid4

from langgraph.types import StateSnapshot

from astraops.host.runtime import AstraRuntime, TurnOutcome
from astraops.infra.text import extract_message_text, message_role

from ...core.errors import APIError
from .schemas import Approval, Message, Outcome, Session, SessionSummary, TurnResult


class ChatService:
    def __init__(self, runtime: AstraRuntime) -> None:
        self.runtime = runtime
        self._operation = asyncio.Lock()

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
        return Approval(
            id=f"{pending.id}:{value['tool_call_id']}",
            tool=value["tool"], reason=value["reason"], args=value["args"],
        )

    @staticmethod
    def _session(thread_id: str, snapshot: StateSnapshot) -> Session:
        state = snapshot.values
        messages = []
        for item in state.get("messages", []):
            role = message_role(item)
            content = extract_message_text(item)
            if role in {"user", "assistant"} and content.strip():
                if role == "assistant" and content.startswith("[Error] "):
                    content = "模型请求失败，请检查服务日志。"
                messages.append(Message(role=role, content=content))
        title = next((" ".join(msg.content.split())[:72] for msg in messages if msg.role == "user"), "新会话")
        approval = ChatService._approval(snapshot)
        return Session(
            thread_id=thread_id,
            title=title,
            status="interrupted" if approval else state.get("status", "idle"),
            tokens=state.get("token_usage", 0),
            message_count=len(messages),
            messages=messages[-100:],
            goal=(state.get("goal_active") or {}).get("condition"),
            pending_approval=approval,
        )

    async def detail(self, thread_id: str) -> Session:
        return self._session(thread_id, await self._snapshot(thread_id))

    async def sessions(self, limit: int) -> list[SessionSummary]:
        sessions = []
        for thread_id in self.runtime.list_thread_ids()[:limit]:
            session = await self.detail(thread_id)
            sessions.append(SessionSummary.model_validate(session.model_dump()))
        return sessions

    async def create(self) -> Session:
        thread_id = f"web_{uuid4().hex}"
        await self.runtime.initialize_session(thread_id)
        return await self.detail(thread_id)

    async def _result(self, thread_id: str, result: TurnOutcome | None) -> TurnResult:
        outcome = None
        if result is not None:
            outcome = Outcome(
                status=result.status, tokens=result.tokens, turns=result.turns,
                reply_text=result.reply_text if result.status != "error" else "模型请求失败，请检查服务日志。",
            )
        return TurnResult(session=await self.detail(thread_id), outcome=outcome)

    async def chat(self, thread_id: str, prompt: str) -> TurnResult:
        snapshot = await self._snapshot(thread_id)
        if snapshot.interrupts:
            raise APIError(409, "APPROVAL_REQUIRED", "请先处理当前工具审批。")
        if prompt.startswith("/") and (
            prompt not in {"/goal", "/status", "/continue"} and not prompt.startswith("/goal ")
        ):
            raise APIError(422, "INVALID_REQUEST", "网页支持 /goal、/status 和 /continue。")
        return await self._result(thread_id, await self.runtime.submit(prompt, thread_id=thread_id))

    async def approve(self, thread_id: str, interrupt_id: str, approved: bool) -> TurnResult:
        snapshot = await self._snapshot(thread_id)
        pending = self._approval(snapshot)
        if pending is None or pending.id != interrupt_id:
            raise APIError(409, "STALE_APPROVAL", "该审批已变化，请刷新会话。")
        return await self._result(thread_id, await self.runtime.resume_interrupt(approved, thread_id=thread_id))

    async def poll(self, thread_id: str) -> TurnResult:
        snapshot = await self._snapshot(thread_id)
        if snapshot.interrupts or snapshot.values.get("status") != "defer":
            return TurnResult(session=self._session(thread_id, snapshot), outcome=None)
        return await self._result(thread_id, await self.runtime.poll_ingress(thread_id=thread_id))
