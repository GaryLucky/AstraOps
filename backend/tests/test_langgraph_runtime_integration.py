"""End-to-end LangGraph integration tests for AstraRuntime across all 13 sub-engines."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sys
import threading

from langchain_core.messages import AIMessage, ToolMessage
import pytest

from backend.app.agent.config import AstraConfig
from backend.app.agent.graphs.workflow_graph import (
    ExecutionContext,
    WorkflowEngine,
    WorkflowInputError,
)
from backend.app.agent.host.runtime import AstraRuntime
from backend.app.infra.llm import ScriptedChatModel
from backend.app.infra.text import extract_message_text


def _tool_ai(name: str, args: dict[str, object], call_id: str = "call_1", text: str = "") -> AIMessage:
    return AIMessage(
        content=text,
        tool_calls=[{"id": call_id, "name": name, "args": args, "type": "tool_call"}],
        usage_metadata={"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
    )


async def test_subagent_calls_reuse_the_runtime_model_on_its_event_loop(tmp_path: Path) -> None:
    runtime_loop = asyncio.get_running_loop()

    class LoopBoundModel(ScriptedChatModel):
        def bind_tools(self, tools, **kwargs):
            return self

        async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
            assert asyncio.get_running_loop() is runtime_loop, "Model used from a different event loop"
            return self._generate(messages, stop=stop, **kwargs)

    worker = LoopBoundModel(responses=[
        _tool_ai("subagent", {"prompt": "Check the first item"}, "child-1"),
        AIMessage(content="First child result"),
        _tool_ai("subagent", {"prompt": "Check the second item"}, "child-2"),
        AIMessage(content="Second child result"),
        AIMessage(content="Both checks complete"),
    ])
    runtime = AstraRuntime(AstraConfig(workspace=tmp_path), worker_model=worker)
    try:
        outcome = await runtime.submit("Run two isolated checks")
        for _ in range(2):
            assert outcome.pending_interrupts[0]["value"]["tool"] == "subagent"
            outcome = await runtime.resume_interrupt(True)
        assert outcome.reply_text == "Both checks complete"
        state = await runtime.get_state_values()
        child_results = [m.content for m in state["messages"] if isinstance(m, ToolMessage) and m.name == "subagent"]
        assert child_results == ["First child result", "Second child result"]
        assert len(worker.calls) == 5
    finally:
        await runtime.aclose()


async def test_teammate_keeps_receiving_mail_and_checks_session_and_task_version(tmp_path: Path) -> None:
    runtime = AstraRuntime(AstraConfig(workspace=tmp_path), worker_model=ScriptedChatModel())
    task = runtime.tasks.create_task("Check a local document")
    runtime.team.model = ScriptedChatModel(responses=[
        AIMessage(content="Ready"),
        AIMessage(content="Follow-up received"),
        _tool_ai("submit_plan", {"plan_text": "Inspect once"}, "plan-1"),
        AIMessage(content="First plan submitted"),
        _tool_ai("submit_plan", {"plan_text": "Inspect the assigned document"}, "plan-2"),
        AIMessage(content="Updated plan submitted"),
        _tool_ai("complete_my_task", {"task_id": task.id}, "done"),
        AIMessage(content="Completed after approval"),
    ])
    mailbox = runtime.bus.mailbox
    ingress = runtime.bus.ingress
    send = next(tool for tool in runtime.team.build_lead_tools() if tool.name == "send_message")

    async def messages_until(text):
        consumed = []
        async with asyncio.timeout(3):
            while not any(text in event.content for event in consumed):
                await ingress.await_pending("web_a", timeout=0.1)
                leased = ingress.lease_pending("web_a")
                ingress.ack([event.id for event in leased])
                consumed.extend(leased)
        return consumed

    try:
        mailbox.send("lead", "reader", "Old message for a prior instance")
        with runtime.bus.events.session("web_a"):
            runtime.team.spawn_teammate("reader", "Get ready")
            await messages_until("Ready")
            await asyncio.sleep(0.55)
            assert runtime.team.list_teammates() == {"reader": "idle"}
            assert not runtime.team.has_active_workers("web_a")
            assert mailbox.peek("reader")
        with runtime.bus.events.session("web_b"):
            assert runtime.team.list_teammates() == {}
            assert send.invoke({"to_agent": "reader", "content": "Wrong session"}).startswith("Error:")
        with runtime.bus.events.session("web_a"):
            receipt = await asyncio.to_thread(send.invoke, {"to_agent": "reader", "content": "Late follow-up"})
            assert receipt == "Queued message for reader"
            assert not runtime.team.has_active_workers("web_b")
            await messages_until("Follow-up received")
            runtime.team.request_plan("reader")
            events = await messages_until("First plan submitted")
            request_id = next(e.metadata["metadata"]["request_id"] for e in events
                              if e.metadata["type"] == "plan_approval_request")
            runtime.tasks.claim_task(task.id, "reader")
            assert runtime.team.review_plan(request_id, True).startswith("Error:")
            runtime.team.request_plan("reader")
            events = await messages_until("Updated plan submitted")
            request_id = next(e.metadata["metadata"]["request_id"] for e in events
                              if e.metadata["type"] == "plan_approval_request")
        with runtime.bus.events.session("web_b"):
            assert runtime.team.review_plan(request_id, True).startswith("Error:")
        with runtime.bus.events.session("web_a"):
            assert runtime.team.review_plan(request_id, True).startswith("Plan approved")
            assert runtime.team.review_plan(request_id, True).startswith("Error:")
            await messages_until("Completed after approval")
            assert runtime.tasks.load_task(task.id).status == "completed"
            assert runtime.team.request_shutdown("reader").startswith("Queued shutdown")
            await messages_until("Shut down cleanly")
            assert runtime.team.list_teammates() == {"reader": "stopped"}
            assert send.invoke({"to_agent": "reader", "content": "Too late"}).startswith("Error:")
            runtime.team.spawn_teammate("idle_worker", "Wait for the service shutdown")
            await messages_until("[scripted default response]")
            assert runtime.team.has_live_workers("web_a")
    finally:
        await runtime.aclose()
    assert not runtime.team.has_live_workers("web_a")
    assert not any(task.get_name().startswith("teammate-") for task in asyncio.all_tasks())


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
        # In default `auto` permission mode, ordinary workspace writes execute autonomously!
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
        assert out.pending_interrupts[0]["value"]["tool"] == "connect_mcp"
        out = await runtime.resume_interrupt(True)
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


async def test_approval_intent_schema_injection_fallback_and_clean_execution(tmp_path: Path) -> None:
    captured_schemas: dict[str, dict[str, object]] = {}

    class SchemaInspectingModel(ScriptedChatModel):
        def bind_tools(self, tools, **kwargs):
            clone = super().bind_tools(tools, **kwargs)
            captured_schemas.clear()
            for item in clone.bound_tools:
                captured_schemas[item["name"]] = item["input_schema"]
            return clone

    worker = SchemaInspectingModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "tc_intent_1",
                        "name": "bash",
                        "args": {
                            "command": "echo intent_ok",
                            "intent": "打印验证标记以确认命令链路正常",
                        },
                        "type": "tool_call",
                    }
                ],
            ),
            AIMessage(content="First command succeeded."),
            AIMessage(
                content="需要先查看当前目录内容以核对重命名结果。",
                tool_calls=[
                    {
                        "id": "tc_intent_2",
                        "name": "bash",
                        "args": {"command": "echo fallback_ok"},
                        "type": "tool_call",
                    }
                ],
            ),
            AIMessage(content="Fallback intent command succeeded."),
        ]
    )
    runtime = AstraRuntime(
        AstraConfig(workspace=tmp_path),
        worker_model=worker,
        evaluator_model=ScriptedChatModel(),
        shell_approval="always",
    )
    runtime.policy.require_confirmation("subagent", "workflow")
    try:
        out1 = await runtime.submit("Run first check")
        # 1. Only approval-gated tools receive required `intent` in bound JSON schemas
        assert "intent" in captured_schemas["bash"]["properties"]
        assert "intent" in captured_schemas["bash"]["required"]
        assert "intent" in captured_schemas["subagent"]["properties"]
        assert "intent" in captured_schemas["Workflow"]["properties"]
        assert "intent" in captured_schemas["read_file"]["properties"]
        assert "intent" in captured_schemas["write_file"]["properties"]

        # 2. Interrupt surfaces `intent` cleanly and strips `intent` from `args`
        assert out1.status == "interrupted"
        intr1 = out1.pending_interrupts[0]["value"]
        assert intr1["intent"] == "打印验证标记以确认命令链路正常"
        assert intr1["args"] == {"command": "echo intent_ok"}

        # 3. Approving executes bash cleanly without unexpected `intent` kwarg errors
        res1 = await runtime.resume_interrupt(True)
        assert res1.status == "allow"
        assert "First command succeeded." in res1.reply_text

        # 4. When tool args omit `intent`, companion AIMessage.content acts as fallback
        out2 = await runtime.submit("Run second check")
        assert out2.status == "interrupted"
        intr2 = out2.pending_interrupts[0]["value"]
        assert intr2["intent"] == "需要先查看当前目录内容以核对重命名结果。"
        assert intr2["args"] == {"command": "echo fallback_ok"}
        res2 = await runtime.resume_interrupt(True)
        assert res2.status == "allow"
    finally:
        await runtime.aclose()
