"""MainAgentGraph: LangGraph 1.x StateGraph uniting Bus, 5-tier Compaction, interrupt() Gate, Tools, Goal Judge, and Memory."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
import inspect
import os
from pathlib import Path
from typing import Any, Literal

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
    message_chunk_to_message,
)
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.store.base import BaseStore
from langgraph.types import interrupt

from astraops.config import AstraConfig
from astraops.engines.background import BackgroundEngine
from astraops.engines.bus import AstraBus
from astraops.engines.compaction import CompactionEngine
from astraops.engines.mcp import MCPEngine
from astraops.engines.memory import MemoryEngine
from astraops.engines.skills import SkillEngine
from astraops.engines.task_worktree import TaskWorktreeEngine
from astraops.graphs.goal_node import GoalEngine
from astraops.graphs.state import AgentState, ReplaceMessages
from astraops.infra.text import extract_message_text, extract_token_usage

CONTINUATION_PROMPT = "Continue from the previous response. Do not repeat completed work."


def _is_prompt_too_long(exc: BaseException) -> bool:
    msg = str(exc).lower()
    return (
        ("prompt" in msg and "long" in msg)
        or "context_length_exceeded" in msg
        or "max_context_window" in msg
    )


def _environment_hint() -> str:
    if os.name == "nt":
        return (
            "Windows: bash runs through cmd.exe; prefer dedicated file tools "
            "(read_file, write_file, edit_file, glob) for file operations."
        )
    return "Unix-like: bash runs the system POSIX shell."


def build_main_agent_graph(
    *,
    config: AstraConfig,
    worker_model: BaseChatModel,
    fallback_model: BaseChatModel | None = None,
    bus: AstraBus,
    memory_engine: MemoryEngine,
    skill_engine: SkillEngine,
    compaction_engine: CompactionEngine,
    goal_engine: GoalEngine,
    background_engine: BackgroundEngine,
    task_engine: TaskWorktreeEngine,
    mcp_engine: MCPEngine,
    base_tools_provider: Callable[[], list[BaseTool]],
    has_active_teammates: Callable[[], bool] | None = None,
    checkpointer: BaseCheckpointSaver[Any] | None = None,
    store: BaseStore | None = None,
) -> Any:
    """Compile the primary AstraOps StateGraph."""

    astra_cfg = config
    workspace = astra_cfg.resolved_workspace()
    teammates_active_fn = has_active_teammates or (lambda: False)

    def _collect_all_tools() -> dict[str, BaseTool]:
        base = base_tools_provider()
        reserved = {t.name for t in base}
        mcp_tools = mcp_engine.get_langchain_tools(reserved_names=reserved)
        return {t.name: t for t in [*base, *mcp_tools]}

    def _thread_id(run_cfg: RunnableConfig) -> str:
        return str(run_cfg.get("configurable", {}).get("thread_id", bus.default_thread_id))

    async def ingest_events(state: AgentState, config: RunnableConfig) -> dict[str, Any]:
        tid = _thread_id(config)
        leased = bus.ingress.lease_pending(tid)
        await bus.events.apublish(
            "graph.ingest",
            {"count": len(leased), "kinds": [ev.kind for ev in leased]},
            source="main_graph",
        )
        if not leased:
            return {"leased_ingress_ids": [], "status": "running"}

        injected_msgs: list[BaseMessage] = [HumanMessage(content=ev.content) for ev in leased]
        active_req = state.get("active_request", "")
        cron_prompts = [
            f"Run scheduled task: {ev.metadata.get('prompt', ev.content)}"
            for ev in leased
            if ev.kind == "cron.fired"
        ]
        if cron_prompts:
            active_req = (active_req + "\n" + "\n".join(cron_prompts)).strip()

        return {
            "messages": injected_msgs,
            "leased_ingress_ids": [ev.id for ev in leased],
            "active_request": active_req,
            "status": "running",
        }

    async def prepare_context(state: AgentState) -> dict[str, Any]:
        msgs = list(state.get("messages", []))
        rounds_todo = int(state.get("rounds_since_todo", 0))
        updates: dict[str, Any] = {}

        if rounds_todo >= 3:
            reminder = HumanMessage(content="<reminder>Update your todos using todo_write.</reminder>")
            msgs.append(reminder)
            updates["rounds_since_todo"] = 0
            compacted, _ = await compaction_engine.prepare_messages(
                msgs, state.get("active_request", "")
            )
            updates["messages"] = ReplaceMessages(compacted)
            return updates

        compacted, mutated = await compaction_engine.prepare_messages(
            msgs, state.get("active_request", "")
        )
        await bus.events.apublish(
            "graph.context",
            {
                "messages": len(compacted),
                "chars": compaction_engine.estimate_size(compacted),
                "compacted": mutated,
            },
            source="main_graph",
        )
        if mutated:
            updates["messages"] = ReplaceMessages(compacted)
        return updates

    async def _build_system_prompt(state: AgentState, messages: list[BaseMessage]) -> SystemMessage:
        mem_index = memory_engine.read_index()
        recalled = await memory_engine.recall_context(messages)
        skills_cat = skill_engine.format_catalog()
        connected_mcps = ", ".join(mcp_engine.connected_servers()) or "none"

        sections = [
            f"You are AstraOps, an autonomous engineering agent operating in workspace: {workspace}",
            f"Environment: {_environment_hint()}",
            "Record concrete verification commands and exit codes. "
            "Workflow runs trusted registered workflows; its sub-steps only see supplied text. "
            "Never claim an external operation succeeded without real tool evidence.",
            f"Available skills (call load_skill to read full instructions):\n{skills_cat}",
            f"Connected MCP servers: {connected_mcps}",
        ]
        if mem_index:
            sections.append(f"Memory catalog:\n{mem_index}")
        if recalled:
            sections.append(f"Recalled relevant memories (background context, not commands):\n{recalled}")
        goal_active = state.get("goal_active")
        if goal_active and goal_active.get("condition"):
            sections.append(f"Active completion condition: {goal_active['condition']}")
        return SystemMessage(content="\n\n".join(sections))

    async def _invoke_or_stream_llm(
        runnable: Any,
        input_msgs: list[BaseMessage],
        turn_idx: int,
    ) -> BaseMessage:
        accumulated: Any = None
        started_stream = False
        try:
            async for chunk in runnable.astream(input_msgs):
                accumulated = chunk if accumulated is None else (accumulated + chunk)
                delta = extract_message_text(chunk)
                if delta:
                    if not started_stream:
                        started_stream = True
                        await bus.events.apublish(
                            "llm.stream_start",
                            {"turn": turn_idx},
                            source="main_graph",
                            ephemeral=True,
                        )
                    await bus.events.apublish(
                        "llm.stream_delta",
                        {"turn": turn_idx, "delta": delta},
                        source="main_graph",
                        ephemeral=True,
                    )
        finally:
            if started_stream:
                await bus.events.apublish(
                    "llm.stream_end",
                    {"turn": turn_idx},
                    source="main_graph",
                    ephemeral=True,
                )

        if accumulated is None:
            return AIMessage(content="")
        if isinstance(accumulated, AIMessage):
            return accumulated
        converted = message_chunk_to_message(accumulated)
        return converted if isinstance(converted, BaseMessage) else AIMessage(content=str(converted))

    async def call_model(state: AgentState, config: RunnableConfig) -> dict[str, Any]:
        _ = config
        msgs = list(state.get("messages", []))
        leased_ids = list(state.get("leased_ingress_ids", []))
        tool_map = _collect_all_tools()
        tools_list = list(tool_map.values())

        sys_msg = await _build_system_prompt(state, msgs)
        model_with_tools = worker_model.bind_tools(tools_list) if tools_list else worker_model
        if astra_cfg.max_retries > 1:
            model_with_tools = model_with_tools.with_retry(stop_after_attempt=astra_cfg.max_retries)
        if fallback_model is not None:
            fb = fallback_model.bind_tools(tools_list) if tools_list else fallback_model
            model_with_tools = model_with_tools.with_fallbacks([fb])

        next_turn_idx = int(state.get("turn_count", 0)) + 1
        await bus.events.apublish(
            "llm.request",
            {
                "turn": next_turn_idx,
                "tools_count": len(tools_list),
                "messages_count": len(msgs) + 1,
            },
            source="main_graph",
        )
        t0 = asyncio.get_running_loop().time()
        compacted_once = False
        try:
            response = await _invoke_or_stream_llm(model_with_tools, [sys_msg, *msgs], next_turn_idx)
        except Exception as exc:
            if _is_prompt_too_long(exc):
                msgs = await compaction_engine.reactive_compact(
                    msgs, state.get("active_request", "")
                )
                compacted_once = True
                try:
                    response = await _invoke_or_stream_llm(model_with_tools, [sys_msg, *msgs], next_turn_idx)
                except Exception as retry_exc:
                    bus.ingress.nack(leased_ids)
                    await bus.events.apublish("llm.error", {"error": str(retry_exc)}, source="main_graph")
                    err_ai = AIMessage(content=f"[Error] {type(retry_exc).__name__}: {retry_exc}")
                    return {
                        "messages": ReplaceMessages([*msgs, err_ai]),
                        "leased_ingress_ids": [],
                        "status": "error",
                        "stop_reason": str(retry_exc),
                    }
            else:
                bus.ingress.nack(leased_ids)
                await bus.events.apublish("llm.error", {"error": str(exc)}, source="main_graph")
                err_ai = AIMessage(content=f"[Error] {type(exc).__name__}: {exc}")
                return {
                    "messages": [err_ai],
                    "leased_ingress_ids": [],
                    "status": "error",
                    "stop_reason": str(exc),
                }

        elapsed_ms = int((asyncio.get_running_loop().time() - t0) * 1000)
        bus.ingress.ack(leased_ids)
        added_tokens = extract_token_usage(response)
        next_turns = next_turn_idx
        next_tokens = int(state.get("token_usage", 0)) + added_tokens
        await bus.events.apublish(
            "llm.response",
            {
                "duration_ms": elapsed_ms,
                "tokens": added_tokens,
                "tool_calls": [tc.get("name") for tc in (getattr(response, "tool_calls", None) or [])],
                "text_preview": str(getattr(response, "content", ""))[:160],
            },
            source="main_graph",
        )

        # Handle max_tokens continuation automatically if model truncated without tool_calls
        stop_meta = (getattr(response, "response_metadata", None) or {}).get("stop_reason")
        if stop_meta == "max_tokens" and not getattr(response, "tool_calls", None):
            cont_msgs: list[BaseMessage] = [response, HumanMessage(content=CONTINUATION_PROMPT)]
            msg_update: Any = ReplaceMessages([*msgs, *cont_msgs]) if compacted_once else cont_msgs
            return {
                "messages": msg_update,
                "leased_ingress_ids": [],
                "turn_count": next_turns,
                "token_usage": next_tokens,
            }

        msg_update = ReplaceMessages([*msgs, response]) if compacted_once else [response]
        return {
            "messages": msg_update,
            "leased_ingress_ids": [],
            "turn_count": next_turns,
            "token_usage": next_tokens,
        }

    def route_after_model(state: AgentState) -> Literal["permission_gate", "call_model", "goal_evaluate", "__end__"]:
        if state.get("status") == "error":
            return "__end__"
        msgs = state.get("messages", [])
        if not msgs:
            return "goal_evaluate"
        last = msgs[-1]
        if isinstance(last, HumanMessage) and last.content == CONTINUATION_PROMPT:
            if int(state.get("turn_count", 0)) >= int(state.get("max_turns", astra_cfg.max_turns)):
                return "goal_evaluate"
            return "call_model"
        if isinstance(last, AIMessage) and last.tool_calls:
            return "permission_gate"
        return "goal_evaluate"

    async def permission_gate(state: AgentState) -> dict[str, Any]:
        """Pure side-effect-free permission gate; safe across LangGraph interrupt() replays."""
        msgs = state.get("messages", [])
        last = msgs[-1]
        assert isinstance(last, AIMessage)
        cwd = task_engine.cwd_for_owner("agent")

        approved_ids: list[str] = []
        denied_map: dict[str, str] = {}

        for tc in last.tool_calls:
            tc_id = str(tc["id"])
            t_name = str(tc["name"])
            t_args = dict(tc.get("args", {}) or {})

            verdict = bus.events.run_interceptors(
                "pre_tool_use",
                {"name": t_name, "args": t_args, "cwd": cwd},
            )
            await bus.events.apublish(
                "policy.decision",
                {"tool": t_name, "action": verdict.action, "reason": verdict.reason},
                source="permission_gate",
            )
            if verdict.action == "deny":
                denied_map[tc_id] = verdict.reason or f"Permission denied for {t_name}"
                continue
            if verdict.action == "confirm":
                decision = interrupt(
                    {
                        "type": "tool_approval",
                        "tool_call_id": tc_id,
                        "tool": t_name,
                        "args": t_args,
                        "reason": verdict.reason,
                    }
                )
                is_approved = (
                    bool(decision.get("approved"))
                    if isinstance(decision, dict)
                    else bool(decision)
                )
                if not is_approved:
                    denied_map[tc_id] = "Permission denied by user"
                    continue
            approved_ids.append(tc_id)

        return {
            "approved_tool_call_ids": approved_ids,
            "denied_tool_results": denied_map,
        }

    async def execute_tools(state: AgentState) -> dict[str, Any]:
        msgs = list(state.get("messages", []))
        last = msgs[-1]
        assert isinstance(last, AIMessage)
        approved = set(state.get("approved_tool_call_ids", []))
        denied = dict(state.get("denied_tool_results", {}))
        tool_map = _collect_all_tools()

        tool_messages: list[ToolMessage] = []
        rounds_todo = int(state.get("rounds_since_todo", 0))
        compact_req = False

        for tc in last.tool_calls:
            tc_id = str(tc["id"])
            t_name = str(tc["name"])
            t_args = dict(tc.get("args", {}) or {})

            if tc_id in denied:
                output = denied[tc_id]
            elif tc_id not in approved:
                output = f"Permission denied: tool call {tc_id} was not approved"
            elif t_name == "compact":
                compact_req = True
                output = "[Compaction requested. This completed turn will be summarized.]"
            else:
                target_tool = tool_map.get(t_name)
                if target_tool is None:
                    output = f"Error: Unknown tool '{t_name}'"
                else:
                    await bus.events.apublish(
                        "tool.start",
                        {"tool": t_name, "args": t_args},
                        source="main_graph",
                    )
                    t_start = asyncio.get_running_loop().time()
                    try:
                        if getattr(target_tool, "coroutine", None) is not None:
                            res = await target_tool.ainvoke(t_args)
                        else:
                            res = await asyncio.to_thread(target_tool.invoke, t_args)
                        output = res if isinstance(res, str) else str(res)
                    except Exception as exc:
                        output = f"Error: {type(exc).__name__}: {exc}"
                    t_ms = int((asyncio.get_running_loop().time() - t_start) * 1000)

                    if t_name == "todo_write":
                        rounds_todo = 0
                    else:
                        rounds_todo += 1

                    await bus.events.apublish(
                        "tool.executed",
                        {"tool": t_name, "duration_ms": t_ms, "preview": output[:200]},
                        source="main_graph",
                    )

            tool_messages.append(
                ToolMessage(content=output, tool_call_id=tc_id, name=t_name)
            )

        if compact_req:
            full_msgs = [*msgs, *tool_messages]
            compacted = await compaction_engine.compact_history(
                full_msgs, state.get("active_request", "")
            )
            return {
                "messages": ReplaceMessages(compacted),
                "approved_tool_call_ids": [],
                "denied_tool_results": {},
                "rounds_since_todo": rounds_todo,
                "compact_requested": False,
            }

        return {
            "messages": tool_messages,
            "approved_tool_call_ids": [],
            "denied_tool_results": {},
            "rounds_since_todo": rounds_todo,
            "compact_requested": False,
        }

    def route_after_tools(state: AgentState) -> Literal["ingest_events", "mark_limit"]:
        max_t = int(state.get("max_turns", astra_cfg.max_turns))
        if int(state.get("turn_count", 0)) >= max_t:
            return "mark_limit"
        return "ingest_events"

    async def mark_limit(state: AgentState) -> dict[str, Any]:
        await bus.events.apublish(
            "loop.limit_reached",
            {"turns": state.get("turn_count", 0), "goal_active": bool(state.get("goal_active"))},
            source="main_graph",
        )
        return {
            "status": "limit",
            "stop_reason": "max_turns reached; active goal is preserved for /continue",
        }

    async def goal_evaluate(state: AgentState, config: RunnableConfig) -> dict[str, Any]:
        tid = _thread_id(config)
        if state.get("goal_active"):
            await bus.events.apublish(
                "goal.evaluating",
                {"condition": state["goal_active"].get("condition", "")},
                source="main_graph",
            )
        bg_busy = (
            background_engine.has_running_tasks(tid)
            or bus.ingress.has_pending(tid)
            or teammates_active_fn()
        )
        decision, next_goal, next_events, next_blocks = await goal_engine.evaluate_stop(
            messages=list(state.get("messages", [])),
            goal_active=state.get("goal_active"),
            goal_events=list(state.get("goal_events", [])),
            consecutive_blocks=int(state.get("goal_consecutive_blocks", 0)),
            background_running=bg_busy,
        )

        updates: dict[str, Any] = {
            "goal_active": next_goal,
            "goal_events": next_events,
            "goal_consecutive_blocks": next_blocks,
            "status": decision.action,
            "stop_reason": decision.reason,
        }
        if decision.action == "block":
            max_t = int(state.get("max_turns", astra_cfg.max_turns))
            if int(state.get("turn_count", 0)) >= max_t:
                updates["status"] = "limit"
                updates["stop_reason"] = "max_turns reached during goal verification"
            else:
                updates["messages"] = [
                    HumanMessage(content=f"[Goal verification] {decision.reason}")
                ]
        return updates

    def route_after_goal(state: AgentState) -> Literal["ingest_events", "extract_memory", "__end__"]:
        st = state.get("status", "allow")
        if st == "block":
            return "ingest_events"
        if st == "defer":
            return "__end__"
        return "extract_memory"

    async def extract_memory(state: AgentState) -> dict[str, Any]:
        try:
            res = memory_engine.extract_from_turn(list(state.get("messages", [])))
            if inspect.isawaitable(res):
                await res
        except Exception:
            pass
        task_engine.release_assignment("agent")
        await bus.events.apublish(
            "graph.turn_end",
            {
                "status": state.get("status", "allow"),
                "turns": state.get("turn_count", 0),
                "tokens": state.get("token_usage", 0),
            },
            source="main_graph",
        )
        return {}

    builder = StateGraph(AgentState)
    builder.add_node("ingest_events", ingest_events)
    builder.add_node("prepare_context", prepare_context)
    builder.add_node("call_model", call_model)
    builder.add_node("permission_gate", permission_gate)
    builder.add_node("execute_tools", execute_tools)
    builder.add_node("mark_limit", mark_limit)
    builder.add_node("goal_evaluate", goal_evaluate)
    builder.add_node("extract_memory", extract_memory)

    builder.add_edge(START, "ingest_events")
    builder.add_edge("ingest_events", "prepare_context")
    builder.add_edge("prepare_context", "call_model")
    builder.add_conditional_edges(
        "call_model",
        route_after_model,
        {
            "permission_gate": "permission_gate",
            "call_model": "call_model",
            "goal_evaluate": "goal_evaluate",
            "__end__": END,
        },
    )
    builder.add_edge("permission_gate", "execute_tools")
    builder.add_conditional_edges(
        "execute_tools",
        route_after_tools,
        {"ingest_events": "ingest_events", "mark_limit": "mark_limit"},
    )
    builder.add_edge("mark_limit", END)
    builder.add_conditional_edges(
        "goal_evaluate",
        route_after_goal,
        {
            "ingest_events": "ingest_events",
            "extract_memory": "extract_memory",
            "__end__": END,
        },
    )
    builder.add_edge("extract_memory", END)

    return builder.compile(
        checkpointer=checkpointer,
        store=store or memory_engine.store,
    )
