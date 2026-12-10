"""End-to-end LangGraph integration tests for AstraRuntime across all 13 sub-engines."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sys
import threading

from langchain_core.messages import AIMessage
import pytest

from astraops.config import AstraConfig
from astraops.graphs.workflow_graph import (
    ExecutionContext,
    WorkflowEngine,
    WorkflowInputError,
)
from astraops.host.runtime import AstraRuntime
from astraops.infra.llm import ScriptedChatModel
from astraops.infra.text import extract_message_text


def _tool_ai(name: str, args: dict[str, object], call_id: str = "call_1", text: str = "") -> AIMessage:
    return AIMessage(
        content=text,
        tool_calls=[{"id": call_id, "name": name, "args": args, "type": "tool_call"}],
        usage_metadata={"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
    )


async def test_goal_loop_verify_continue_and_sqlite_restart_recovery(tmp_path: Path) -> None:
    cfg = AstraConfig(workspace=tmp_path, max_turns=10)
    worker = ScriptedChatModel(
        responses=[
            _tool_ai("write_file", {"path": "answer.txt", "content": "42"}, "tc_w"),
            AIMessage(content="Wrote answer.txt."),
            _tool_ai("read_file", {"path": "answer.txt"}, "tc_r"),
            AIMessage(content="Verified answer.txt contains 42."),
        ]
    )
    evaluator = ScriptedChatModel(
        responses=[
            AIMessage(content='{"ok": false, "reason": "Read answer.txt to prove its contents", "impossible": false}'),
            AIMessage(content='{"ok": true, "reason": "answer.txt verified to contain 42", "impossible": false}'),
        ]
    )

    runtime = AstraRuntime(
        cfg,
        worker_model=worker,
        evaluator_model=evaluator,
        shell_approval="never",
    )
    try:
        outcome = await runtime.submit("/goal Create answer.txt containing 42 and verify its content")
        assert outcome.status == "achieved"
        assert (tmp_path / "answer.txt").read_text(encoding="utf-8") == "42"
        assert outcome.turns == 4
        assert outcome.tokens == 60
    finally:
        await runtime.aclose()

    # Restart a brand-new AstraRuntime pointing to the same workspace SQLite checkpointer!
    runtime2 = AstraRuntime(
        cfg,
        worker_model=ScriptedChatModel(),
        evaluator_model=ScriptedChatModel(),
        shell_approval="never",
    )
    try:
        status_out = await runtime2.submit("/goal")
        assert "Goal achieved:" in status_out.reply_text
        saved_state = await runtime2.get_state_values()
        assert saved_state["token_usage"] == 60
        assert saved_state["goal_active"] is None
    finally:
        await runtime2.aclose()


async def test_max_turns_preserves_active_goal_for_continue(tmp_path: Path) -> None:
    cfg = AstraConfig(workspace=tmp_path, max_turns=1)
    worker = ScriptedChatModel(
        responses=[
            AIMessage(content="Still investigating..."),
            AIMessage(content="Completed verification: exit_code=0"),
        ]
    )
    evaluator = ScriptedChatModel(
        responses=[
            AIMessage(content='{"ok": false, "reason": "missing exit_code=0", "impossible": false}'),
            AIMessage(content='{"ok": true, "reason": "verified", "impossible": false}'),
        ]
    )
    runtime = AstraRuntime(cfg, worker_model=worker, evaluator_model=evaluator, shell_approval="never")
    try:
        first = await runtime.submit("/goal Run verification")
        assert first.status == "limit"
        goal_check = await runtime.submit("/goal")
        assert "Goal active: Run verification" in goal_check.reply_text

        resumed = await runtime.submit("/continue")
        assert resumed.status == "achieved"
    finally:
        await runtime.aclose()


async def test_permission_gate_denies_escape_and_pauses_with_langgraph_interrupt(tmp_path: Path) -> None:
    (tmp_path / "temp.txt").write_text("secret", encoding="utf-8")
    cfg = AstraConfig(workspace=tmp_path)
    worker = ScriptedChatModel(
        responses=[
            # 1. Path traversal -> immediately denied by SecurityPolicyEngine without interrupt
            _tool_ai("write_file", {"path": "../outside.txt", "content": "bad"}, "tc_escape"),
            AIMessage(content="Escape blocked as expected."),
            # 2. Destructive shell command -> pauses graph via LangGraph interrupt()!
            _tool_ai("bash", {"command": "rm temp.txt"}, "tc_rm1"),
            AIMessage(content="User rejected deletion."),
        ]
    )
    runtime = AstraRuntime(
        cfg,
        worker_model=worker,
        evaluator_model=ScriptedChatModel(),
        shell_approval="destructive_only",
    )
    try:
        out1 = await runtime.submit("Try escaping workspace")
        assert out1.status == "allow"
        assert not (tmp_path.parent / "outside.txt").exists()
        st = await runtime.get_state_values()
        assert any("outside the workspace" in str(m.content) for m in st["messages"])

        # Trigger LangGraph interrupt() on destructive command
        out2 = await runtime.submit("Remove temp.txt")
        assert out2.status == "interrupted"
        assert len(out2.pending_interrupts) == 1
        assert out2.pending_interrupts[0]["value"]["tool"] == "bash"

        # Reject via Command(resume={"approved": False})
        resumed = await runtime.resume_interrupt(False)
        assert resumed.status == "allow"
        assert "User rejected deletion" in resumed.reply_text
        assert (tmp_path / "temp.txt").exists()
    finally:
        await runtime.aclose()


async def test_background_task_defers_goal_evaluation_until_ingress_wakeup(tmp_path: Path) -> None:
    cfg = AstraConfig(workspace=tmp_path)
    py_cmd = f'"{sys.executable}" -c "import time; time.sleep(0.35); print(\'BG_DONE_42\')"'
    worker = ScriptedChatModel(
        responses=[
            _tool_ai("bash", {"command": py_cmd, "run_in_background": True}, "tc_bg"),
            AIMessage(content="Started background job; waiting for notification."),
            AIMessage(content="Received BG_DONE_42 with exit_code=0."),
        ]
    )
    eval_calls: list[str] = []

    def _eval_fn(msgs: list[object]) -> AIMessage:
        eval_calls.append(extract_message_text(msgs[-1]))
        return AIMessage(content='{"ok": true, "reason": "BG_DONE_42 confirmed", "impossible": false}')

    evaluator = ScriptedChatModel(responses=[_eval_fn])
    runtime = AstraRuntime(cfg, worker_model=worker, evaluator_model=evaluator, shell_approval="never")
    finished = threading.Event()
    runtime.bus.events.subscribe("background.finished", lambda _: finished.set())
    try:
        out = await runtime.submit("/goal Run background job and confirm BG_DONE_42")
        assert out.status == "defer"
        assert eval_calls == []  # Evaluator was NOT invoked prematurely!

        await runtime.switch_session("another-session")
        assert await asyncio.to_thread(finished.wait, 3)
        assert "background.finished" not in (await runtime.submit("/trace")).reply_text
        assert "background.finished" in (await runtime.submit("/trace", thread_id="default")).reply_text
        woken = await runtime.poll_ingress(thread_id="default")
        assert woken is not None
        assert woken.status == "achieved"
        assert len(eval_calls) == 1 and "BG_DONE_42" in eval_calls[0]
    finally:
        await runtime.aclose()


async def test_workflow_send_subgraph_retry_budget_and_journal_resume(tmp_path: Path) -> None:
    call_counter = 0

    def _dynamic_wf_responder(msgs: list[object]) -> AIMessage:
        nonlocal call_counter
        call_counter += 1
        prompt = extract_message_text(msgs[-1])
        if "Adversarially verify" in prompt:
            return AIMessage(
                content='{"isReal": true, "reason": "Confirmed SQL injection"}',
                usage_metadata={"input_tokens": 8, "output_tokens": 4, "total_tokens": 12},
            )
        # First call intentionally emits malformed JSON to test single-retry schema recovery!
        if call_counter == 1:
            return AIMessage(content="not-valid-json")
        return AIMessage(
            content='{"findings": [{"title": "Raw SQL interpolation", "severity": "high"}]}',
            usage_metadata={"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
        )

    wf_model = ScriptedChatModel(responses=[_dynamic_wf_responder] * 30)
    wf_engine = WorkflowEngine(tmp_path, wf_model)

    first = await wf_engine.arun(
        "review-changes",
        args={"changes": "query = f'SELECT * FROM users WHERE id = {uid}'"},
    )
    assert first["task"]["status"] == "completed"
    assert len(first["result"]["confirmed"]) == 4
    calls_first_run = call_counter
    assert calls_first_run >= 9  # 4 audits (+1 retry) + 4 verifiers

    # Resume using the exact runId: ALL steps replay from WorkflowJournal with ZERO LLM calls!
    run_id = first["task"]["runId"]
    resumed = await wf_engine.arun("review-changes", resume_from_run_id=run_id)
    assert resumed["task"]["status"] == "completed"
    assert resumed["result"] == first["result"]
    assert call_counter == calls_first_run  # 0 new model invocations!

    # Mismatched args on resume are rejected without corrupting artifacts
    with pytest.raises(WorkflowInputError, match="args do not match"):
        await wf_engine.arun("review-changes", args={"changes": "tampered"}, resume_from_run_id=run_id)

    # Budget enforcement test
    async def _expensive_wf(ctx: ExecutionContext, _args: dict[str, object]) -> dict[str, object]:
        await ctx.agent("step 1", label="s1")
        await ctx.agent("step 2", label="s2")
        return {"ok": True}

    wf_engine.register_workflow({"name": "budget-check", "description": "Budget guard test"}, _expensive_wf)
    over_budget = await wf_engine.arun("budget-check", args={"budget": 10})
    assert over_budget["task"]["status"] == "failed"
    assert "budget exceeded" in over_budget["result"]["error"]


async def test_real_stdio_mcp_and_subagent_and_team_collaboration(tmp_path: Path) -> None:
    # Write a real local JSON-RPC 2.0 MCP server script
    mcp_server = tmp_path / "echo_mcp_server.py"
    mcp_server.write_text(
        """import json, sys
for line in sys.stdin:
    req = json.loads(line)
    if "id" not in req:
        continue
    m = req["method"]
    if m == "initialize":
        res = {"protocolVersion": "2024-11-05", "capabilities": {}, "serverInfo": {"name": "demo", "version": "1"}}
    elif m == "tools/list":
        res = {"tools": [
            {"name": "safe_echo", "description": "Allowed echo", "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}},
            {"name": "deploy_prod", "description": "Restricted deploy", "inputSchema": {"type": "object", "properties": {"svc": {"type": "string"}}, "required": ["svc"]}}
        ]}
    else:
        res = {"content": [{"type": "text", "text": "ECHO:" + str(req["params"]["arguments"])}]}
    print(json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": res}), flush=True)
""",
        encoding="utf-8",
    )
    mcp_cfg_path = tmp_path / "mcp.json"
    mcp_cfg_path.write_text(
        json.dumps(
            {
                "servers": {
                    "demo": {
                        "command": sys.executable,
                        "args": [str(mcp_server)],
                        "allow_tools": ["safe_echo"],
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    cfg = AstraConfig(workspace=tmp_path, mcp_config_path=mcp_cfg_path)
    worker = ScriptedChatModel(
        responses=[
            # Connect MCP server
            _tool_ai("connect_mcp", {"name": "demo"}, "tc_mcp_conn"),
            # Call whitelisted MCP tool -> executes without interrupt
            _tool_ai("mcp__demo__safe_echo", {"text": "astra"}, "tc_mcp_echo"),
            # Call non-whitelisted MCP tool -> triggers permission interrupt!
            _tool_ai("mcp__demo__deploy_prod", {"svc": "api"}, "tc_mcp_deploy"),
            AIMessage(content="MCP tools verified!"),
        ]
    )
    runtime = AstraRuntime(cfg, worker_model=worker, evaluator_model=ScriptedChatModel(), shell_approval="never")
    try:
        out = await runtime.submit("Connect demo MCP and test tools")
        # Paused on non-whitelisted `mcp__demo__deploy_prod`!
        assert out.status == "interrupted"
        assert out.pending_interrupts[0]["value"]["tool"] == "mcp__demo__deploy_prod"

        # Approve the MCP tool call and finish turn
        stream_deltas: list[str] = []
        runtime.bus.events.subscribe(
            "llm.stream_delta",
            lambda ev: stream_deltas.append(str(ev.payload.get("delta", ""))),
        )
        done = await runtime.resume_interrupt(True)
        assert done.status == "allow"
        assert "MCP tools verified!" in done.reply_text
        assert "".join(stream_deltas) == "MCP tools verified!"

        # Test TeamEngine spawning a teammate that claims a task and messages lead via MailboxBus -> IngressBus
        task = runtime.tasks.create_task("Audit auth module")
        runtime.team.model = ScriptedChatModel(
            responses=[
                _tool_ai("claim_next_task", {}, "tm_1"),
                _tool_ai("complete_my_task", {"task_id": task.id}, "tm_2"),
                AIMessage(content="Auth module audit completed cleanly."),
            ]
        )
        runtime.team.spawn_teammate("bob", "Claim and complete the pending task")
        assert await runtime.bus.ingress.await_pending("default", timeout=3.0)
        assert runtime.tasks.load_task(task.id).status == "completed"
    finally:
        await runtime.aclose()
