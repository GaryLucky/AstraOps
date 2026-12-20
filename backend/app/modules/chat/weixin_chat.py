"""One opt-in, owner-only iLink conversation per Web workspace."""
import asyncio
from contextlib import suppress
from hashlib import sha256
import logging
import secrets
import time

import httpx
from pydantic import BaseModel, StrictBool

from backend.app.infra.text import extract_message_text, message_role

from ...core.errors import APIError
from .weixin import bridge
from .weixin_approval import DECISION, STALE, WeixinApprovals

logger = logging.getLogger(__name__)


class ChatSwitch(BaseModel):
    enabled: StrictBool


class WeixinChat:
    def __init__(self, service, operation: asyncio.Lock):
        self.service = service
        self.runtime = service.runtime
        self.workspace = self.runtime.workspace
        self.operation = operation
        self.task = None
        self.error = ""
        self.thread_id = ""

    def status(self):
        return {"enabled": self.task is not None and not self.task.done(),
                "thread_id": self.thread_id, "error": self.error}

    def start(self):
        if self.status()["enabled"] or not bridge.state_path(self.workspace).is_file():
            return
        try:
            state = bridge.load_state(self.workspace)
            self.thread_id = state.get("chat_thread", "")
            if self.thread_id and state.get("chat_since") and state.get("context"):
                self.task = asyncio.create_task(self._listen(state))
        except (ValueError, OSError, AttributeError, bridge.BridgeError):
            self.error = "无法读取微信配置，请重新扫码。"

    async def stop(self):
        task, self.task = self.task, None
        if task:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    async def configure(self, enabled):
        try:
            state = bridge.load_state(self.workspace)
        except (OSError, ValueError, bridge.BridgeError):
            raise APIError(409, "WEIXIN_NOT_BOUND", "请先扫码绑定微信。") from None
        if not state.get("context"):
            raise APIError(409, "WEIXIN_NOT_BOUND", "请先完成微信单聊确认。")
        if enabled and self.status()["enabled"]:
            return self.status()
        if enabled:
            thread = state.setdefault("chat_thread", "weixin_" + secrets.token_hex(12))
            if not (await self.runtime.session_snapshot(thread)).created_at:
                await self.runtime.initialize_session(thread)
                self.runtime.permissions.set_mode(thread, "read_only")
                self.runtime.session_titles.set_custom(thread, "微信 · ClawBot")
            state["chat_since"] = time.time_ns() // 1_000_000
        else:
            state.pop("chat_since", None)
        bridge.save_state(state, self.workspace)
        await self.stop()
        self.error = ""
        self.start()
        return self.status()

    def _current(self, state):
        latest = bridge.load_state(self.workspace)
        return all(latest.get(key) == state.get(key)
                   for key in ("token", "owner", "chat_thread", "chat_since"))

    async def _listen(self, state):
        self.approvals = WeixinApprovals()
        self.pending = None
        self.turns = asyncio.Queue()
        async with asyncio.TaskGroup() as tasks:
            turns = tasks.create_task(self._turns())
            monitor = tasks.create_task(self._monitor(state))
            try:
                await self._receive(state)
            finally:
                turns.cancel()
                monitor.cancel()

    async def _receive(self, state):
        delay = 1
        async with httpx.AsyncClient() as client:
            while True:
                try:
                    if not self._current(state):
                        return
                    reply = await bridge.updates(client, state)
                    if not self._current(state):
                        return
                    if delay > 1:
                        self.error = ""
                    await self._consume(state, reply)
                    delay = 1
                except Exception as exc:
                    self.error = str(exc) if isinstance(exc, bridge.BridgeError) else "微信对话异常，正在重试。"
                    logger.warning("Weixin chat failed (%s)", type(exc).__name__)
                    delay = min(delay * 2, 60)
                await asyncio.sleep(delay)

    async def _consume(self, state, reply):
        for msg in bridge.owner_messages(state, reply):
            if msg.get("message_state") == 1:
                continue
            created = msg.get("create_time_ms")
            if created is not None:
                try:
                    if int(created) < state["chat_since"]:
                        continue
                except (ValueError, TypeError):
                    continue
            text = bridge.message_text(msg)
            if not text:
                continue
            key = msg.get("message_id") or msg.get("client_id") or (created, msg["context_token"], text)
            fingerprint = sha256(str(key).encode()).hexdigest()
            recent = state.get("chat_seen", [])
            if fingerprint in recent:
                continue
            if not self._current(state):
                return
            state["chat_seen"] = [*recent[-127:], fingerprint]
            state["context"] = msg["context_token"]
            bridge.save_state(state, self.workspace)
            # Worker decisions must bypass the lock held by a running lead turn.
            match = DECISION.fullmatch(text)
            if match:
                ticket = self.approvals.lookup(match[2])
                approved = match[1].lower() not in ("拒绝", "deny")
                if not ticket:
                    await self._send(state, STALE)
                elif ticket.worker:
                    ok = self.runtime.permissions.decide(state["chat_thread"], ticket.key, approved, "once")
                    answer = "已同意本次操作。" if approved else "已拒绝本次操作。"
                    await self._send(state, answer if ok else STALE)
                else:
                    self.turns.put_nowait((state.copy(), text))
            elif text in ("待审批", "/审批"):
                notices = await self._notices(state, repeat=True)
                for notice in notices or ["当前微信会话没有待审批请求。"]:
                    await self._send(state, notice)
            elif text.startswith(("同意", "允许", "批准", "拒绝", "/approve", "/deny")):
                await self._send(state, "请回复「同意 编号」或「拒绝 编号」。回复「待审批」查看编号。")
            else:
                self.turns.put_nowait((state.copy(), text))
        cursor = reply.get("get_updates_buf")
        if cursor and cursor != state.get("cursor") and self._current(state):
            state["cursor"] = cursor
            bridge.save_state(state, self.workspace)

    async def _turns(self):
        while True:
            state, text = await self.turns.get()
            try:
                async with self.operation:
                    if not self._current(state):
                        continue
                    answer = await self._answer(state, text)
                if answer:
                    await self._send(state, answer)
            except Exception as exc:
                logger.warning("Weixin agent turn failed (%s)", type(exc).__name__)
                self.error = "处理失败，请在工作台查看微信会话。"
                await self._send(state, self.error)

    async def _answer(self, state, text):
        thread = state["chat_thread"]
        match = DECISION.fullmatch(text)
        if match:
            ticket = self.approvals.lookup(match[2])
            if not ticket or ticket.worker:
                return STALE
            approved = match[1].lower() not in ("拒绝", "deny")
            try:
                turn = await self.service.approve(thread, ticket.key, approved, "once")
            except APIError as exc:
                if exc.code == "STALE_APPROVAL":
                    return STALE
                raise
            self.pending = None
            result = turn.outcome
            prefix = "已同意本次操作。" if approved else "已拒绝本次操作。"
        else:
            if text.startswith("/"):
                return "请在 AstraOps 工作台使用命令。"
            if len(text) > 16000:
                return "消息过长，请拆成几条发送。"
            snapshot = await self.runtime.session_snapshot(thread)
            if snapshot.interrupts:
                return "请先处理审批。回复「待审批」查看详情。"
            if snapshot.values.get("status") == "defer":
                return "微信会话仍在等待后台结果。"
            result = await self.runtime.submit(text, thread_id=thread)
            prefix = ""
        if result.status in ("interrupted", "defer"):
            snapshot = await self.runtime.session_snapshot(thread)
            self.pending = (snapshot.values.get("active_message_id"), state)
            if snapshot.interrupts:
                return prefix
            return prefix + "任务正在后台执行，完成后会在这里回复。"
        if result.status == "error":
            return prefix + "模型请求失败，请在工作台检查模型连接。"
        return (prefix + "\n" + (result.reply_text.strip() or "本次没有文字结果，请到工作台查看。")).strip()

    async def _notices(self, state, *, repeat=False):
        thread = state["chat_thread"]
        snapshot = await self.runtime.session_snapshot(thread)
        main = self.service._approval(snapshot)
        cards = [(True, card["request_id"], card) for card in self.runtime.permissions.pending(thread)]
        if main:
            cards.append((False, main.id, main.model_dump()))
        return self.approvals.sync(cards, repeat=repeat)

    async def _monitor(self, state):
        while True:
            try:
                if not self._current(state):
                    return
                for notice in await self._notices(state):
                    await self._send(state, notice)
                if self.pending and not self.operation.locked():
                    await self._follow_up()
            except Exception as exc:
                logger.warning("Weixin approval monitor failed (%s)", type(exc).__name__)
                self.error = "微信审批同步异常，请在工作台查看。"
            await asyncio.sleep(1)

    async def _follow_up(self):
        async with self.operation:
            message_id, state = self.pending
            snapshot = await self.runtime.session_snapshot(state["chat_thread"])
            values = snapshot.values
            if values.get("active_message_id") != message_id:
                self.pending = None
                return
            if snapshot.interrupts or values.get("status") in ("defer", "running"):
                return
            self.pending = None
            messages = values.get("messages", [])
            answer = ""
            if messages and message_role(messages[-1]) == "assistant" and values.get("status") != "error":
                answer = extract_message_text(messages[-1])
        await self._send(state, answer or "任务已结束，请到工作台查看结果。")

    async def _send(self, state, answer):
        if not self._current(state):
            return
        if len(answer) > 3500:
            answer = answer[:3500] + "\n…完整回复请在 AstraOps 工作台查看。"
        try:
            await asyncio.to_thread(bridge.send, answer, state.copy())
            self.error = ""
        except bridge.BridgeError:
            # A missing receipt does not prove that the message failed to arrive.
            self.error = "微信回复未取得明确回执，请检查手机或工作台会话。"
            logger.warning("Weixin reply was not acknowledged")
