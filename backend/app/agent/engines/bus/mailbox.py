"""MailboxBus: Persistent point-to-point agent mailbox + request/response protocol tracker."""
from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import dataclass, field
import json
from pathlib import Path
import re
import secrets
import threading
import time
from typing import Any, Callable

from backend.app.infra.storage import append_line_resilient

VALID_AGENT_NAME = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
RESERVED_LEAD_NAMES = {"lead", "agent"}


def is_valid_agent_name(name: str) -> bool:
    return bool(VALID_AGENT_NAME.fullmatch(name))


@dataclass
class ProtocolRequest:
    request_id: str
    protocol_type: str  # e.g. 'plan_approval' | 'shutdown'
    sender: str
    target: str
    payload: str
    status: str = "pending"  # 'pending' | 'approved' | 'rejected'
    task_id: str | None = None
    work_version: int | None = None
    created_at: float = field(default_factory=time.time)
    thread_id: str | None = None
    worker_instance: str | None = None


class MailboxBus:
    """Durable JSONL mailbox per recipient with cross-thread wakeup and protocol correlation."""

    def __init__(
        self,
        mailbox_dir: Path,
        *,
        on_lead_message: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.mailbox_dir = mailbox_dir.resolve()
        self._on_lead_message = on_lead_message
        self._lock = threading.RLock()
        self._changed = threading.Condition(self._lock)
        self._requests: dict[str, ProtocolRequest] = {}
        self._waiters: dict[str, set[asyncio.Future[None]]] = {}

    def _inbox_path(self, agent: str) -> Path:
        if not is_valid_agent_name(agent):
            raise ValueError(f"Invalid mailbox recipient name: {agent!r}")
        path = (self.mailbox_dir / f"{agent}.jsonl").resolve()
        if not path.is_relative_to(self.mailbox_dir):
            raise ValueError(f"Mailbox path escapes root: {agent!r}")
        return path

    def _drain_unlocked(self, agent: str) -> list[dict[str, Any]]:
        inbox = self._inbox_path(agent)
        if not inbox.exists():
            return []
        msgs = [
            json.loads(line)
            for line in inbox.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        inbox.unlink(missing_ok=True)
        return msgs

    def send(
        self,
        from_agent: str,
        to_agent: str,
        content: str,
        *,
        msg_type: str = "message",
        metadata: dict[str, Any] | None = None,
        inbox: str | None = None,
    ) -> dict[str, Any]:
        if not is_valid_agent_name(from_agent) or not is_valid_agent_name(to_agent):
            raise ValueError("Invalid sender or recipient agent name")
        envelope = {
            "from": from_agent,
            "to": to_agent,
            "content": content,
            "type": msg_type,
            "ts": time.time(),
            "metadata": dict(metadata or {}),
        }
        with self._changed:
            self.mailbox_dir.mkdir(parents=True, exist_ok=True)
            address = inbox or to_agent
            path = self._inbox_path(address)
            append_line_resilient(path, json.dumps(envelope, ensure_ascii=False))
            self._changed.notify_all()
            for waiter in self._waiters.get(address, ()):
                with suppress(RuntimeError):
                    waiter.get_loop().call_soon_threadsafe(self._wake_waiter, waiter)

        if to_agent in RESERVED_LEAD_NAMES and self._on_lead_message is not None:
            self._on_lead_message(envelope)
        return envelope

    def peek(self, agent: str) -> bool:
        with self._lock:
            inbox = self._inbox_path(agent)
            return inbox.exists() and inbox.stat().st_size > 0

    def read_inbox(self, agent: str, *, route_protocol: bool = False) -> list[dict[str, Any]]:
        with self._lock:
            msgs = self._drain_unlocked(agent)
        if route_protocol:
            for msg in msgs:
                meta = msg.get("metadata", {})
                req_id = meta.get("request_id", "")
                mtype = msg.get("type", "")
                if req_id and mtype in {"shutdown_response", "plan_approval_response"}:
                    self.resolve_protocol_response(
                        response_type=mtype,
                        request_id=req_id,
                        approve=bool(meta.get("approve", False)),
                        from_agent=msg.get("from", ""),
                        to_agent=msg.get("to", ""),
                    )
        return msgs

    def wait_for_messages(self, agent: str, timeout: float | None = 1.0) -> list[dict[str, Any]]:
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._changed:
            while not self.peek(agent):
                rem = None if deadline is None else deadline - time.monotonic()
                if rem is not None and rem <= 0:
                    return []
                self._changed.wait(rem)
            return self._drain_unlocked(agent)

    @staticmethod
    def _wake_waiter(waiter: asyncio.Future[None]) -> None:
        if not waiter.done():
            waiter.set_result(None)

    async def await_messages(self, agent: str, timeout: float | None = 1.0) -> list[dict[str, Any]]:
        loop = asyncio.get_running_loop()
        try:
            async with asyncio.timeout(timeout):
                while True:
                    with self._lock:
                        messages = self._drain_unlocked(agent)
                        if messages:
                            return messages
                        waiter = loop.create_future()
                        self._waiters.setdefault(agent, set()).add(waiter)
                    try:
                        await waiter
                    finally:
                        with self._lock:
                            waiters = self._waiters[agent]
                            waiters.discard(waiter)
                            if not waiters:
                                del self._waiters[agent]
        except TimeoutError:
            return []

    def create_protocol_request(
        self,
        *,
        protocol_type: str,
        sender: str,
        target: str,
        payload: str,
        task_id: str | None = None,
        work_version: int | None = None,
        thread_id: str | None = None,
        worker_instance: str | None = None,
    ) -> ProtocolRequest:
        with self._lock:
            req_id = f"req_{secrets.token_hex(4)}"
            req = ProtocolRequest(
                request_id=req_id,
                protocol_type=protocol_type,
                sender=sender,
                target=target,
                payload=payload,
                task_id=task_id,
                work_version=work_version,
                thread_id=thread_id,
                worker_instance=worker_instance,
            )
            self._requests[req_id] = req
            return req

    def get_protocol_request(self, request_id: str) -> ProtocolRequest | None:
        with self._lock:
            return self._requests.get(request_id)

    def resolve_protocol_response(
        self,
        *,
        response_type: str,
        request_id: str,
        approve: bool,
        from_agent: str,
        to_agent: str,
    ) -> bool:
        expected_map = {
            "permission": "permission_response",
            "shutdown": "shutdown_response",
            "plan_approval": "plan_approval_response",
        }
        with self._lock:
            req = self._requests.get(request_id)
            if not req or req.status != "pending":
                return False
            if expected_map.get(req.protocol_type) != response_type:
                return False
            if from_agent != req.target or to_agent != req.sender:
                return False
            req.status = "approved" if approve else "rejected"
            return True

    @staticmethod
    def format_events(messages: list[dict[str, Any]]) -> str:
        lines: list[str] = []
        for msg in messages:
            req_id = msg.get("metadata", {}).get("request_id")
            suffix = f" request_id={req_id}" if req_id else ""
            lines.append(f"[{msg.get('type', 'message')}{suffix}] {msg.get('from')}: {msg.get('content')}")
        return "[Team events]\n" + "\n".join(lines)
