"""AstraRuntime: Unified host container wiring all 13 sub-engines + DurableSqliteSaver + MainAgentGraph."""
from __future__ import annotations

from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from typing import Any, Callable, Literal
from uuid import uuid4

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.tools import BaseTool
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.types import Command, StateSnapshot

from backend.app.agent.config import AstraConfig
from backend.app.agent.engines.background import BackgroundEngine
from backend.app.agent.engines.bus import AstraBus
from backend.app.agent.engines.compaction import CompactionEngine
from backend.app.agent.engines.cron import CronEngine
from backend.app.agent.engines.hooks_policy import (
    PermissionBroker,
    PermissionMode,
    PermissionReviewer,
    SecurityPolicyEngine,
)
from backend.app.agent.engines.mcp import MCPEngine
from backend.app.agent.engines.memory import MemoryEngine
from backend.app.agent.engines.skills import SkillEngine
from backend.app.agent.engines.task_worktree import TaskWorktreeEngine
from backend.app.agent.graphs.goal_node import GoalEngine, PromptGoalEvaluator
from backend.app.agent.graphs.main_graph import build_main_agent_graph
from backend.app.agent.graphs.subagent import SubagentEngine
from backend.app.agent.graphs.team_graph import TeamEngine
from backend.app.agent.graphs.workflow_graph import WorkflowEngine
from backend.app.agent.engines.skills.catalog import format_skills, skill_summaries
from backend.app.agent.host.commands import CommandError, continuation_target, help_text, parse_command
from backend.app.agent.host.sessions import SessionTitleStore, format_session_row, format_sessions
from backend.app.infra.checkpointer import DurableSqliteSaver
from backend.app.infra.locking import file_lock
from backend.app.infra.llm import ScriptedChatModel
from backend.app.infra.model_factory import build_chat_model
from backend.app.infra.text import extract_message_text, message_role
from backend.app.infra.tracing import CallChainTracer
from backend.app.agent.tools.filesystem import build_filesystem_tools
from backend.app.agent.tools.runtime_tools import (
    build_runtime_service_tools,
    build_task_worktree_tools,
)


@dataclass
class TurnOutcome:
    status: str  # 'allow' | 'achieved' | 'failed' | 'defer' | 'limit' | 'error' | 'interrupted' | 'command'
    reply_text: str = ""
    stop_reason: str = ""
    turns: int = 0
    tokens: int = 0
    pending_interrupts: list[dict[str, Any]] = field(default_factory=list)


def _runtime_models(
    config: AstraConfig,
    worker: BaseChatModel | None = None,
    evaluator: BaseChatModel | None = None,
    reviewer: BaseChatModel | None = None,
    fallback: BaseChatModel | None = None,
):
    def build(name: str, limit: int) -> BaseChatModel:
        return build_chat_model(
            name, provider=config.provider, api_key=config.api_key, base_url=config.base_url,
            auth_mode=config.auth_mode, max_tokens=limit,
        )

    worker = worker or build(config.model_id, config.default_max_tokens)
    evaluator = evaluator or (build(config.evaluator_model_id, 1024) if config.evaluator_model_id else worker)
    if reviewer is None:
        if config.reviewer_model_id:
            reviewer = build(config.reviewer_model_id, 1024)
        elif not isinstance(evaluator, ScriptedChatModel):
            reviewer = evaluator
    if fallback is None and config.fallback_model_id:
        fallback = build(config.fallback_model_id, config.default_max_tokens)
    return worker, evaluator, reviewer, fallback


class AstraRuntime:
    """Lifecycle and execution facade for AstraOps (usable from CLI, tests, or HTTP servers)."""

    def __init__(
        self,
        config: AstraConfig,
        *,
        worker_model: BaseChatModel | None = None,
        evaluator_model: BaseChatModel | None = None,
        reviewer_model: BaseChatModel | None = None,
        fallback_model: BaseChatModel | None = None,
        aux_model: BaseChatModel | None = None,
        checkpointer: BaseCheckpointSaver[Any] | None = None,
        shell_approval: Literal["always", "destructive_only", "never"] = "always",
        permission_mode: PermissionMode | None = None,
        default_thread_id: str = "default",
        console_trace: bool = False,
        trace_content: bool = False,
    ) -> None:
        self.config = config
        self.workspace = config.resolved_workspace()
        self.default_thread_id = default_thread_id

        # Acquire per-workspace exclusive lock context if needed by CLI
        self._lock_cm = file_lock(self.workspace / ".agent" / "session.lock", non_blocking=True)
        self._lock_held = False

        self.worker_model, self.evaluator_model, self.reviewer_model, self.fallback_model = _runtime_models(
            config, worker_model, evaluator_model, reviewer_model, fallback_model,
        )
        effective_aux = aux_model
        if effective_aux is None and not isinstance(self.worker_model, ScriptedChatModel):
            effective_aux = self.worker_model
        self.aux_model: BaseChatModel | None = effective_aux

        # 1. Bus Engine (#1) + Durable Call-Chain Flight Recorder
        self.bus = AstraBus(self.workspace, default_thread_id=default_thread_id)
        self.tracer = CallChainTracer(
            self.bus.events,
            workspace=self.workspace,
            thread_id=default_thread_id,
            include_content=trace_content,
            console_output=console_trace,
        )

        # 2. Domain Engines (#2 - #12)
        self.memory = MemoryEngine.from_mode(
            config.memory_mode,
            self.workspace,
            model=effective_aux,
            event_bus=self.bus.events,
        )
        self.skills = SkillEngine(
            self.workspace,
            fallback_dir=config.skills_fallback_dir,
            global_dir=config.global_skills_dir,
            event_bus=self.bus.events,
        )
        self.policy = SecurityPolicyEngine(
            self.workspace,
            event_bus=self.bus.events,
            shell_approval=shell_approval,
            builtin_skill_names=self.skills.builtin_names,
        )
        self.compaction = CompactionEngine.from_profile(
            config.compaction_mode,
            self.workspace,
            model=effective_aux,
            event_bus=self.bus.events,
            context_limit=config.context_limit,
            persist_threshold=config.persist_threshold,
            keep_recent_tool_results=config.keep_recent_tool_results,
        )
        teammate_compaction = (
            None
            if config.compaction_mode == "off"
            else CompactionEngine.from_profile(
                "fast_no_llm",
                self.workspace,
                event_bus=self.bus.events,
                context_limit=config.context_limit,
                persist_threshold=config.persist_threshold,
                keep_recent_tool_results=config.keep_recent_tool_results,
            )
        )
        self.cron = CronEngine(self.workspace, self.bus)
        self.background = BackgroundEngine(self.workspace, self.bus)
        self.tasks = TaskWorktreeEngine(
            self.workspace,
            event_bus=self.bus.events,
            is_cwd_busy=self.background.is_cwd_busy,
        )
        self.mcp = MCPEngine(
            self.workspace,
            self.policy,
            config_path=config.mcp_config_path,
            event_bus=self.bus.events,
        )
        self.workflow = WorkflowEngine(
            self.workspace,
            self.worker_model,
            event_bus=self.bus.events,
            concurrency=config.workflow_concurrency,
            agent_cap=config.workflow_agent_cap,
        )
        self.goal = GoalEngine(
            PromptGoalEvaluator(self.evaluator_model),
            block_cap=config.goal_block_cap,
            event_bus=self.bus.events,
        )
        self.permissions = PermissionBroker(
            self.bus,
            self.tasks,
            default_mode=permission_mode or config.default_permission_mode,
            reviewer=PermissionReviewer(self.reviewer_model),
        )
        self.team = TeamEngine(
            permissions=self.permissions,
            model=self.worker_model,
            bus=self.bus,
            task_engine=self.tasks,
            background_engine=self.background,
            skill_engine=self.skills,
            compaction_engine=teammate_compaction,
        )

        # Read-only subagent
        ro_tools = build_filesystem_tools(
            resolve_cwd=lambda: self.tasks.cwd_for_owner("agent"),
            background_engine=self.background,
            include_write_tools=False,
            include_todo_and_compact=False,
        )
        self.subagent = SubagentEngine(self.worker_model, ro_tools, self.workspace)

        # Durable SQLite Checkpointer
        self.session_titles = SessionTitleStore(self.workspace)
        self._owns_checkpointer = checkpointer is None
        self.checkpointer: BaseCheckpointSaver[Any] = checkpointer or DurableSqliteSaver(
            self.workspace / ".agent" / "checkpoints.sqlite"
        )

        # Assemble base tools
        self._base_tools = self._assemble_builtin_tools()

        # 13. Main LangGraph (#13)
        self.graph = self._build_graph(config, self.worker_model, self.fallback_model)

    def switch_models(self, config: AstraConfig, persist: Callable[[], None]) -> None:
        """Called while the host holds the chat operation lock. Keep sessions and engines alive."""
        worker, evaluator, reviewer, fallback = _runtime_models(config)
        graph = self._build_graph(config, worker, fallback)
        persist()
        self.config = config
        self.graph = graph
        self.worker_model, self.fallback_model = worker, fallback
        self.evaluator_model, self.reviewer_model = evaluator, reviewer
        self.aux_model = worker
        self.goal.evaluator.model = evaluator
        self.permissions.reviewer.model = reviewer
        self.memory.model = self.compaction.model = worker
        self.team.model = self.subagent.model = self.workflow.model = worker

    def apply_context_settings(self, settings: Any) -> None:
        """Hot-swap pluggable CompactionEngine and MemoryEngine components while holding operation lock."""
        from backend.app.core.context_settings import (
            instantiate_compaction_engine,
            instantiate_memory_engine,
        )

        new_comp, new_team_comp = instantiate_compaction_engine(
            settings.compaction,
            self.workspace,
            model=self.aux_model,
            event_bus=self.bus.events,
        )
        new_mem = instantiate_memory_engine(
            settings.memory,
            self.workspace,
            model=self.aux_model,
            event_bus=self.bus.events,
            previous_repository=self.memory.repository,
        )
        self.compaction = new_comp
        self.team.compaction_engine = new_team_comp
        self.memory = new_mem
        self._base_tools = self._assemble_builtin_tools()
        self.graph = self._build_graph(self.config, self.worker_model, self.fallback_model)

    def _build_graph(self, config: AstraConfig, worker: BaseChatModel, fallback: BaseChatModel | None):
        return build_main_agent_graph(
            permissions=self.permissions,
            config=config,
            worker_model=worker,
            fallback_model=fallback,
            bus=self.bus,
            memory_engine=self.memory,
            skill_engine=self.skills,
            compaction_engine=self.compaction,
            goal_engine=self.goal,
            background_engine=self.background,
            task_engine=self.tasks,
            mcp_engine=self.mcp,
            base_tools_provider=lambda: list(self._base_tools),
            has_active_teammates=self.team.has_active_workers,
            requires_approval_intent=lambda name, mode="auto": self.policy.requires_approval_intent(name, mode=mode),
            on_cron_acknowledged=self.cron.acknowledge,
            checkpointer=self.checkpointer,
            store=self.memory.store,
        )

    def acquire_workspace_lock(self) -> None:
        if not self._lock_held:
            self._lock_cm.__enter__()
            self._lock_held = True

    def _assemble_builtin_tools(self) -> list[BaseTool]:
        fs_tools = build_filesystem_tools(
            resolve_cwd=lambda: self.tasks.cwd_for_owner("agent"),
            background_engine=self.background,
            include_write_tools=True,
            include_todo_and_compact=True,
            include_compact=False,
        )
        compact_tool = self.compaction.build_compact_tool()
        if compact_tool is not None:
            fs_tools.append(compact_tool)
        task_tools = build_task_worktree_tools(self.tasks, default_owner="agent")
        wf_tool = self.workflow.build_tool()
        team_tools = self.team.build_lead_tools()

        prelim_names = {t.name for t in [*fs_tools, *task_tools, wf_tool, *team_tools]}
        svc_tools = build_runtime_service_tools(
            skill_engine=self.skills,
            cron_engine=self.cron,
            mcp_engine=self.mcp,
            reserved_tool_names_getter=lambda: prelim_names | {
                "load_skill", "save_skill", "list_skills", "delete_skill", "set_skill_enabled",
                "schedule_cron", "list_crons", "cancel_cron", "connect_mcp", "subagent",
            },
            subagent_runner=self.subagent.arun,
        )
        return [*fs_tools, *task_tools, *svc_tools, wf_tool, *team_tools]

    def _run_config(self, thread_id: str | None = None) -> dict[str, Any]:
        tid = thread_id or self.default_thread_id
        return {
            "configurable": {"thread_id": tid},
            "recursion_limit": max(150, self.config.max_turns * 6),
        }

    async def session_snapshot(self, thread_id: str | None = None) -> StateSnapshot:
        return await self.graph.aget_state(self._run_config(thread_id))

    async def initialize_session(self, thread_id: str) -> None:
        """Save an idle session without invoking the model or executing graph nodes."""
        await self.graph.aupdate_state(
            self._run_config(thread_id), {"status": "idle"}, as_node="extract_memory",
        )

    async def get_state_values(self, thread_id: str | None = None) -> dict[str, Any]:
        snap = await self.session_snapshot(thread_id)
        return dict(snap.values or {})

    def list_thread_ids(self) -> list[str]:
        if hasattr(self.checkpointer, "list_thread_ids"):
            return list(self.checkpointer.list_thread_ids())  # type: ignore[attr-defined]
        if hasattr(self.checkpointer, "storage"):
            return list(self.checkpointer.storage.keys())  # type: ignore[attr-defined]
        return []

    async def list_sessions_summary(self) -> str:
        rows = []
        for tid in self.list_thread_ids():
            snap = await self.graph.aget_state(self._run_config(tid))
            entry = self.session_titles.get_entry(tid)
            custom_title = entry[0] if entry and entry[1] else None
            rows.append(format_session_row(
                tid, dict(snap.values or {}),
                active=tid == self.default_thread_id, interrupted=bool(getattr(snap, "interrupts", ())),
                custom_title=custom_title,
            ))
        return format_sessions(rows)

    async def format_history(self, thread_id: str | None = None, limit: int = 10) -> str:
        tid = thread_id or self.default_thread_id
        vals = await self.get_state_values(tid)
        msgs = vals.get("messages", [])
        if not msgs:
            return f"Session '{tid}' has no messages yet."
        subset = msgs[-max(1, limit) :]
        lines = [f"Session '{tid}' — showing last {len(subset)} of {len(msgs)} message(s):"]
        for idx, m in enumerate(subset, len(msgs) - len(subset) + 1):
            role = message_role(m).upper()
            txt = " ".join(extract_message_text(m).split())
            tcalls = getattr(m, "tool_calls", None)
            if tcalls:
                names = ", ".join(tc.get("name", "?") for tc in tcalls)
                txt = (txt + f" [tool_calls: {names}]").strip()
            lines.append(f"  [{idx:02d}] {role:<9}: {txt[:140]}")
        return "\n".join(lines)

    async def switch_session(self, new_thread_id: str) -> str:
        clean = new_thread_id.strip()
        if not clean:
            raise ValueError("thread_id cannot be empty")
        snap = await self.graph.aget_state(self._run_config(clean))
        if self.default_thread_id != clean:
            self.permissions.invalidate(lambda ctx: ctx.thread_id == self.default_thread_id)
        self.default_thread_id = clean
        self.bus.default_thread_id = clean
        self.tracer.select_console_session(clean)
        vals = dict(snap.values or {})
        msgs = vals.get("messages", [])
        if not msgs:
            return f"Switched to new empty session '{clean}'."
        goal = (vals.get("goal_active") or {}).get("condition")
        st = "interrupted" if getattr(snap, "interrupts", ()) else vals.get("status", "idle")
        extra = f"\nActive goal: {goal}" if goal else ""
        hist = await self.format_history(clean, limit=4)
        return (
            f"Restored session '{clean}' ({len(msgs)} messages, status={st}, tokens={vals.get('token_usage', 0)})."
            f"{extra}\n{hist}"
        )

    async def _extract_outcome(self, cfg: dict[str, Any], prev_msg_count: int) -> TurnOutcome:
        snap = await self.graph.aget_state(cfg)
        vals = dict(snap.values or {})
        interrupts = [
            {"id": getattr(intr, "id", ""), "value": getattr(intr, "value", intr)}
            for intr in getattr(snap, "interrupts", ())
        ]
        msgs = vals.get("messages", [])
        new_ai_texts = [
            extract_message_text(m).strip()
            for m in msgs[prev_msg_count:]
            if isinstance(m, AIMessage) and extract_message_text(m).strip()
        ]
        status = "interrupted" if interrupts else str(vals.get("status", "allow"))
        if status not in {"defer", "interrupted", "running"}:
            self.permissions.end(cfg["configurable"]["thread_id"])
        return TurnOutcome(
            status=status,
            reply_text="\n\n".join(new_ai_texts),
            stop_reason=str(vals.get("stop_reason", "")),
            turns=int(vals.get("turn_count", 0)),
            tokens=int(vals.get("token_usage", 0)),
            pending_interrupts=interrupts,
        )

    async def submit(self, query: str, *, thread_id: str | None = None) -> TurnOutcome:
        tid = thread_id or self.default_thread_id
        with self.bus.events.session(tid):
            try:
                return await self._submit(query, tid)
            except CommandError as exc:
                return TurnOutcome(status="command", reply_text=str(exc))

    async def _submit(self, query: str, thread_id: str) -> TurnOutcome:
        cfg = self._run_config(thread_id)
        stripped = query.strip()
        command = parse_command(stripped)
        name = command.name if command else None
        arg = command.arg if command else ""
        cur = await self.get_state_values(thread_id)
        cur_tokens = int(cur.get("token_usage", 0))
        cur_goal = cur.get("goal_active")
        cur_events = list(cur.get("goal_events", []))
        prev_count = len(cur.get("messages", []))

        if name == "rename":
            new_title = self.session_titles.set_custom(thread_id, arg)
            return TurnOutcome(status="command", reply_text=f"会话已重命名为：{new_title}", tokens=cur_tokens)
        if name == "permissions":
            text = self.permissions.describe(thread_id, arg)
            snap = await self.session_snapshot(thread_id)
            if snap.interrupts:
                text += f"\n主代理等待审批 · {snap.interrupts[0].value['tool']}"
            return TurnOutcome(status="command", reply_text=text, tokens=cur_tokens)
        if name == "help":
            return TurnOutcome(status="command", reply_text=help_text(), tokens=cur_tokens)
        if name in {"stream", "exit"}:
            raise CommandError(f"/{name} 请在交互式终端使用。")
        if name == "goal" and not arg:
            return TurnOutcome(
                status="command",
                reply_text=self.goal.format_status(cur_goal, cur_events, cur_tokens),
                tokens=cur_tokens,
            )

        if command and name == "goal":
            if command.clears_goal:
                if cur_goal is None:
                    return TurnOutcome(status="command", reply_text="No goal set", tokens=cur_tokens)
                new_events = self.goal.record_event(
                    cur_events, cur_goal, active=False, met=False, failed=False, reason="cleared", tokens=cur_tokens
                )
                await self.graph.aupdate_state(
                    cfg,
                    {"goal_active": None, "goal_events": new_events, "goal_consecutive_blocks": 0},
                )
                return TurnOutcome(
                    status="command",
                    reply_text=f"Goal cleared: {cur_goal['condition']}",
                    tokens=cur_tokens,
                )

            if cur_goal is not None:
                cur_events = self.goal.record_event(
                    cur_events, cur_goal, active=False, met=False, failed=False,
                    reason="replaced by a new goal", tokens=cur_tokens,
                )
            message_id = str(uuid4())
            new_goal = self.goal.make_goal_state(arg, cur_tokens)
            new_goal["message_id"] = message_id
            cur_events = self.goal.record_event(
                cur_events, new_goal, active=True, met=False, failed=False, reason="goal set"
            )
            await self.bus.events.apublish("goal.progress", cur_events[-1], source="host", ephemeral=True)
            input_state: dict[str, Any] = {
                "messages": [HumanMessage(content=arg, id=message_id, response_metadata={"astra_command": stripped})],
                "active_message_id": message_id,
                "active_request": arg,
                "turn_trigger": "user",
                "turn_count": 0,
                "max_turns": self.config.max_turns,
                "goal_active": new_goal,
                "goal_events": cur_events,
                "goal_consecutive_blocks": 0,
                "status": "running",
                "stop_reason": "",
            }
            self.session_titles.ensure_initial(thread_id, stripped)
            await self.bus.events.apublish(
                "user.prompt_submit", {"query": arg, "message_id": message_id}, source="host",
            )
            await self.graph.ainvoke(input_state, cfg)
            return await self._extract_outcome(cfg, prev_count)

        if name == "skill":
            return TurnOutcome(status="command", reply_text=format_skills(skill_summaries(self.skills)), tokens=cur_tokens)
        if name == "sessions":
            return TurnOutcome(
                status="command",
                reply_text=await self.list_sessions_summary(),
                tokens=cur_tokens,
            )
        if name == "use":
            msg = await self.switch_session(arg)
            return TurnOutcome(status="command", reply_text=msg)
        if name == "new":
            import secrets as _secrets

            fresh_tid = arg or f"session_{_secrets.token_hex(3)}"
            msg = await self.switch_session(fresh_tid)
            return TurnOutcome(status="command", reply_text=msg)
        if name == "history":
            n = int(arg or 10)
            return TurnOutcome(
                status="command",
                reply_text=await self.format_history(thread_id, limit=n),
                tokens=cur_tokens,
            )

        if name == "trace" and not arg:
            return TurnOutcome(
                status="command",
                reply_text=self.tracer.format_recent_summary(thread_id),
                tokens=cur_tokens,
            )
        if name == "trace" and arg == "on":
            self.tracer.set_console_enabled(True)
            return TurnOutcome(status="command", reply_text="Live call-chain console trace: ON", tokens=cur_tokens)
        if name == "trace" and arg == "off":
            self.tracer.set_console_enabled(False)
            return TurnOutcome(status="command", reply_text="Live call-chain console trace: OFF", tokens=cur_tokens)
        if name == "graph":
            mermaid_txt = self.graph.get_graph().draw_mermaid()
            return TurnOutcome(status="command", reply_text=mermaid_txt, tokens=cur_tokens)

        if name == "status":
            st = cur.get("status", "idle")
            turns = cur.get("turn_count", 0)
            g_txt = self.goal.format_status(cur_goal, cur_events, cur_tokens)
            return TurnOutcome(
                status="command",
                reply_text=f"status={st}, worker_tokens={cur_tokens}, turns={turns}\n{g_txt}",
                turns=turns,
                tokens=cur_tokens,
            )

        active_request = stripped
        if name == "continue":
            active_request = continuation_target(cur)
            if not active_request:
                raise CommandError("当前会话没有可继续的目标或请求，请先发送任务。")
            kind = "active goal" if cur_goal else "previous request"
            prompt_text = f"Continue the {kind}: {active_request}"
        else:
            prompt_text = stripped

        if not command:
            self.session_titles.ensure_initial(thread_id, stripped)
        message_id = str(uuid4())
        await self.bus.events.apublish(
            "user.prompt_submit", {"query": prompt_text, "message_id": message_id}, source="host",
        )
        await self.graph.ainvoke(
            {
                "messages": [HumanMessage(
                    content=prompt_text, id=message_id,
                    response_metadata={"astra_command": stripped} if command else {},
                )],
                "active_message_id": message_id,
                "active_request": active_request,
                "turn_trigger": "user",
                "turn_count": 0,
                "max_turns": self.config.max_turns,
                "goal_consecutive_blocks": 0,
                "status": "running",
                "stop_reason": "",
            },
            cfg,
        )
        return await self._extract_outcome(cfg, prev_count)

    async def resume_interrupt(
        self, approved: bool | dict[str, Any], *, thread_id: str | None = None
    ) -> TurnOutcome:
        cfg = self._run_config(thread_id)
        cur = await self.get_state_values(thread_id)
        prev_count = len(cur.get("messages", []))
        snap = await self.graph.aget_state(cfg)
        if not snap.interrupts:
            raise ValueError("No pending approval")
        pending = snap.interrupts[0].value
        payload = dict(approved) if isinstance(approved, dict) else {"approved": bool(approved)}
        if payload.get("request_id", pending.get("request_id")) != pending.get("request_id"):
            raise ValueError("Stale approval")
        payload.update(request_id=pending.get("request_id"), fingerprint=pending.get("fingerprint"))
        self.permissions.begin(cfg["configurable"]["thread_id"], cur.get("active_message_id", ""))
        with self.bus.events.session(cfg["configurable"]["thread_id"]):
            await self.graph.ainvoke(Command(resume=payload), cfg)
        return await self._extract_outcome(cfg, prev_count)

    async def poll_ingress(self, *, thread_id: str | None = None) -> TurnOutcome | None:
        tid = thread_id or self.default_thread_id
        if not self.bus.ingress.has_pending(tid):
            return None
        cfg = self._run_config(tid)
        snap = await self.graph.aget_state(cfg)
        if getattr(snap, "interrupts", ()):
            return None
        cur = dict(snap.values or {})
        if cur.get("status") in {"limit", "error", "failed"}:
            return None
        prev_count = len(cur.get("messages", []))
        reset_fields: dict[str, Any] = {"status": "running", "turn_trigger": "ingress"}
        if cur.get("status") != "defer":
            reset_fields["turn_count"] = 0
            reset_fields["goal_consecutive_blocks"] = 0
            reset_fields["max_turns"] = self.config.max_turns
        with self.bus.events.session(tid):
            await self.graph.ainvoke(reset_fields, cfg)
        return await self._extract_outcome(cfg, prev_count)

    async def aclose(self) -> None:
        async with AsyncExitStack() as cleanup:
            if self._lock_held:
                cleanup.callback(self._lock_cm.__exit__, None, None, None)
                self._lock_held = False
            if self._owns_checkpointer and isinstance(self.checkpointer, DurableSqliteSaver):
                cleanup.callback(self.checkpointer.close)
            cleanup.callback(self.mcp.close_all)
            cleanup.callback(self.background.stop_all)
            cleanup.push_async_callback(self.cron.stop)
            cleanup.callback(self.tracer.close)
            cleanup.callback(self.permissions.close)
            cleanup.push_async_callback(self.team.aclose)
