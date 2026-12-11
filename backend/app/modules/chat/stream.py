"""Stream the main graph's text events while preserving the normal turn result."""
import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import aclosing
import json
import logging
from typing import Any

from anyio import CancelScope
from fastapi.responses import StreamingResponse
from starlette.types import Receive, Scope, Send

from backend.app.agent.engines.bus import DomainEvent

from ...core.errors import APIError
from .activity import project_activity
from .commands import goal_event
from .schemas import TurnResult
from .service import ChatService

logger = logging.getLogger(__name__)


async def stream_turn(
    service: ChatService, thread_id: str, action: Callable[[], Awaitable[TurnResult]],
) -> AsyncGenerator[str, None]:
    events: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=64)
    client_connected = True

    async def emit(frame: dict[str, Any]) -> None:
        if client_connected:
            await events.put(frame)

    async def forward(event: DomainEvent) -> None:
        if event.thread_id != thread_id:
            return
        if event.source == "main_graph" and event.topic == "llm.stream_start":
            await emit({"type": "start", "turn": event.payload["turn"]})
        elif event.source == "main_graph" and event.topic == "llm.stream_delta":
            await emit({"type": "delta", "text": event.payload["delta"]})
        elif event.source == "main_graph" and event.topic == "todo.updated":
            await emit({"type": "plan", "items": event.payload["items"]})
        elif event.topic == "goal.progress" and event.source in {"host", "main_graph"}:
            await emit({"type": "goal", "event": goal_event(event.payload).model_dump()})
        elif activity := project_activity(event.topic, event.source, event.payload):
            await emit({"type": "activity", "event": activity.model_dump(exclude_none=True)})

    loop = asyncio.get_running_loop()

    def permission_update(event: DomainEvent) -> None:
        if event.thread_id != thread_id or event.source != "permissions":
            return
        projected = (
            project_activity(event.topic, event.source, event.payload)
            if event.topic == "permission.reviewed"
            else None
        )
        def publish():
            if not client_connected:
                return
            if not events.full():
                events.put_nowait({"type": event.topic, "event": event.payload})
            if projected is not None and not events.full():
                events.put_nowait({"type": "activity", "event": projected.model_dump(exclude_none=True)})
        loop.call_soon_threadsafe(publish)

    async def run() -> None:
        try:
            async with service.operation():
                unsubscribe = service.runtime.bus.events.subscribe("*", forward)
                unwatch = service.runtime.bus.events.subscribe("permission.*", permission_update)
                try:
                    result = await action()
                finally:
                    unwatch()
                    unsubscribe()
        except APIError as error:
            await emit({"type": "error", "status": error.status, "code": error.code, "message": error.message})
        except Exception:
            logger.exception("Streaming chat operation failed")
            await emit({"type": "error", "status": 500, "code": "INTERNAL_ERROR", "message": "服务处理请求失败，请检查日志。"})
        else:
            await emit({"type": "result", "data": result.model_dump(mode="json")})

    operation = asyncio.create_task(run())
    try:
        while True:
            try:
                frame = await asyncio.wait_for(events.get(), timeout=15)
            except TimeoutError:
                yield "\n"
                continue
            yield json.dumps(frame, ensure_ascii=False) + "\n"
            if frame["type"] in {"result", "error"}:
                return
    finally:
        # A closed tab stops delivery. Let the active turn release its lock and
        # reach its checkpoint, including any already-approved tool execution.
        client_connected = False
        while not events.empty():
            events.get_nowait()
        with CancelScope(shield=True):
            await operation


class TurnStreamResponse(StreamingResponse):
    media_type = "application/x-ndjson"

    def __init__(self, service: ChatService, thread_id: str, action: Callable[[], Awaitable[TurnResult]]) -> None:
        self.frames = stream_turn(service, thread_id, action)
        super().__init__(self.frames, headers={"X-Accel-Buffering": "no"})

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # Also close the generator when ASGI fails to send a frame.
        async with aclosing(self.frames):
            await super().__call__(scope, receive, send)
