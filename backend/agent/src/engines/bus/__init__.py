"""AstraBus: Unified 3-channel Bus Engine (EventBus + IngressBus + MailboxBus)."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from astraops.engines.bus.events import DomainEvent, EventBus, InterceptVerdict
from astraops.engines.bus.ingress import InboundEvent, IngressBus
from astraops.engines.bus.mailbox import (
    RESERVED_LEAD_NAMES,
    MailboxBus,
    ProtocolRequest,
    is_valid_agent_name,
)


class AstraBus:
    """Central nervous system connecting external async engines, multi-agent mailboxes, and LangGraph."""

    def __init__(self, workspace: Path, *, default_thread_id: str = "default") -> None:
        self.workspace = workspace.resolve()
        self.default_thread_id = default_thread_id
        self.events = EventBus()
        self.ingress = IngressBus(persist_path=self.workspace / ".agent" / "ingress_queue.json")
        self.mailbox = MailboxBus(
            mailbox_dir=self.workspace / ".mailboxes",
            on_lead_message=self._forward_lead_mail_to_ingress,
        )

    def _forward_lead_mail_to_ingress(self, envelope: dict[str, Any]) -> None:
        thread_id = self.events.current_thread_id or self.default_thread_id
        req_id = envelope.get("metadata", {}).get("request_id")
        suffix = f" (request_id={req_id})" if req_id else ""
        self.ingress.enqueue(
            kind="team.message",
            thread_id=thread_id,
            content=f"[{envelope.get('type', 'message')}{suffix}] from {envelope.get('from')}: {envelope.get('content')}",
            metadata=envelope,
        )
        self.events.publish("mailbox.lead_received", envelope, source="mailbox", thread_id=thread_id)


__all__ = [
    "AstraBus",
    "DomainEvent",
    "EventBus",
    "InboundEvent",
    "IngressBus",
    "InterceptVerdict",
    "MailboxBus",
    "ProtocolRequest",
    "RESERVED_LEAD_NAMES",
    "is_valid_agent_name",
]
