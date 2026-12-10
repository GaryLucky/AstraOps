"""TeamEngine: Multi-agent teammates powered by LangChain `create_agent`, MailboxBus, and TaskWorktreeEngine."""
from __future__ import annotations

import asyncio
from dataclasses import asdict
import json
import threading
from typing import Any

from langchain.agents import create_agent
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import HumanMessage
from langchain_core.tools import BaseTool, tool

from astraops.engines.background import BackgroundEngine
from astraops.engines.bus import (
    RESERVED_LEAD_NAMES,
    AstraBus,
    DomainEvent,
    is_valid_agent_name,
)
from astraops.engines.task_worktree import TaskRecord, TaskWorktreeEngine
from astraops.infra.text import extract_message_text
from astraops.tools.filesystem import build_filesystem_tools


class TeamEngine:
    """Coordinates autonomous worker teammates over MailboxBus without shared globals."""

    def __init__(
        self,
        *,
        model: BaseChatModel,
        bus: AstraBus,
        task_engine: TaskWorktreeEngine,
        background_engine: BackgroundEngine,
    ) -> None:
        self.model = model
        self.bus = bus
        self.task_engine = task_engine
        self.background_engine = background_engine

        self._lock = threading.RLock()
        self._states: dict[str, str] = {}  # name -> 'working' | 'idle' | 'stopping' | 'stopped'
        self._plan_gates: dict[str, str] = {}  # name -> 'not_required' | 'required' | 'submitted' | 'approved'
        self._stop_flags: set[str] = set()

        # Subscribe to task assignment changes on EventBus instead of legacy globals()
        self.bus.events.subscribe("task.assignment_changed", self._on_assignment_changed)
        self.bus.events.subscribe("task.assignment_released", self._on_assignment_released)
        self.task_engine.can_complete_gate = self._check_plan_gate

    def _on_assignment_changed(self, event: DomainEvent) -> None:
        owner = str(event.payload.get("owner", ""))
        with self._lock:
            if owner in self._plan_gates and self._plan_gates[owner] != "not_required":
                self._plan_gates[owner] = "required"

    def _on_assignment_released(self, event: DomainEvent) -> None:
        owner = str(event.payload.get("owner", ""))
        with self._lock:
            if owner in self._plan_gates:
                self._plan_gates[owner] = "not_required"

    def _check_plan_gate(self, owner: str, task: TaskRecord) -> tuple[bool, str]:
        with self._lock:
            gate = self._plan_gates.get(owner, "not_required")
        if gate in {"required", "submitted"}:
            return False, f"Cannot complete {task.id}: plan approval is still '{gate}' for '{owner}'"
        return True, ""

    def has_active_workers(self) -> bool:
        with self._lock:
            return any(st in {"working", "stopping"} for st in self._states.values())

    def list_teammates(self) -> dict[str, str]:
        with self._lock:
            return dict(self._states)

    def _build_teammate_tools(self, name: str) -> list[BaseTool]:
        fs_tools = build_filesystem_tools(
            resolve_cwd=lambda: self.task_engine.cwd_for_owner(name),
            background_engine=self.background_engine,
            include_write_tools=True,
            include_todo_and_compact=False,
        )

        @tool
        def send_message(to_agent: str, content: str) -> str:
            """Send a mailbox message to 'lead' or another teammate."""
            self.bus.mailbox.send(name, to_agent, content)
            return f"Sent message to {to_agent}"

        @tool
        def claim_next_task() -> str:
            """Claim the next unblocked task from the workspace Task DAG."""
            rec = self.task_engine.claim_next_unclaimed(name)
            return json.dumps(asdict(rec), ensure_ascii=False) if rec else "No unclaimed tasks available"

        @tool
        def complete_my_task(task_id: str) -> str:
            """Mark your assigned task as completed."""
            rec = self.task_engine.complete_task(task_id, owner=name)
            return json.dumps(asdict(rec), ensure_ascii=False)

        @tool
        def submit_plan(plan_text: str) -> str:
            """Submit an implementation plan to lead for approval when plan gate is active."""
            ver = self.task_engine.assignment_version(name)
            req = self.bus.mailbox.create_protocol_request(
                protocol_type="plan_approval",
                sender=name,
                target="lead",
                payload=plan_text,
                work_version=ver,
            )
            with self._lock:
                self._plan_gates[name] = "submitted"
            self.bus.mailbox.send(
                name,
                "lead",
                plan_text,
                msg_type="plan_approval_request",
                metadata={"request_id": req.request_id},
            )
            return f"Submitted plan ({req.request_id}); wait for lead approval."

        return [*fs_tools, send_message, claim_next_task, complete_my_task, submit_plan]

    def spawn_teammate(self, name: str, prompt: str, *, require_plan: bool = False) -> str:
        if not is_valid_agent_name(name) or name in RESERVED_LEAD_NAMES:
            raise ValueError(f"Invalid or reserved teammate name: {name!r}")
        with self._lock:
            if self._states.get(name) in {"working", "idle", "stopping"}:
                return f"Teammate '{name}' is already active ({self._states[name]})"
            self._states[name] = "working"
            self._plan_gates[name] = "required" if require_plan else "not_required"
            self._stop_flags.discard(name)

        thread_id = self.bus.events.current_thread_id or self.bus.default_thread_id

        def _worker_thread() -> None:
            with self.bus.events.session(thread_id):
                asyncio.run(self._teammate_loop(name, prompt))

        threading.Thread(target=_worker_thread, daemon=True, name=f"teammate-{name}").start()
        self.bus.events.publish("team.spawned", {"name": name}, source="team", thread_id=thread_id)
        return f"Spawned teammate '{name}'"

    async def _teammate_loop(self, name: str, initial_prompt: str) -> None:
        tools = self._build_teammate_tools(name)
        agent_graph = create_agent(
            model=self.model,
            tools=tools,
            system_prompt=(
                f"You are teammate '{name}' collaborating with 'lead'. "
                "Use tools to complete assigned tasks inside your workspace/worktree and send findings to 'lead'."
            ),
        )
        history: list[Any] = [HumanMessage(content=initial_prompt)]

        try:
            while True:
                with self._lock:
                    if name in self._stop_flags:
                        break
                    self._states[name] = "working"

                result = await agent_graph.ainvoke(
                    {"messages": history},
                    config={"recursion_limit": 24},
                )
                history = list(result.get("messages", history))
                reply_txt = extract_message_text(history[-1]) if history else ""
                if reply_txt:
                    self.bus.mailbox.send(name, "lead", reply_txt)

                with self._lock:
                    if name in self._stop_flags:
                        break
                    self._states[name] = "idle"

                incoming = await self.bus.mailbox.await_messages(name, timeout=0.5)
                if not incoming:
                    # One-shot completion unless follow-up messages arrive promptly
                    break

                stop_now = False
                for msg in incoming:
                    mtype = msg.get("type", "message")
                    meta = msg.get("metadata", {})
                    if mtype == "shutdown_request":
                        req_id = str(meta.get("request_id", ""))
                        self.bus.mailbox.send(
                            name,
                            "lead",
                            "Shutting down cleanly.",
                            msg_type="shutdown_response",
                            metadata={"request_id": req_id, "approve": True},
                        )
                        stop_now = True
                        break
                    history.append(
                        HumanMessage(content=f"[Message from {msg.get('from')} ({mtype})]: {msg.get('content')}")
                    )
                if stop_now:
                    break
        except Exception as exc:
            self.bus.mailbox.send(name, "lead", f"[Teammate error] {type(exc).__name__}: {exc}")
        finally:
            self.task_engine.release_assignment(name)
            with self._lock:
                self._states[name] = "stopped"
            self.bus.events.publish("team.stopped", {"name": name}, source="team")

    def request_plan(self, teammate: str) -> str:
        with self._lock:
            self._plan_gates[teammate] = "required"
        self.bus.mailbox.send("lead", teammate, "Please submit an implementation plan before completing the task.")
        return f"Plan requirement enabled for '{teammate}'"

    def review_plan(self, request_id: str, approve: bool, feedback: str = "") -> str:
        req = self.bus.mailbox.get_protocol_request(request_id)
        if req is None or req.protocol_type != "plan_approval":
            return f"Error: Unknown plan request '{request_id}'"
        req.status = "approved" if approve else "rejected"
        with self._lock:
            self._plan_gates[req.sender] = "approved" if approve else "required"
        self.bus.mailbox.send(
            "lead",
            req.sender,
            feedback or ("Plan approved." if approve else "Plan rejected; please revise."),
            msg_type="plan_approval_response",
            metadata={"request_id": request_id, "approve": approve},
        )
        return f"Plan {req.status} ({request_id})"

    def request_shutdown(self, teammate: str) -> str:
        with self._lock:
            self._stop_flags.add(teammate)
            if teammate in self._states and self._states[teammate] != "stopped":
                self._states[teammate] = "stopping"
        req = self.bus.mailbox.create_protocol_request(
            protocol_type="shutdown",
            sender="lead",
            target=teammate,
            payload="Shutdown requested by lead",
        )
        self.bus.mailbox.send(
            "lead",
            teammate,
            "Please wrap up and shut down.",
            msg_type="shutdown_request",
            metadata={"request_id": req.request_id},
        )
        return f"Sent shutdown request ({req.request_id}) to '{teammate}'"

    def build_lead_tools(self) -> list[BaseTool]:
        engine = self

        @tool
        def spawn_teammate(name: str, prompt: str, require_plan: bool = False) -> str:
            """Spawn an autonomous teammate thread with its own mailbox and worktree awareness."""
            return engine.spawn_teammate(name, prompt, require_plan=require_plan)

        @tool
        def list_teammates() -> str:
            """List all teammates and their live states."""
            return json.dumps(engine.list_teammates(), ensure_ascii=False)

        @tool
        def send_message(to_agent: str, content: str) -> str:
            """Send a mailbox message to a teammate."""
            engine.bus.mailbox.send("lead", to_agent, content)
            return f"Sent message to {to_agent}"

        @tool
        def request_plan(teammate: str) -> str:
            """Require a teammate to submit a plan for approval before completing its task."""
            return engine.request_plan(teammate)

        @tool
        def review_plan(request_id: str, approve: bool, feedback: str = "") -> str:
            """Approve or reject a teammate's submitted plan by request_id."""
            return engine.review_plan(request_id, approve, feedback)

        @tool
        def request_shutdown(teammate: str) -> str:
            """Request graceful shutdown of an active teammate."""
            return engine.request_shutdown(teammate)

        return [
            spawn_teammate,
            list_teammates,
            send_message,
            request_plan,
            review_plan,
            request_shutdown,
        ]
