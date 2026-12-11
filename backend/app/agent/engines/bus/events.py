"""EventBus: Domain Pub/Sub observability + ordered synchronous Interceptor chain."""
from __future__ import annotations

from collections import deque
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import fnmatch
import inspect
import threading
import time
from typing import Any, Literal


@dataclass(frozen=True)
class DomainEvent:
    topic: str
    payload: dict[str, Any] = field(default_factory=dict)
    source: str = "system"
    timestamp: float = field(default_factory=time.time)
    thread_id: str | None = None


@dataclass(frozen=True)
class InterceptVerdict:
    action: Literal["allow", "deny", "review", "confirm", "escalate"] = "allow"
    reason: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)


SubscriberFn = Callable[[DomainEvent], Any | Awaitable[Any]]
InterceptorFn = Callable[[dict[str, Any]], InterceptVerdict | None]


class EventBus:
    """Decouples cross-engine notifications, observability, and pre-action interceptors."""

    def __init__(self, *, history_limit: int = 500) -> None:
        self._lock = threading.RLock()
        self._subscribers: list[tuple[str, SubscriberFn]] = []
        self._interceptors: dict[str, list[tuple[int, InterceptorFn]]] = {}
        self._history: deque[DomainEvent] = deque(maxlen=history_limit)
        self._thread_id: ContextVar[str | None] = ContextVar("event_thread_id", default=None)

    @property
    def current_thread_id(self) -> str | None:
        return self._thread_id.get()

    @contextmanager
    def session(self, thread_id: str) -> Iterator[None]:
        token = self._thread_id.set(thread_id)
        try:
            yield
        finally:
            self._thread_id.reset(token)

    def subscribe(self, pattern: str, callback: SubscriberFn) -> Callable[[], None]:
        """Subscribe to exact topic or glob pattern (e.g., 'workflow.*', '*')."""
        entry = (pattern, callback)
        with self._lock:
            self._subscribers.append(entry)

        def _unsubscribe() -> None:
            with self._lock:
                if entry in self._subscribers:
                    self._subscribers.remove(entry)

        return _unsubscribe

    def publish(
        self,
        topic: str,
        payload: dict[str, Any] | None = None,
        *,
        source: str = "system",
        ephemeral: bool = False,
        thread_id: str | None = None,
    ) -> DomainEvent:
        """Publish a domain event synchronously (ephemeral=True skips history buffer)."""
        event = DomainEvent(
            topic=topic, payload=dict(payload or {}), source=source,
            thread_id=thread_id if thread_id is not None else self.current_thread_id,
        )
        with self._lock:
            if not ephemeral:
                self._history.append(event)
            targets = [
                cb for pat, cb in self._subscribers if pat == "*" or fnmatch.fnmatch(topic, pat)
            ]
        for cb in targets:
            if not inspect.iscoroutinefunction(cb):
                try:
                    cb(event)
                except Exception:
                    pass
        return event

    async def apublish(
        self,
        topic: str,
        payload: dict[str, Any] | None = None,
        *,
        source: str = "system",
        ephemeral: bool = False,
        thread_id: str | None = None,
    ) -> DomainEvent:
        """Publish a domain event supporting both sync and async subscribers."""
        event = DomainEvent(
            topic=topic, payload=dict(payload or {}), source=source,
            thread_id=thread_id if thread_id is not None else self.current_thread_id,
        )
        with self._lock:
            if not ephemeral:
                self._history.append(event)
            targets = [
                cb for pat, cb in self._subscribers if pat == "*" or fnmatch.fnmatch(topic, pat)
            ]
        for cb in targets:
            try:
                res = cb(event)
                if inspect.isawaitable(res):
                    await res
            except Exception:
                pass
        return event

    def register_interceptor(
        self, stage: str, fn: InterceptorFn, *, priority: int = 100
    ) -> None:
        """Register an ordered interceptor for stages like 'user_prompt' or 'pre_tool_use'."""
        with self._lock:
            bucket = self._interceptors.setdefault(stage, [])
            bucket.append((priority, fn))
            bucket.sort(key=lambda item: item[0])

    def run_interceptors(self, stage: str, context: dict[str, Any]) -> InterceptVerdict:
        """Deny takes precedence over every consent or delegated decision."""
        with self._lock:
            chain = list(self._interceptors.get(stage, []))
        best = InterceptVerdict()
        rank = {"allow": 0, "review": 1, "escalate": 2, "confirm": 3}
        for _, fn in chain:
            verdict = fn(context)
            if verdict is None:
                continue
            if verdict.action == "deny":
                return verdict
            if verdict.action not in rank:
                return InterceptVerdict("deny", "Invalid policy decision")
            if rank[verdict.action] > rank[best.action]:
                best = verdict
        return best

    def recent_events(self, pattern: str = "*") -> list[DomainEvent]:
        with self._lock:
            return [
                ev
                for ev in self._history
                if pattern == "*" or fnmatch.fnmatch(ev.topic, pattern)
            ]
