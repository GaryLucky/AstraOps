"""Teammate graphs, session-scoped mailbox routing, and plan approvals."""
from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass, replace
import json
import logging
import threading
from typing import Any, Literal
from uuid import uuid4

from langchain.agents import create_agent
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import HumanMessage
from langchain_core.tools import BaseTool, StructuredTool, tool
from pydantic import create_model

from backend.app.agent.engines.hooks_policy import PermissionBroker
from backend.app.agent.engines.hooks_policy.roles import WRITES
from backend.app.agent.tools.filesystem import execution_scope

from backend.app.agent.engines.background import BackgroundEngine
from backend.app.agent.engines.bus import (
    RESERVED_LEAD_NAMES,
    AstraBus,
    DomainEvent,
    is_valid_agent_name,
)
from backend.app.agent.engines.compaction import CompactionEngine
from backend.app.agent.engines.skills import SkillEngine
from backend.app.agent.engines.task_worktree import TaskRecord, TaskWorktreeEngine
from backend.app.agent.tools.filesystem import build_filesystem_tools
from backend.app.infra.text import extract_message_text


logger = logging.getLogger(__name__)


@dataclass
class _Teammate:
    name: str
    thread_id: str
    instance: str
    require_plan: bool
    prompt: str = ""
    status: Literal["working", "waiting_permission", "idle", "stopping", "stopped"] = "working"
    waiting: int = 0
    plan_request: str | None = None
    approved_version: int | None = None


class TeamEngine:
    """Run independent teammate graphs on the runtime's event loop."""

    def __init__(
        self,
        *,
        model: BaseChatModel,
        permissions: PermissionBroker,
        bus: AstraBus,
        task_engine: TaskWorktreeEngine,
        background_engine: BackgroundEngine,
        skill_engine: SkillEngine | None = None,
        compaction_engine: CompactionEngine | None = None,
    ) -> None:
        self.model = model
        self.permissions = permissions
        self.bus = bus
        self.task_engine = task_engine
        self.background_engine = background_engine
        self.skill_engine = skill_engine
        self.compaction_engine = compaction_engine
        self._lock = threading.RLock()
        self._workers: dict[tuple[str, str], _Teammate] = {}
        self._tasks: set[asyncio.Task[None]] = set()
        self._closing = False

        # Task tools can publish assignment events from a worker thread.
        self._unsubscribe = [
            self.bus.events.subscribe("task.assignment_changed", self._reset_plan),
            self.bus.events.subscribe("task.assignment_released", self._reset_plan),
        ]
        self.task_engine.can_complete_gate = self._check_plan_gate

    def _thread_id(self) -> str:
        return self.bus.events.current_thread_id or self.bus.default_thread_id

    def _live_worker(self, name: str) -> _Teammate | None:
        return next((worker for worker in self._workers.values()
                     if worker.name == name and worker.status != "stopped"), None)

    def _reset_plan(self, event: DomainEvent) -> None:
        with self._lock:
            worker = self._live_worker(str(event.payload.get("owner", "")))
            if worker:
                worker.plan_request = None
                worker.approved_version = None

    def _check_plan_gate(self, owner: str, task: TaskRecord) -> tuple[bool, str]:
        with self._lock:
            worker = self._live_worker(owner)
            if worker and worker.require_plan and worker.approved_version != self.task_engine.assignment_version(owner):
                return False, f"Cannot complete {task.id}: plan approval is required for '{owner}'"
        return True, ""

    def has_active_workers(self, thread_id: str | None = None) -> bool:
        with self._lock:
            return any(
                (thread_id is None or worker.thread_id == thread_id)
                and (worker.status in {"working", "waiting_permission", "stopping"}
                     or (worker.status == "idle" and self.bus.mailbox.peek(worker.instance)))
                for worker in self._workers.values()
            )

    def has_live_workers(self, thread_id: str) -> bool:
        with self._lock:
            return any(worker.thread_id == thread_id and worker.status != "stopped"
                       for worker in self._workers.values())

    def list_teammates(self) -> dict[str, str]:
        thread_id = self._thread_id()
        with self._lock:
            return {worker.name: worker.status for worker in self._workers.values() if worker.thread_id == thread_id}

    def _send_to_worker(
        self, sender: str, worker: _Teammate, content: str, *,
        msg_type: str = "message", metadata: dict[str, Any] | None = None,
    ) -> None:
        self.bus.mailbox.send(
            sender, worker.name, content, msg_type=msg_type, inbox=worker.instance,
            metadata={**(metadata or {}), "thread_id": worker.thread_id, "worker_instance": worker.instance},
        )

    def _send_to_lead(
        self, worker: _Teammate, content: str, *,
        msg_type: str = "message", metadata: dict[str, Any] | None = None,
    ) -> None:
        self.bus.mailbox.send(
            worker.name, "lead", content, msg_type=msg_type,
            metadata={**(metadata or {}), "thread_id": worker.thread_id, "worker_instance": worker.instance},
        )

    def _recipient(self, thread_id: str, name: str) -> _Teammate | None:
        worker = self._workers.get((thread_id, name))
        return worker if worker and worker.status in {"working", "waiting_permission", "idle"} else None

    def _send_message(self, name: str, content: str, *, sender: _Teammate | None = None) -> str:
        thread_id = sender.thread_id if sender else self._thread_id()
        with self._lock:
            if sender and name in RESERVED_LEAD_NAMES:
                self._send_to_lead(sender, content)
            else:
                worker = self._recipient(thread_id, name)
                if worker is None:
                    return f"Error: Teammate '{name}' is not accepting messages in this session"
                self._send_to_worker(sender.name if sender else "lead", worker, content)
        return f"Queued message for {name}"

    def _guard(self, worker: _Teammate, target: BaseTool) -> BaseTool:
        schema = create_model(f"Guarded_{target.name}", __base__=target.get_input_schema(),
                              intent=(str | None, None))

        def ready(ctx) -> bool:
            with self._lock:
                return (self._recipient(worker.thread_id, worker.name) is worker
                        and (target.name not in WRITES | {"bash", "complete_my_task"}
                             or not worker.require_plan or worker.approved_version == ctx.version))

        async def invoke(intent: str | None = None, **args: Any) -> str:
            broker = self.permissions
            ctx = broker.context(worker.thread_id, worker)
            call = broker.inspect(ctx, uuid4().hex, target.name, args, intent)
            if not ready(ctx):
                call = replace(call, action="deny", reason="Permission denied: worker stopped or current plan approval is required")
            row = broker.prepare(call)
            if call.action == "deny":
                broker.reject(call)
                return call.reason
            scope = "auto"
            review_note = ""
            effective_action = call.action
            if effective_action == "review":
                review_res = await broker.review(call, args, intent, active_request=worker.prompt)
                if review_res.verdict == "allow":
                    scope = "review"
                elif review_res.verdict == "deny":
                    broker.reject(call)
                    return review_res.format_denial()
                else:
                    effective_action = "confirm"
                    review_note = review_res.reason
            if effective_action in {"escalate", "confirm"}:
                with self._lock:
                    worker.waiting += 1
                    worker.status = "waiting_permission"
                try:
                    scope = await broker.wait(call, args, intent, row["created"], review_note=review_note)
                finally:
                    with self._lock:
                        worker.waiting -= 1
                        if not worker.waiting and worker.status == "waiting_permission":
                            worker.status = "working"
                if scope in {"denied", "expired"}:
                    return f"Permission denied: {scope}"
            current = broker.context(worker.thread_id, worker)
            checked = broker.inspect(current, call.id, target.name, args, intent)
            ticket = dict(scope=scope, grant_id=call.grant_id, fingerprint=call.fingerprint)
            if not ready(current) or not broker.reserve(checked, ticket):
                broker.reject(call)
                return "Permission denied: assignment, policy or approval changed"
            with execution_scope(current.cwd, checked.target):
                success = False
                try:
                    result = await target.ainvoke(args)
                    success = not str(result).startswith("Error:")
                    return result
                except Exception as exc:
                    return f"Error: {type(exc).__name__}: {exc}"
                finally:
                    broker.finish(checked, success)

        return StructuredTool.from_function(coroutine=invoke, name=target.name,
                                             description=target.description, args_schema=schema)

    def _build_teammate_tools(self, worker: _Teammate) -> list[BaseTool]:
        name = worker.name
        fs_tools = build_filesystem_tools(
            resolve_cwd=lambda: self.task_engine.cwd_for_owner(name),
            background_engine=self.background_engine,
            include_write_tools=True,
            thread_id_getter=lambda: worker.thread_id,
            include_todo_and_compact=False,
        )

        @tool
        def send_message(to_agent: str, content: str) -> str:
            """Queue a mailbox message for lead or a teammate in this session."""
            return self._send_message(to_agent, content, sender=worker)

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
            """Submit an implementation plan to lead for approval."""
            with self._lock:
                if worker.status == "stopping":
                    return f"Error: Teammate '{name}' is shutting down"
                req = self.bus.mailbox.create_protocol_request(
                    protocol_type="plan_approval", sender=name, target="lead", payload=plan_text,
                    work_version=self.task_engine.assignment_version(name), thread_id=worker.thread_id,
                    worker_instance=worker.instance,
                )
                self._send_to_lead(
                    worker, plan_text, msg_type="plan_approval_request", metadata={"request_id": req.request_id},
                )
                worker.require_plan = True
                worker.plan_request = req.request_id
                worker.approved_version = None
            return f"Submitted plan ({req.request_id}); wait for lead approval."

        tools: list[BaseTool] = [*fs_tools, send_message, claim_next_task, complete_my_task, submit_plan]
        if self.skill_engine is not None:
            se = self.skill_engine

            @tool
            def load_skill(name: str) -> str:
                """Load the full SKILL.md instructions for an installed skill by name."""
                return se.load_skill(name)

            tools.append(load_skill)
        return [self._guard(worker, target) for target in tools]

    def spawn_teammate(self, name: str, prompt: str, *, require_plan: bool = False) -> str:
        if not is_valid_agent_name(name) or name in RESERVED_LEAD_NAMES:
            raise ValueError(f"Invalid or reserved teammate name: {name!r}")
        loop = asyncio.get_running_loop()
        thread_id = self._thread_id()
        with self._lock:
            if self._closing:
                return "Error: Team engine is shutting down"
            if self._live_worker(name):
                return f"Teammate name '{name}' is already in use"
            worker = _Teammate(name, thread_id, f"team_{uuid4().hex}", require_plan, prompt=prompt)
            self._workers[(thread_id, name)] = worker
            task = loop.create_task(self._teammate_loop(worker, prompt), name=f"teammate-{name}")
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
        self.bus.events.publish("team.spawned", {"name": name}, source="team", thread_id=thread_id)
        return f"Spawned teammate '{name}'"

    def _finish_worker(self, worker: _Teammate) -> None:
        self.permissions.invalidate(lambda c: c.instance == worker.instance)
        self.task_engine.release_assignment(worker.name)
        with self._lock:
            worker.status = "stopped"
        self.bus.events.publish("team.stopped", {"name": worker.name}, source="team", thread_id=worker.thread_id)

    async def _teammate_loop(self, worker: _Teammate, initial_prompt: str) -> None:
        name = worker.name
        shutdown_id: str | None = None
        failure: str | None = None
        with self.bus.events.session(worker.thread_id):
            try:
                history: list[Any] = [HumanMessage(content=initial_prompt)]
                while True:
                    with self._lock:
                        stopping = worker.status == "stopping"
                        if not stopping:
                            worker.status = "working"
                    if not stopping:
                        if self.compaction_engine is not None:
                            history, _ = await self.compaction_engine.prepare_messages(
                                history, active_request=initial_prompt
                            )
                        skills_note = ""
                        if self.skill_engine is not None:
                            skills_note = (
                                "\n\nAvailable skills (source in brackets; call load_skill to read full instructions):\n"
                                f"{self.skill_engine.format_catalog()}"
                            )
                        mode_note = ""
                        if self.permissions.get_mode(worker.thread_id) == "ai_full":
                            mode_note = (
                                " Active permission mode is AI Full: controlled commands/tools are judged directly "
                                "by an independent AI Reviewer. If a call is denied with a 'Suggested alternative', "
                                "adjust your plan using that safer alternative and submit the revised tool call for AI re-review."
                            )
                        graph = create_agent(
                            model=self.model,
                            tools=self._build_teammate_tools(worker),
                            system_prompt=(
                                f"You are teammate '{name}' collaborating with 'lead'. "
                                "If a plan is required, submit it and wait before writing, using shell or completing. "
                                "Use your workspace or worktree for assigned tasks and send findings to lead."
                                f"{mode_note}{skills_note}"
                            ),
                        )
                        result = await graph.ainvoke({"messages": history}, config={"recursion_limit": 24})
                        history = list(result.get("messages", history))
                        reply = extract_message_text(history[-1]) if history else ""
                        with self._lock:
                            if worker.status != "stopping":
                                worker.status = "idle"
                            self._send_to_lead(worker, reply or "Teammate finished the current turn without a text reply.")

                    incoming = await self.bus.mailbox.await_messages(worker.instance, timeout=None)
                    for msg in incoming:
                        mtype = msg.get("type", "message")
                        if mtype == "shutdown_request":
                            shutdown_id = str(msg.get("metadata", {}).get("request_id", ""))
                            break
                        history.append(
                            HumanMessage(content=f"[Message from {msg.get('from')} ({mtype})]: {msg.get('content')}")
                        )
                    if shutdown_id is not None:
                        break
            except Exception as exc:
                failure = f"[Teammate error] {type(exc).__name__}: {exc}"
                logger.exception("Teammate %s failed", name)
            finally:
                self._finish_worker(worker)

            try:
                if failure:
                    self._send_to_lead(worker, failure)
                elif shutdown_id:
                    self._send_to_lead(
                        worker, "Shut down cleanly.", msg_type="shutdown_response",
                        metadata={"request_id": shutdown_id, "approve": True},
                    )
                    self.bus.mailbox.resolve_protocol_response(
                        response_type="shutdown_response", request_id=shutdown_id,
                        approve=True, from_agent=name, to_agent="lead",
                    )
            except OSError:
                logger.exception("Could not deliver the terminal message from teammate %s", name)

    async def aclose(self) -> None:
        with self._lock:
            self._closing = True
            tasks = tuple(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        # A task canceled before it started has no coroutine cleanup to run.
        for worker in self._workers.values():
            if worker.status != "stopped":
                self._finish_worker(worker)
        for unsubscribe in self._unsubscribe:
            unsubscribe()

    def request_plan(self, teammate: str) -> str:
        with self._lock:
            worker = self._recipient(self._thread_id(), teammate)
            if worker is None:
                return f"Error: Teammate '{teammate}' is not accepting messages in this session"
            self._send_to_worker("lead", worker, "Please submit an implementation plan before completing the task.")
            worker.require_plan = True
            worker.plan_request = None
            worker.approved_version = None
        return f"Plan requirement enabled for '{teammate}'"

    def review_plan(self, request_id: str, approve: bool, feedback: str = "") -> str:
        thread_id = self._thread_id()
        with self._lock:
            req = self.bus.mailbox.get_protocol_request(request_id)
            if not req or req.protocol_type != "plan_approval" or req.thread_id != thread_id:
                return f"Error: Unknown plan request '{request_id}' in this session"
            worker = self._recipient(thread_id, req.sender)
            if (worker is None or worker.instance != req.worker_instance or worker.plan_request != request_id
                    or req.status != "pending" or req.work_version != self.task_engine.assignment_version(req.sender)):
                return f"Error: Plan request '{request_id}' is no longer current"
            decision = "Plan approved." if approve else "Plan rejected; please revise."
            self._send_to_worker(
                "lead", worker, f"{decision} {feedback}" if feedback else decision,
                msg_type="plan_approval_response", metadata={"request_id": request_id, "approve": approve},
            )
            self.bus.mailbox.resolve_protocol_response(
                response_type="plan_approval_response", request_id=request_id,
                approve=approve, from_agent="lead", to_agent=worker.name,
            )
            worker.plan_request = None
            worker.approved_version = req.work_version if approve else None
            return f"Plan {req.status} ({request_id})"

    def request_shutdown(self, teammate: str) -> str:
        thread_id = self._thread_id()
        with self._lock:
            worker = self._recipient(thread_id, teammate)
            if worker is None:
                return f"Error: Teammate '{teammate}' is not accepting messages in this session"
            req = self.bus.mailbox.create_protocol_request(
                protocol_type="shutdown", sender="lead", target=teammate, payload="Shutdown requested by lead",
                thread_id=thread_id, worker_instance=worker.instance,
            )
            self._send_to_worker(
                "lead", worker, "Please wrap up and shut down.",
                msg_type="shutdown_request", metadata={"request_id": req.request_id},
            )
            worker.status = "stopping"
            self.permissions.invalidate(lambda c: c.instance == worker.instance)
        return f"Queued shutdown request ({req.request_id}) for '{teammate}'"

    def build_lead_tools(self) -> list[BaseTool]:
        @tool
        async def spawn_teammate(name: str, prompt: str, require_plan: bool = False) -> str:
            """Start a teammate with its own context and mailbox in the current session."""
            return self.spawn_teammate(name, prompt, require_plan=require_plan)

        @tool
        def list_teammates() -> str:
            """List teammates and their states in the current session."""
            return json.dumps(self.list_teammates(), ensure_ascii=False)

        @tool
        def send_message(to_agent: str, content: str) -> str:
            """Queue a message for a live teammate in the current session."""
            return self._send_message(to_agent, content)

        @tool
        def request_plan(teammate: str) -> str:
            """Require a teammate to submit a plan for approval before completing its task."""
            return self.request_plan(teammate)

        @tool
        def review_plan(request_id: str, approve: bool, feedback: str = "") -> str:
            """Approve or reject a teammate's submitted plan by request_id."""
            return self.review_plan(request_id, approve, feedback)

        @tool
        def request_shutdown(teammate: str) -> str:
            """Request graceful shutdown of an active teammate."""
            return self.request_shutdown(teammate)

        return [spawn_teammate, list_teammates, send_message, request_plan, review_plan, request_shutdown]
