"""Wire the workspace event, ingress, and mailbox channels."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from backend.app.agent.engines.bus.events import EventBus
from backend.app.agent.engines.bus.ingress import IngressBus
from backend.app.agent.engines.bus.mailbox import MailboxBus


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
        metadata = envelope.get("metadata", {})
        thread_id = metadata.get("thread_id") or self.events.current_thread_id or self.default_thread_id
        req_id = metadata.get("request_id")
        suffix = f" (request_id={req_id})" if req_id else ""
        self.ingress.enqueue(
            kind="team.message",
            thread_id=thread_id,
            content=f"[{envelope.get('type', 'message')}{suffix}] from {envelope.get('from')}: {envelope.get('content')}",
            metadata=envelope,
        )
        self.events.publish("mailbox.lead_received", envelope, source="mailbox", thread_id=thread_id)
