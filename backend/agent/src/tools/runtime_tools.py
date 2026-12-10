"""LangChain @tool wrappers for TaskWorktreeEngine, SkillEngine, CronEngine, MCPEngine, and Subagent."""
from __future__ import annotations

from dataclasses import asdict
import json
from typing import Callable

from langchain_core.tools import BaseTool, tool

from astraops.engines.cron import CronEngine
from astraops.engines.mcp import MCPEngine
from astraops.engines.skills import SkillEngine
from astraops.engines.task_worktree import TaskWorktreeEngine


def build_task_worktree_tools(
    task_engine: TaskWorktreeEngine, *, default_owner: str = "agent"
) -> list[BaseTool]:
    @tool
    def create_task(subject: str, description: str = "") -> str:
        """Create a persistent task in the workspace Task DAG."""
        rec = task_engine.create_task(subject, description)
        return json.dumps(asdict(rec), ensure_ascii=False)

    @tool
    def update_task(
        task_id: str,
        status: str | None = None,
        add_blocked_by: list[str] | None = None,
    ) -> str:
        """Update task status or add upstream blocker task IDs (cycle-checked)."""
        rec = task_engine.update_task(task_id, status=status, add_blocked_by=add_blocked_by)
        return json.dumps(asdict(rec), ensure_ascii=False)

    @tool
    def list_tasks() -> str:
        """List all tasks in the Task DAG."""
        items = [asdict(t) for t in task_engine.list_tasks()]
        return json.dumps(items, ensure_ascii=False)

    @tool
    def get_task(task_id: str) -> str:
        """Read one task by ID."""
        return json.dumps(asdict(task_engine.load_task(task_id)), ensure_ascii=False)

    @tool
    def claim_task(task_id: str) -> str:
        """Claim an unblocked task for execution."""
        rec = task_engine.claim_task(task_id, default_owner)
        return json.dumps(asdict(rec), ensure_ascii=False)

    @tool
    def complete_task(task_id: str) -> str:
        """Mark a claimed task as completed."""
        rec = task_engine.complete_task(task_id, default_owner)
        return json.dumps(asdict(rec), ensure_ascii=False)

    @tool
    def create_worktree(name: str, task_id: str) -> str:
        """Create and bind an isolated Git worktree to a task."""
        path = task_engine.create_worktree(name, task_id)
        return f"Created worktree '{name}' for {task_id} at {path}"

    @tool
    def remove_worktree(name: str) -> str:
        """Remove a clean, idle Git worktree."""
        return task_engine.remove_worktree(name)

    return [
        create_task,
        update_task,
        list_tasks,
        get_task,
        claim_task,
        complete_task,
        create_worktree,
        remove_worktree,
    ]


def build_runtime_service_tools(
    *,
    skill_engine: SkillEngine,
    cron_engine: CronEngine,
    mcp_engine: MCPEngine,
    reserved_tool_names_getter: Callable[[], set[str]],
    subagent_runner: Callable[[str], str] | None = None,
) -> list[BaseTool]:
    @tool
    def load_skill(name: str) -> str:
        """Load the full SKILL.md instructions for an installed skill by name."""
        return skill_engine.load_skill(name)

    @tool
    def schedule_cron(cron: str, prompt: str, durable: bool = True) -> str:
        """Schedule a recurring 5-field cron task that injects prompt into this session."""
        job = cron_engine.schedule(cron, prompt, durable=durable)
        return json.dumps(asdict(job), ensure_ascii=False)

    @tool
    def list_crons() -> str:
        """List active scheduled cron jobs."""
        return json.dumps([asdict(j) for j in cron_engine.list_jobs()], ensure_ascii=False)

    @tool
    def cancel_cron(job_id: str) -> str:
        """Cancel a scheduled cron job by ID."""
        ok = cron_engine.cancel(job_id)
        return f"Cancelled {job_id}" if ok else f"Cron job not found: {job_id}"

    avail = ", ".join(mcp_engine.available_server_names()) or "none"

    @tool
    def connect_mcp(name: str) -> str:
        """Connect a host-configured MCP server and merge its tools into the pool."""
        return mcp_engine.connect(name, existing_tool_names=reserved_tool_names_getter())

    connect_mcp.description = f"Connect a host-configured MCP server. Available: {avail}"

    tools: list[BaseTool] = [load_skill, schedule_cron, list_crons, cancel_cron, connect_mcp]

    if subagent_runner is not None:

        @tool
        def subagent(prompt: str) -> str:
            """Delegate an isolated research/inspection sub-task to a fresh subagent context."""
            return subagent_runner(prompt)

        tools.append(subagent)

    return tools
