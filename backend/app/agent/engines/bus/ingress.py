"""IngressBus: Unified inbound wakeup queue with explicit ack/nack delivery semantics."""
from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
import secrets
import threading
import time
from typing import Any, Literal

from backend.app.infra.storage import atomic_write_json, read_json_or_default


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
        if self._persist_path is not None:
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

    def _commit(self, events: dict[str, InboundEvent]) -> None:
        """Publish the staged queue only after its durable snapshot succeeds."""
        if self._persist_path is not None:
            atomic_write_json(self._persist_path, [asdict(event) for event in events.values()])
        self._events = events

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
            self._commit({**self._events, ev.id: ev})
            self._cond.notify_all()
        return ev

    def has_pending(
        self,
        thread_id: str | None = None,
        *,
        kinds: set[str] | None = None,
        exclude_kinds: set[str] | None = None,
    ) -> bool:
        with self._lock:
            return any(
                ev.status == "pending"
                and (thread_id is None or ev.thread_id == thread_id)
                and (kinds is None or ev.kind in kinds)
                and (exclude_kinds is None or ev.kind not in exclude_kinds)
                for ev in self._events.values()
            )

    def has_job_event(self, job_id: str) -> bool:
        """Return True if any pending or inflight event belongs to `job_id`."""
        with self._lock:
            return any(
                ev.kind == "cron.fired" and ev.metadata.get("job_id") == job_id
                for ev in self._events.values()
            )

    def discard_job_events(self, job_id: str) -> None:
        """Remove unconsumed pending events for a cancelled cron job."""
        with self._lock:
            remaining = {
                eid: ev
                for eid, ev in self._events.items()
                if not (
                    ev.status == "pending"
                    and ev.kind == "cron.fired"
                    and ev.metadata.get("job_id") == job_id
                )
            }
            if len(remaining) != len(self._events):
                self._commit(remaining)

    def pending_thread_ids(
        self,
        *,
        kinds: set[str] | None = None,
        min_age_seconds: float = 0.0,
    ) -> list[str]:
        """Return distinct thread_ids ordered by earliest matching pending event."""
        cutoff = time.time() - min_age_seconds if min_age_seconds > 0 else None
        earliest: dict[str, float] = {}
        with self._lock:
            for ev in self._events.values():
                if ev.status != "pending":
                    continue
                if kinds is not None and ev.kind not in kinds:
                    continue
                if cutoff is not None and ev.created_at > cutoff:
                    continue
                prev = earliest.get(ev.thread_id)
                if prev is None or ev.created_at < prev:
                    earliest[ev.thread_id] = ev.created_at
        return [tid for tid, _ in sorted(earliest.items(), key=lambda item: item[1])]

    def lease_pending(
        self,
        thread_id: str = "default",
        *,
        exclude_kinds: set[str] | None = None,
    ) -> list[InboundEvent]:
        """Claim matching pending events for thread_id as 'inflight' until ack() or nack()."""
        with self._lock:
            leased = {
                ev.id: replace(ev, status="inflight")
                for ev in self._events.values()
                if ev.thread_id == thread_id
                and ev.status == "pending"
                and (exclude_kinds is None or ev.kind not in exclude_kinds)
            }
            if leased:
                self._commit({**self._events, **leased})
            return list(leased.values())

    def ack(self, event_ids: list[str]) -> None:
        """Permanently remove delivered events once the model turn commits."""
        if not event_ids:
            return
        id_set = set(event_ids)
        with self._lock:
            if id_set.intersection(self._events):
                self._commit({eid: ev for eid, ev in self._events.items() if eid not in id_set})

    def nack(self, event_ids: list[str]) -> None:
        """Roll back inflight events to pending if an LLM call or cycle aborts."""
        if not event_ids:
            return
        with self._cond:
            pending = {
                eid: replace(self._events[eid], status="pending")
                for eid in event_ids
                if eid in self._events and self._events[eid].status == "inflight"
            }
            if pending:
                self._commit({**self._events, **pending})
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
