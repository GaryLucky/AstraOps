"""IngressBus: Unified inbound wakeup queue with explicit ack/nack delivery semantics."""
from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass, field
from pathlib import Path
import secrets
import threading
import time
from typing import Any, Literal

from astraops.infra.storage import atomic_write_json, read_json_or_default


@dataclass
class InboundEvent:
    id: str
    kind: Literal["cron.fired", "background.completed", "team.message", "external.trigger"]
    thread_id: str
    content: str
    metadata: dict[str, Any] = field(default_factory=dict)
    status: Literal["pending", "inflight"] = "pending"
    created_at: float = field(default_factory=time.time)


class IngressBus:
    """Replaces ad-hoc polling over cron_queue, background_results, and lead inbox.

    Supports lease -> ack / nack so failed LLM turns automatically roll back
    undelivered scheduled/background events without losing notifications.
    """

    def __init__(self, persist_path: Path | None = None) -> None:
        self._persist_path = persist_path
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._events: dict[str, InboundEvent] = {}
        self._order: list[str] = []
        if self._persist_path and self._persist_path.exists():
            self._load()

    def _load(self) -> None:
        if not self._persist_path:
            return
        raw = read_json_or_default(self._persist_path, [])
        if isinstance(raw, list):
            for item in raw:
                if isinstance(item, dict) and "id" in item:
                    # Any previously inflight item on crash reverts to pending.
                    item["status"] = "pending"
                    ev = InboundEvent(**item)
                    self._events[ev.id] = ev
                    self._order.append(ev.id)

    def _flush(self) -> None:
        if not self._persist_path:
            return
        payload = [asdict(self._events[eid]) for eid in self._order if eid in self._events]
        atomic_write_json(self._persist_path, payload)

    def enqueue(
        self,
        *,
        kind: Literal["cron.fired", "background.completed", "team.message", "external.trigger"],
        content: str,
        thread_id: str = "default",
        metadata: dict[str, Any] | None = None,
    ) -> InboundEvent:
        ev = InboundEvent(
            id=f"ing_{secrets.token_hex(6)}",
            kind=kind,
            thread_id=thread_id,
            content=content,
            metadata=dict(metadata or {}),
        )
        with self._cond:
            self._events[ev.id] = ev
            self._order.append(ev.id)
            self._flush()
            self._cond.notify_all()
        return ev

    def has_pending(self, thread_id: str | None = None) -> bool:
        with self._lock:
            return any(
                ev.status == "pending" and (thread_id is None or ev.thread_id == thread_id)
                for ev in self._events.values()
            )

    def lease_pending(self, thread_id: str = "default") -> list[InboundEvent]:
        """Claim all pending events for thread_id as 'inflight' until ack() or nack()."""
        leased: list[InboundEvent] = []
        with self._lock:
            for eid in self._order:
                ev = self._events.get(eid)
                if ev and ev.thread_id == thread_id and ev.status == "pending":
                    ev.status = "inflight"
                    leased.append(ev)
            if leased:
                self._flush()
        return leased

    def ack(self, event_ids: list[str]) -> None:
        """Permanently remove delivered events once the model turn commits."""
        if not event_ids:
            return
        id_set = set(event_ids)
        with self._lock:
            for eid in id_set:
                self._events.pop(eid, None)
            self._order = [eid for eid in self._order if eid not in id_set]
            self._flush()

    def nack(self, event_ids: list[str]) -> None:
        """Roll back inflight events to pending if an LLM call or cycle aborts."""
        if not event_ids:
            return
        with self._cond:
            changed = False
            for eid in event_ids:
                ev = self._events.get(eid)
                if ev and ev.status == "inflight":
                    ev.status = "pending"
                    changed = True
            if changed:
                self._flush()
                self._cond.notify_all()

    def wait_for_pending(self, thread_id: str | None = None, timeout: float = 0.25) -> bool:
        deadline = time.monotonic() + timeout
        with self._cond:
            while not self.has_pending(thread_id):
                rem = deadline - time.monotonic()
                if rem <= 0:
                    return False
                self._cond.wait(rem)
            return True

    async def await_pending(self, thread_id: str | None = None, timeout: float = 0.25) -> bool:
        return await asyncio.to_thread(self.wait_for_pending, thread_id, timeout)
