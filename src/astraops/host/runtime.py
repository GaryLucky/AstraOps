"""AstraRuntime: Unified host container wiring all 13 sub-engines + DurableSqliteSaver + MainAgentGraph."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.tools import BaseTool
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.types import Command

from astraops.config import AstraConfig, build_chat_model
from astraops.engines.background import BackgroundEngine
from astraops.engines.bus import AstraBus
from astraops.engines.compaction import CompactionEngine
from astraops.engines.cron import CronEngine
from astraops.engines.hooks_policy import SecurityPolicyEngine
from astraops.engines.mcp import MCPEngine
from astraops.engines.memory import MemoryEngine
from astraops.engines.skills import SkillEngine
from astraops.engines.task_worktree import TaskWorktreeEngine
from astraops.graphs.goal_node import CLEAR_ALIASES, GoalEngine, PromptGoalEvaluator
from astraops.graphs.main_graph import build_main_agent_graph
from astraops.graphs.subagent import SubagentEngine
from astraops.graphs.team_graph import TeamEngine
from astraops.graphs.workflow_graph import WorkflowEngine
from astraops.infra.checkpointer import DurableSqliteSaver
from astraops.infra.locking import file_lock
from astraops.infra.text import extract_message_text
from astraops.tools.filesystem import build_filesystem_tools
from astraops.tools.runtime_tools import (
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


class AstraRuntime:
    """Lifecycle and execution facade for AstraOps (usable from CLI, tests, or HTTP servers)."""

    def __init__(
        self,
        config: AstraConfig,
        *,
        worker_model: BaseChatModel | None = None,
        evaluator_model: BaseChatModel | None = None,
        fallback_model: BaseChatModel | None = None,
        aux_model: BaseChatModel | None = None,
        checkpointer: BaseCheckpointSaver[Any] | None = None,
        shell_approval: Literal["always", "destructive_only", "never"] = "destructive_only",
        default_thread_id: str = "default",
    ) -> None:
        self.config = config
        self.workspace = config.resolved_workspace()
        self.default_thread_id = default_thread_id

        # Acquire per-workspace exclusive lock context if needed by CLI
        self._lock_cm = file_lock(self.workspace / ".agent" / "session.lock", non_blocking=True)
        self._lock_held = False

        # Models
        self.worker_model = worker_model or build_chat_model(
            config.model_id,
            provider=config.provider,
            api_key=config.api_key,
            base_url=config.base_url,
            max_tokens=config.default_max_tokens,
        )
        self.evaluator_model = evaluator_model or (
            build_chat_model(
                config.evaluator_model_id,
                provider=config.provider,
                api_key=config.api_key,
                base_url=config.base_url,
                max_tokens=1024,
            )
            if config.evaluator_model_id
            else self.worker_model
        )
        self.fallback_model = fallback_model or (
            build_chat_model(
                config.fallback_model_id,
                provider=config.provider,
                api_key=config.api_key,
                base_url=config.base_url,
                max_tokens=config.default_max_tokens,
            )
            if config.fallback_model_id
            else None
        )

        from astraops.infra.llm import ScriptedChatModel

        effective_aux = (
            aux_model
            if aux_model is not None
            else (None if isinstance(self.worker_model, ScriptedChatModel) else self.worker_model)
        )

        # 1. Bus Engine (#1)
        self.bus = AstraBus(self.workspace, default_thread_id=default_thread_id)

        # 2. Domain Engines (#2 - #12)
        self.memory = MemoryEngine(self.workspace, model=effective_aux, event_bus=self.bus.events)
        self.skills = SkillEngine(self.workspace, fallback_dir=config.skills_fallback_dir)
        self.policy = SecurityPolicyEngine(
            self.workspace, event_bus=self.bus.events, shell_approval=shell_approval
        )
        self.compaction = CompactionEngine(
            self.workspace,
            model=effective_aux,
            event_bus=self.bus.events,
            context_limit=config.context_limit,
            persist_threshold=config.persist_threshold,
            keep_recent_tool_results=config.keep_recent_tool_results,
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
        self.team = TeamEngine(
            model=self.worker_model,
            bus=self.bus,
            task_engine=self.tasks,
            background_engine=self.background,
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
        self._owns_checkpointer = checkpointer is None
        self.checkpointer: BaseCheckpointSaver[Any] = checkpointer or DurableSqliteSaver(
            self.workspace / ".agent" / "checkpoints.sqlite"
        )

        # Assemble base tools
        self._active_tid = default_thread_id
        self._todos: list[dict[str, str]] = []
        self._base_tools = self._assemble_builtin_tools()

        # 13. Main LangGraph (#13)
        self.graph = build_main_agent_graph(
            config=self.config,
            worker_model=self.worker_model,
            fallback_model=self.fallback_model,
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
            thread_id_getter=lambda: self._active_tid,
            on_todos_updated=lambda items: setattr(self, "_todos", items),
            include_write_tools=True,
            include_todo_and_compact=True,
        )
        task_tools = build_task_worktree_tools(self.tasks, default_owner="agent")
        wf_tool = self.workflow.build_tool()
        team_tools = self.team.build_lead_tools()

        prelim_names = {t.name for t in [*fs_tools, *task_tools, wf_tool, *team_tools]}
        svc_tools = build_runtime_service_tools(
            skill_engine=self.skills,
            cron_engine=self.cron,
            mcp_engine=self.mcp,
            reserved_tool_names_getter=lambda: prelim_names | {"load_skill", "schedule_cron", "list_crons", "cancel_cron", "connect_mcp", "subagent"},
            subagent_runner=self.subagent.run_sync,
        )
        return [*fs_tools, *task_tools, *svc_tools, wf_tool, *team_tools]

    def _run_config(self, thread_id: str | None = None) -> dict[str, Any]:
        tid = thread_id or self.default_thread_id
        self._active_tid = tid
        return {
            "configurable": {"thread_id": tid},
            "recursion_limit": max(150, self.config.max_turns * 6),
        }

    async def get_state_values(self, thread_id: str | None = None) -> dict[str, Any]:
        snap = await self.graph.aget_state(self._run_config(thread_id))
        return dict(snap.values or {})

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
        return TurnOutcome(
            status=status,
            reply_text="\n\n".join(new_ai_texts),
            stop_reason=str(vals.get("stop_reason", "")),
            turns=int(vals.get("turn_count", 0)),
            tokens=int(vals.get("token_usage", 0)),
            pending_interrupts=interrupts,
        )

    async def submit(self, query: str, *, thread_id: str | None = None) -> TurnOutcome:
        cfg = self._run_config(thread_id)
        stripped = query.strip()
        cur = await self.get_state_values(thread_id)
        cur_tokens = int(cur.get("token_usage", 0))
        cur_goal = cur.get("goal_active")
        cur_events = list(cur.get("goal_events", []))
        prev_count = len(cur.get("messages", []))

        if stripped == "/goal":
            return TurnOutcome(
                status="command",
                reply_text=self.goal.format_status(cur_goal, cur_events, cur_tokens),
                tokens=cur_tokens,
            )

        if stripped.startswith("/goal "):
            arg = stripped[6:].strip()
            if arg.lower() in CLEAR_ALIASES:
                if cur_goal is None:
                    return TurnOutcome(status="command", reply_text="No goal set", tokens=cur_tokens)
                new_events = self.goal.record_event(
                    cur_events, cur_goal, active=False, met=False, failed=False, reason="cleared"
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
                    cur_events, cur_goal, active=False, met=False, failed=False, reason="replaced by a new goal"
                )
            new_goal = self.goal.make_goal_state(arg, cur_tokens)
            cur_events = self.goal.record_event(
                cur_events, new_goal, active=True, met=False, failed=False, reason="goal set"
            )
            input_state: dict[str, Any] = {
                "messages": [HumanMessage(content=arg)],
                "active_request": arg,
                "turn_count": 0,
                "max_turns": self.config.max_turns,
                "goal_active": new_goal,
                "goal_events": cur_events,
                "goal_consecutive_blocks": 0,
                "status": "running",
                "stop_reason": "",
            }
            await self.bus.events.apublish("user.prompt_submit", {"query": arg}, source="host")
            await self.graph.ainvoke(input_state, cfg)
            return await self._extract_outcome(cfg, prev_count)

        if stripped == "/status":
            st = cur.get("status", "idle")
            turns = cur.get("turn_count", 0)
            g_txt = self.goal.format_status(cur_goal, cur_events, cur_tokens)
            return TurnOutcome(
                status="command",
                reply_text=f"status={st}, worker_tokens={cur_tokens}, turns={turns}\n{g_txt}",
                turns=turns,
                tokens=cur_tokens,
            )

        if stripped == "/continue":
            if cur_goal:
                prompt_text = f"Continue the active goal: {cur_goal['condition']}"
            else:
                prompt_text = f"Continue the previous request: {cur.get('active_request', '')}"
        else:
            prompt_text = stripped

        await self.bus.events.apublish("user.prompt_submit", {"query": prompt_text}, source="host")
        await self.graph.ainvoke(
            {
                "messages": [HumanMessage(content=prompt_text)],
                "active_request": prompt_text,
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
        payload = approved if isinstance(approved, dict) else {"approved": bool(approved)}
        await self.graph.ainvoke(Command(resume=payload), cfg)
        return await self._extract_outcome(cfg, prev_count)

    async def poll_ingress(self, *, thread_id: str | None = None) -> TurnOutcome | None:
        tid = thread_id or self.default_thread_id
        if not self.bus.ingress.has_pending(tid):
            return None
        cfg = self._run_config(tid)
        cur = await self.get_state_values(tid)
        if cur.get("status") in {"limit", "error", "failed"}:
            return None
        prev_count = len(cur.get("messages", []))
        reset_fields: dict[str, Any] = {"status": "running"}
        if cur.get("status") != "defer":
            reset_fields["turn_count"] = 0
            reset_fields["goal_consecutive_blocks"] = 0
        await self.graph.ainvoke(reset_fields, cfg)
        return await self._extract_outcome(cfg, prev_count)

    async def aclose(self) -> None:
        await self.cron.stop()
        self.background.stop_all()
        self.mcp.close_all()
        if self._owns_checkpointer and isinstance(self.checkpointer, DurableSqliteSaver):
            self.checkpointer.close()
        if self._lock_held:
            self._lock_cm.__exit__(None, None, None)
            self._lock_held = False
