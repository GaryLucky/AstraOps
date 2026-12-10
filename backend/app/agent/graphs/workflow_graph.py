"""WorkflowEngine: Trusted workflow registry + LangGraph Send fan-out subgraph + durable semantic journal."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
import hashlib
import json
import operator
import os
from pathlib import Path
import re
import secrets
from typing import Annotated, Any, TypedDict

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.tools import BaseTool, tool
from langgraph.graph import END, START, StateGraph
from langgraph.types import Send

from backend.app.agent.engines.bus.events import EventBus
from backend.app.infra.locking import LockBusyError, file_lock
from backend.app.infra.storage import atomic_write_json
from backend.app.infra.text import (
    extract_json_object,
    extract_message_text,
    extract_token_usage,
)

WORKFLOW_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
RUN_ID_RE = re.compile(r"^wf_[A-Za-z0-9][A-Za-z0-9._-]{0,63}_[0-9a-f]{16}$")
_CACHE_MISS = object()


class WorkflowInputError(ValueError):
    """Raised on invalid workflow input, schema failure, budget cap, or lock conflict."""


def _stable_hash(text: str) -> int:
    return int(hashlib.sha256(text.encode("utf-8")).hexdigest(), 16)


class SimpleJsonSchema:
    """Lightweight JSON schema validator backing ctx.agent(schema=...)."""

    def __init__(self, schema: dict[str, Any]) -> None:
        self.schema = schema

    def validate(self, value: Any, schema: dict[str, Any] | None = None) -> tuple[bool, str | None]:
        sch = self.schema if schema is None else schema
        if "enum" in sch and value not in sch["enum"]:
            return False, f"expected one of {sch['enum']}"
        t = sch.get("type")
        if t == "object":
            if not isinstance(value, dict):
                return False, "expected object"
            for req in sch.get("required", []):
                if req not in value:
                    return False, f"missing required key '{req}'"
            for k, sub in sch.get("properties", {}).items():
                if k in value:
                    ok, err = self.validate(value[k], sub)
                    if not ok:
                        return False, f"{k}: {err}"
            return True, None
        if t == "array":
            if not isinstance(value, list):
                return False, "expected array"
            items = sch.get("items")
            if items:
                for i, el in enumerate(value):
                    ok, err = self.validate(el, items)
                    if not ok:
                        return False, f"[{i}]: {err}"
            return True, None
        if t == "string":
            return (True, None) if isinstance(value, str) else (False, "expected string")
        if t == "boolean":
            return (True, None) if isinstance(value, bool) else (False, "expected boolean")
        if t in ("number", "integer"):
            ok = isinstance(value, (int, float)) and not isinstance(value, bool)
            return (True, None) if ok else (False, "expected number")
        return True, None


class WorkflowJournal:
    """Append-only semantic step journal enabling deterministic resume across restarts."""

    def __init__(self, store_dir: Path, run_id: str, *, resume: bool) -> None:
        store_dir.mkdir(parents=True, exist_ok=True)
        self.path = store_dir / f"{run_id}.journal.jsonl"
        self.cache: dict[str, Any] = {}
        if resume:
            if not self.path.exists():
                raise WorkflowInputError(f"resume journal not found for {run_id}")
            for lineno, line in enumerate(self.path.read_text(encoding="utf-8").splitlines(), 1):
                try:
                    rec = json.loads(line)
                    if not isinstance(rec, dict) or not isinstance(rec.get("key"), str) or "value" not in rec:
                        raise ValueError("malformed record")
                except Exception as exc:
                    raise WorkflowInputError(f"invalid resume journal record at line {lineno}") from exc
                self.cache[rec["key"]] = rec["value"]
            self._handle = self.path.open("a", encoding="utf-8")
        else:
            self._handle = self.path.open("w", encoding="utf-8")

    @staticmethod
    def make_key(kind: str, label: str, prompt: str, schema: dict[str, Any] | None) -> str:
        basis = f"{kind}|{label}|{prompt}|{json.dumps(schema, sort_keys=True)}"
        return f"{kind}-{_stable_hash(basis) % 10**10:010d}"

    def get(self, key: str) -> Any:
        return self.cache.get(key, _CACHE_MISS)

    def record(self, key: str, value: Any) -> None:
        self._handle.write(json.dumps({"key": key, "value": value}, ensure_ascii=False) + "\n")
        self._handle.flush()
        self.cache[key] = value

    def close(self) -> None:
        self._handle.close()


class TokenBudget:
    def __init__(self, total: int | None = None) -> None:
        self.total = total
        self.spent = 0

    def add(self, tokens: int) -> None:
        if self.total is not None and self.spent + tokens > self.total:
            raise WorkflowInputError(f"token budget exceeded ({self.spent + tokens} > {self.total})")
        self.spent += tokens

    def remaining(self) -> float:
        return float("inf") if self.total is None else max(0, self.total - self.spent)


@dataclass
class SharedRunLimits:
    agent_cap: int
    concurrency: int

    def __post_init__(self) -> None:
        self.agents_claimed = 0
        self.semaphore = asyncio.Semaphore(self.concurrency)

    def claim(self) -> None:
        self.agents_claimed += 1
        if self.agents_claimed > self.agent_cap:
            raise WorkflowInputError(f"agent() cap reached ({self.agent_cap})")


class ExecutionContext:
    """Orchestration primitives passed to trusted workflow functions & LangGraph nodes."""

    def __init__(
        self,
        *,
        engine: WorkflowEngine,
        run_id: str,
        journal: WorkflowJournal,
        budget: TokenBudget,
        limits: SharedRunLimits,
        usage: dict[str, int],
        progress: list[dict[str, Any]],
        depth: int = 0,
    ) -> None:
        self._engine = engine
        self.run_id = run_id
        self.journal = journal
        self.budget = budget
        self.limits = limits
        self.usage = usage
        self.progress = progress
        self._depth = depth
        self._phase: str | None = None
        self._phases_seen: set[str] = set()

    def phase(self, title: str) -> None:
        self._phase = title
        if title not in self._phases_seen:
            self._phases_seen.add(title)
            ev = {"type": "workflow_phase", "title": title}
            self.progress.append(ev)
            if self._engine.event_bus:
                self._engine.event_bus.publish("workflow.phase", {"run_id": self.run_id, **ev}, source="workflow")

    def log(self, message: str) -> None:
        ev = {"type": "workflow_log", "message": message}
        self.progress.append(ev)
        if self._engine.event_bus:
            self._engine.event_bus.publish("workflow.log", {"run_id": self.run_id, **ev}, source="workflow")

    async def _invoke_step_llm(self, prompt: str, schema: dict[str, Any] | None) -> tuple[Any, int]:
        req = prompt
        if schema is not None:
            req += "\n\nReturn ONLY one JSON object matching this schema:\n" + json.dumps(
                schema, ensure_ascii=False, sort_keys=True
            )
        sys_msg = SystemMessage(
            content=(
                "You are a focused workflow step agent with NO file or shell tools. "
                "Respond strictly based on the supplied prompt text."
            )
        )
        resp = await self._engine.model.ainvoke([sys_msg, HumanMessage(content=req)])
        tokens = extract_token_usage(resp)
        txt = extract_message_text(resp).strip()
        if schema is None:
            return txt, tokens
        try:
            return extract_json_object(txt), tokens
        except ValueError:
            return txt, tokens

    async def agent(
        self,
        prompt: str,
        *,
        schema: dict[str, Any] | None = None,
        label: str | None = None,
        phase: str | None = None,
    ) -> Any:
        step_label = label or (prompt[:24] + "...")
        self.limits.claim()
        if self.budget.remaining() <= 0:
            raise WorkflowInputError("token budget exceeded")

        key = self.journal.make_key("agent", step_label, prompt, schema)
        cached = self.journal.get(key)
        if cached is not _CACHE_MISS:
            if schema is not None:
                ok, err = SimpleJsonSchema(schema).validate(cached)
                if not ok:
                    raise WorkflowInputError(f"cached agent output failed schema validation: {err}")
            ev = {"type": "workflow_agent", "label": step_label, "phase": phase or self._phase, "status": "cached"}
            self.progress.append(ev)
            return cached

        async with self.limits.semaphore:
            result, tokens = await self._invoke_step_llm(prompt, schema)
            if schema is not None:
                ok, err = SimpleJsonSchema(schema).validate(result)
                if not ok:
                    retry_val, retry_tok = await self._invoke_step_llm(
                        prompt + "\n\nReturn valid JSON matching the schema.", schema
                    )
                    result = retry_val
                    tokens += retry_tok
                    ok, err = SimpleJsonSchema(schema).validate(result)
                    if not ok:
                        raise WorkflowInputError(f"agent(schema) invalid output after retry: {err}")

        self.budget.add(tokens)
        self.usage["agents"] += 1
        self.usage["tokens"] += tokens
        self.journal.record(key, result)
        ev = {"type": "workflow_agent", "label": step_label, "phase": phase or self._phase, "status": "done"}
        self.progress.append(ev)
        if self._engine.event_bus:
            await self._engine.event_bus.apublish("workflow.agent", {"run_id": self.run_id, **ev}, source="workflow")
        return result

    async def parallel(self, thunks: list[Callable[[], Awaitable[Any]]]) -> list[Any]:
        return list(await asyncio.gather(*(t() for t in thunks)))

    async def pipeline(
        self, items: list[Any], *stages: Callable[[Any, Any, int], Awaitable[Any]]
    ) -> list[Any]:
        async def _run_one(item: Any, idx: int) -> Any:
            val = item
            for st in stages:
                val = await st(val, item, idx)
            return val

        return list(await asyncio.gather(*(_run_one(it, i) for i, it in enumerate(items))))

    async def workflow(self, name: str, args: dict[str, Any] | None = None) -> Any:
        if self._depth >= 1:
            raise WorkflowInputError("workflow() nesting is limited to one level")
        if name not in self._engine.workflows:
            raise WorkflowInputError(f"unknown workflow '{name}'")
        _, fn = self._engine.workflows[name]
        child = ExecutionContext(
            engine=self._engine,
            run_id=self.run_id,
            journal=self.journal,
            budget=self.budget,
            limits=self.limits,
            usage=self.usage,
            progress=self.progress,
            depth=self._depth + 1,
        )
        return await fn(child, dict(args or {}))


# -- Built-in LangGraph Send Fan-Out Subgraph for `review-changes` --

FINDINGS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["findings"],
    "properties": {
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["title", "severity"],
                "properties": {
                    "title": {"type": "string"},
                    "severity": {"type": "string", "enum": ["high", "medium", "low"]},
                },
            },
        }
    },
}

VERDICT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["isReal", "reason"],
    "properties": {"isReal": {"type": "boolean"}, "reason": {"type": "string"}},
}

REVIEW_DIMENSIONS = ("correctness", "security", "performance", "style")


class _ReviewGraphState(TypedDict, total=False):
    review_input: str
    dimension: str
    candidate: dict[str, Any]
    audited_candidates: Annotated[list[dict[str, Any]], operator.add]
    verified_items: Annotated[list[dict[str, Any]], operator.add]
    confirmed: list[dict[str, Any]]


async def review_changes_langgraph_workflow(ctx: ExecutionContext, args: dict[str, Any]) -> dict[str, Any]:
    """Multi-dimensional code review implemented as a LangGraph StateGraph with `Send` fan-out."""
    changes = args.get("changes", "")
    if not isinstance(changes, str):
        raise WorkflowInputError("args.changes must be a string")
    review_input = changes.strip() or "No change context was supplied."

    def fan_out_dimensions(state: _ReviewGraphState) -> list[Send]:
        ctx.phase("Review")
        return [
            Send("audit_dimension", {"review_input": state["review_input"], "dimension": dim})
            for dim in REVIEW_DIMENSIONS
        ]

    async def audit_dimension(state: _ReviewGraphState) -> dict[str, Any]:
        dim = state["dimension"]
        out = await ctx.agent(
            f"Review this change context for {dim} issues. Report only issues supported by supplied text.\n\n"
            f"{state['review_input']}",
            schema=FINDINGS_SCHEMA,
            label=f"audit:{dim}",
            phase="Review",
        )
        candidates = [{"dimension": dim, **f} for f in out.get("findings", [])]
        return {"audited_candidates": candidates}

    def fan_out_verifiers(state: _ReviewGraphState) -> list[Send] | str:
        candidates = state.get("audited_candidates", [])
        if not candidates:
            return "aggregate_confirmed"
        ctx.phase("Verify")
        return [
            Send("verify_candidate", {"review_input": state["review_input"], "candidate": item})
            for item in candidates
        ]

    async def verify_candidate(state: _ReviewGraphState) -> dict[str, Any]:
        cand = state["candidate"]
        dim = cand["dimension"]
        verdict = await ctx.agent(
            f"Adversarially verify this {dim} finding against the supplied change context.\n\n"
            f"Change context:\n{state['review_input']}\n\n"
            f"Finding:\n{json.dumps({'title': cand['title'], 'severity': cand['severity']})}",
            schema=VERDICT_SCHEMA,
            label=f"verify:{dim}:{cand['title']}",
            phase="Verify",
        )
        if verdict and verdict.get("isReal"):
            return {"verified_items": [cand]}
        return {"verified_items": []}

    def aggregate_confirmed(state: _ReviewGraphState) -> dict[str, Any]:
        items = list(state.get("verified_items", []))
        items.sort(key=lambda f: {"high": 0, "medium": 1, "low": 2}.get(str(f.get("severity")), 3))
        ctx.log(f"confirmed {len(items)} real finding(s)")
        return {"confirmed": items}

    sg = StateGraph(_ReviewGraphState)
    sg.add_node("audit_dimension", audit_dimension)
    sg.add_node("verify_candidate", verify_candidate)
    sg.add_node("aggregate_confirmed", aggregate_confirmed)

    sg.add_conditional_edges(START, fan_out_dimensions, ["audit_dimension"])
    sg.add_conditional_edges("audit_dimension", fan_out_verifiers, ["verify_candidate", "aggregate_confirmed"])
    sg.add_edge("verify_candidate", "aggregate_confirmed")
    sg.add_edge("aggregate_confirmed", END)

    compiled = sg.compile()
    final_state = await compiled.ainvoke(
        {"review_input": review_input, "audited_candidates": [], "verified_items": []}
    )
    return {"confirmed": final_state.get("confirmed", [])}


WorkflowScriptFn = Callable[[ExecutionContext, dict[str, Any]], Awaitable[Any]]


class WorkflowEngine:
    """Trusted workflow runtime combining LangGraph subgraphs, Send fan-out, and durable journals."""

    def __init__(
        self,
        workspace: Path,
        model: BaseChatModel,
        *,
        event_bus: EventBus | None = None,
        concurrency: int = 8,
        agent_cap: int = 1000,
    ) -> None:
        self.workspace = workspace.resolve()
        self.store_dir = self.workspace / ".agent" / "workflows"
        self.model = model
        self.event_bus = event_bus
        self.concurrency = concurrency
        self.agent_cap = agent_cap
        self.workflows: dict[str, tuple[dict[str, Any], WorkflowScriptFn]] = {}
        self.register_workflow(
            {
                "name": "review-changes",
                "description": "Review code changes across 4 dimensions using LangGraph Send fan-out and adversarial verification.",
                "phases": ["Review", "Verify"],
            },
            review_changes_langgraph_workflow,
        )

    @staticmethod
    def validate_meta(meta: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(meta, dict) or not meta.get("name") or not meta.get("description"):
            raise WorkflowInputError("workflow meta requires 'name' and 'description'")
        name = meta["name"]
        if not isinstance(name, str) or not WORKFLOW_NAME_RE.fullmatch(name):
            raise WorkflowInputError("invalid workflow meta.name slug")
        if "phases" in meta:
            phases = meta["phases"]
            if not isinstance(phases, list) or not all(isinstance(p, str) and p for p in phases):
                raise WorkflowInputError("meta.phases must be non-empty strings")
        return meta

    @staticmethod
    def validate_run_id(run_id: str) -> str:
        if not isinstance(run_id, str) or not RUN_ID_RE.fullmatch(run_id):
            raise WorkflowInputError("invalid workflow runId")
        return run_id

    def register_workflow(self, meta: dict[str, Any], fn: WorkflowScriptFn) -> None:
        valid = self.validate_meta(meta)
        self.workflows[valid["name"]] = (valid, fn)

    def _reserve_run_id(self, name: str) -> str:
        self.store_dir.mkdir(parents=True, exist_ok=True)
        for _ in range(32):
            rid = self.validate_run_id(f"wf_{name}_{secrets.token_hex(8)}")
            snap = self.store_dir / f"{rid}.json"
            try:
                fd = os.open(snap, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                continue
            os.close(fd)
            return rid
        raise WorkflowInputError("could not allocate unique workflow runId")

    def _read_snapshot(self, run_id: str) -> dict[str, Any]:
        path = self.store_dir / f"{run_id}.json"
        if not path.exists():
            raise WorkflowInputError(f"resume snapshot not found for {run_id}")
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise WorkflowInputError(f"invalid resume snapshot for {run_id}") from exc
        if not isinstance(data, dict):
            raise WorkflowInputError(f"invalid resume snapshot for {run_id}")
        return data

    async def arun(
        self,
        name: str,
        args: dict[str, Any] | None = None,
        resume_from_run_id: str | None = None,
    ) -> dict[str, Any]:
        if not isinstance(name, str) or name not in self.workflows:
            raise WorkflowInputError(f"unknown workflow '{name}'")
        if args is not None and not isinstance(args, dict):
            raise WorkflowInputError("workflow args must be an object")

        meta, script_fn = self.workflows[name]
        resuming = resume_from_run_id is not None
        run_id = self.validate_run_id(resume_from_run_id) if resuming else self._reserve_run_id(name)
        lock_path = self.store_dir / f"{run_id}.lock"

        try:
            with file_lock(lock_path, non_blocking=True):
                return await self._execute_locked(meta, script_fn, args, run_id, resuming)
        except LockBusyError as exc:
            raise WorkflowInputError(f"workflow run {run_id} is already active") from exc

    async def _execute_locked(
        self,
        meta: dict[str, Any],
        script_fn: WorkflowScriptFn,
        args: dict[str, Any] | None,
        run_id: str,
        resuming: bool,
    ) -> dict[str, Any]:
        if resuming:
            snap = self._read_snapshot(run_id)
            if snap.get("workflowName") != meta["name"]:
                raise WorkflowInputError("resume runId does not match workflow name")
            saved_args = snap.get("args", {})
            if args is None:
                effective_args = dict(saved_args)
            elif args != saved_args:
                raise WorkflowInputError("resume args do not match original run")
            else:
                effective_args = dict(args)
            journal = WorkflowJournal(self.store_dir, run_id, resume=True)
        else:
            effective_args = dict(args or {})
            journal = WorkflowJournal(self.store_dir, run_id, resume=False)

        task_id = f"local_workflow_{run_id}"
        usage = {"agents": 0, "tokens": 0}
        progress: list[dict[str, Any]] = []
        status = "running"

        def _task_dict() -> dict[str, Any]:
            return {
                "taskId": task_id,
                "taskType": "local_workflow",
                "runId": run_id,
                "workflowName": meta["name"],
                "status": status,
                "usage": dict(usage),
                "progress": list(progress),
            }

        launched = {
            "status": "async_launched",
            "taskId": task_id,
            "taskType": "local_workflow",
            "runId": run_id,
            "workflowName": meta["name"],
        }
        atomic_write_json(
            self.store_dir / f"{run_id}.json",
            {"runId": run_id, "workflowName": meta["name"], "args": effective_args, "task": _task_dict()},
        )

        try:
            ctx = ExecutionContext(
                engine=self,
                run_id=run_id,
                journal=journal,
                budget=TokenBudget(effective_args.get("budget")),
                limits=SharedRunLimits(agent_cap=self.agent_cap, concurrency=self.concurrency),
                usage=usage,
                progress=progress,
            )
            result = await script_fn(ctx, effective_args)
            status = "completed"
        except Exception as exc:
            status = "failed"
            result = {"error": str(exc)}
        finally:
            journal.close()

        atomic_write_json(self.store_dir / f"{run_id}.output.json", result)
        atomic_write_json(
            self.store_dir / f"{run_id}.json",
            {"runId": run_id, "workflowName": meta["name"], "args": effective_args, "task": _task_dict()},
        )
        (self.store_dir / "last_run.txt").write_text(run_id, encoding="utf-8")
        if self.event_bus:
            await self.event_bus.apublish(
                "workflow.completed",
                {"run_id": run_id, "workflow": meta["name"], "status": status, "usage": usage},
                source="workflow",
            )
        return {"launched": launched, "result": result, "task": _task_dict()}

    def build_tool(self) -> BaseTool:
        engine = self
        desc_items = "; ".join(f"{n}: {m['description']}" for n, (m, _) in self.workflows.items())

        @tool("Workflow")
        async def workflow_tool(
            name: str,
            args: dict[str, Any] | None = None,
            resume_from_run_id: str | None = None,
        ) -> str:
            """Run a trusted registered multi-step workflow by name."""
            try:
                out = await engine.arun(name=name, args=args, resume_from_run_id=resume_from_run_id)
                return json.dumps(out, ensure_ascii=False, default=str)
            except WorkflowInputError as exc:
                return f"Error: {exc}"

        workflow_tool.description = f"Run a saved workflow. Available: {desc_items}"
        return workflow_tool
