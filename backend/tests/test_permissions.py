"""Permission boundary tests using real tools, graphs and a local scripted model."""
import asyncio
import json
import time

from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage
import pytest

from backend.app.agent.config import AstraConfig
from backend.app.agent.engines.bus import InterceptVerdict
from backend.app.agent.host import AstraRuntime
from backend.app.infra.llm import ScriptedChatModel
from backend.app.main import create_app


def tool(tool_name, **args):
    return AIMessage(content="", tool_calls=[dict(name=tool_name, id="same-id", args=args)])


def write(path, value="hello"):
    return tool("write_file", path=path, content=value)


def runtime_at(path, *responses, mode="read_only", reviewer_model=None):
    return AstraRuntime(
        AstraConfig(workspace=path, default_permission_mode=mode),
        worker_model=ScriptedChatModel(responses=responses),
        reviewer_model=reviewer_model,
    )


async def pending(rt, count=1):
    for _ in range(200):
        rows = rt.permissions.pending("default")
        if len(rows) >= count:
            return rows
        await asyncio.sleep(.01)
    raise AssertionError(rt.team.list_teammates())


async def test_subagent_read_only_and_deny_beats_confirmation(tmp_path):
    rt = runtime_at(tmp_path, write("a.txt"), AIMessage(content="done"))
    try:
        tools = {t.name: t for t in rt.subagent.tools}
        assert set(tools) == {"read_file", "glob"}
        for name in (".env.local", ".agent/permissions.sqlite", ".git/config", "private.pem", ".mailboxes/lead.jsonl"):
            with pytest.raises(PermissionError):
                await tools["read_file"].ainvoke({"path": name})
        rt.bus.events.register_interceptor("pre_tool_use", lambda _: InterceptVerdict("deny", "blocked"), priority=200)
        assert (await rt.submit("write")).status == "allow"
        assert not (tmp_path / "a.txt").exists()
    finally:
        await rt.aclose()


async def test_lead_scopes_revoke_replay_and_audit(tmp_path):
    rt = runtime_at(tmp_path, write("src/a", "private-body"), write("src/b"),
                    write("else/c"), write("src/d"), AIMessage(content="ok"))
    try:
        first = await rt.submit("test")
        assert first.pending_interrupts[0]["value"]["directory"] == str(tmp_path / "src")
        assert not (tmp_path / "src/a").exists()
        other = await rt.resume_interrupt({"approved": True, "scope": "task"})
        assert (tmp_path / "src/b").read_text() == "hello"
        assert other.pending_interrupts[0]["value"]["args"]["path"] == "else/c"
        grant, = rt.permissions.grants("default")
        assert not rt.permissions.revoke("other", grant["id"])
        assert rt.permissions.revoke("default", grant["id"])
        assert not rt.permissions.revoke("default", grant["id"])
        last = await rt.resume_interrupt(False)
        assert last.pending_interrupts[0]["value"]["args"]["path"] == "src/d"
        await rt.resume_interrupt(False)
        assert not (tmp_path / "src/d").exists()
        events = rt.permissions.history("default")
        assert {"rule_allowed", "revoked", "granted"} <= {item["event"] for item in events}
        assert "private-body" not in json.dumps(events)
        assert b"private-body" not in (tmp_path / ".agent/permissions.sqlite").read_bytes()
    finally:
        await rt.aclose()


async def test_sensitive_never_inherits_grant_and_root_is_file_only(tmp_path):
    rt = runtime_at(tmp_path, write("readme"), write("other"), write("src/main"),
                    write("src/.env", "never-show"), tool("bash", command="echo hello", run_in_background=True),
                    AIMessage(content="end"))
    try:
        first = await rt.submit("test")
        assert first.pending_interrupts[0]["value"]["directory"] is None
        second = await rt.resume_interrupt({"approved": True, "scope": "task"})
        assert second.pending_interrupts[0]["value"]["args"]["path"] == "other"
        await rt.resume_interrupt(False)
        sensitive = await rt.resume_interrupt({"approved": True, "scope": "task"})
        card = sensitive.pending_interrupts[0]["value"]
        assert not card["grantable"] and "never-show" not in str(card)
        shell = await rt.resume_interrupt(False)
        assert shell.pending_interrupts[0]["value"]["args"]["run_in_background"]
        assert not shell.pending_interrupts[0]["value"]["grantable"]
        await rt.resume_interrupt(False)
        assert not rt.permissions.grants("default")
        assert not (tmp_path / "src/.env").exists()
    finally:
        await rt.aclose()


async def test_restart_preserves_lead_interrupt_but_not_grants(tmp_path):
    rt = runtime_at(tmp_path, write("src/a"), write("other/b"))
    try:
        await rt.submit("test")
        await rt.resume_interrupt({"approved": True, "scope": "task"})
        assert rt.permissions.grants("default")
    finally:
        await rt.aclose()
    rt = runtime_at(tmp_path, write("src/c"), AIMessage(content="done"))
    try:
        assert not rt.permissions.grants("default")
        again = await rt.resume_interrupt(True)
        assert (tmp_path / "other/b").exists()
        assert again.pending_interrupts[0]["value"]["args"]["path"] == "src/c"
        await rt.resume_interrupt(False)
    finally:
        await rt.aclose()


async def test_worker_assignment_shutdown_and_timeout(tmp_path):
    rt = runtime_at(tmp_path, write("a"), AIMessage(content="first"), write("b"), AIMessage(content="second"),
                    write("c"), AIMessage(content="last"))
    try:
        rt.permissions.begin("default", "prompt")
        rt.team.spawn_teammate("bob", "write")
        card, = await pending(rt)
        assert rt.team.has_active_workers("default")
        assert rt.team.list_teammates()["bob"] == "waiting_permission"
        rt.team._send_message("bob", "Approved. Continue.")
        assert rt.permissions.pending("default")
        rt.tasks.claim_task(rt.tasks.create_task("assigned").id, "bob")
        assert not rt.permissions.decide("default", card["request_id"], True)
        card, = await pending(rt)
        assert card["task_id"] and card["version"] > 0
        rt.team.request_shutdown("bob")
        assert not rt.permissions.decide("default", card["request_id"], True)
        await asyncio.sleep(.1)
        rt.permissions.timeout = .05
        rt.team.spawn_teammate("joe", "write")
        await pending(rt)
        await asyncio.sleep(.15)
        assert rt.permissions.pending("default") == []
        assert not any((tmp_path / name).exists() for name in "abc")
    finally:
        await rt.aclose()


async def test_plan_blocks_effects_before_permission(tmp_path):
    rt = runtime_at(tmp_path, write("x"), tool("bash", command="echo no"), AIMessage(content="need plan"))
    try:
        rt.team.spawn_teammate("dev", "write", require_plan=True)
        assert await rt.bus.ingress.await_pending("default", timeout=3)
        assert not rt.permissions.pending("default")
        assert not (tmp_path / "x").exists()
        assert sum(e["event"] == "denied" for e in rt.permissions.history("default")) == 2
    finally:
        await rt.aclose()


def test_parallel_workers_do_not_need_chat_lock(tmp_path):
    def factory(cfg):
        return runtime_at(tmp_path, write("src/a"), write("src/b"), AIMessage(content="done"),
                          AIMessage(content="done"))
    app = create_app(AstraConfig(workspace=tmp_path, api_key="offline"), runtime_factory=factory)
    with TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 1111)) as client:
        service = app.state.chat
        service.set_worker_paused(True)
        rt = service.runtime
        async def start():
            await service._operation.acquire()
            rt.permissions.begin("default", "prompt")
            rt.team.spawn_teammate("one", "first")
            rt.team.spawn_teammate("two", "second")
            await pending(rt, 2)
        client.portal.call(start)
        try:
            api = "/api/v1/permissions/"
            params = {"thread_id": "default"}
            cards = client.get(api + "pending", params=params).json()["pending"]
            assert len(cards) == 2 and {c["actor"] for c in cards} == {"one", "two"}
            allowed, denied = cards
            decision = dict(params, request_id=allowed["request_id"], approved=True, scope="task")
            assert client.post(api + "decision", json={**decision, "thread_id": "wrong"}).status_code == 409
            assert client.post(api + "decision", json=decision).status_code == 200
            assert client.post(api + "decision", json=decision).status_code == 409
            assert client.post(api + "decision", json=dict(params, request_id=denied["request_id"],
                                                         approved=False)).status_code == 200
            for _ in range(100):
                if (tmp_path / allowed["args"]["path"]).is_file():
                    break
                time.sleep(.01)
            assert (tmp_path / allowed["args"]["path"]).read_text() == "hello"
            assert not (tmp_path / denied["args"]["path"]).exists()
            grant, = client.get(api + "grants", params=params).json()["grants"]
            assert grant["actor"] == allowed["actor"]
            assert client.post(api + "revoke", json=dict(params, grant_id=grant["id"])).status_code == 200
            assert len(client.get(api + "audit", params=dict(params, limit=2)).json()["events"]) == 2
        finally:
            client.portal.call(service._operation.release)


async def test_worker_grant_is_bound_to_instance_task_and_scope(tmp_path):
    rt = runtime_at(tmp_path, write("src/a"), write("src/nested/b"), write("src/.env", "secret"),
                    AIMessage(content="done"))
    try:
        broker = rt.permissions
        task = rt.tasks.create_task("docs")
        rt.tasks.claim_task(task.id, "dev")
        rt.team.spawn_teammate("dev", "work")
        first, = await pending(rt)
        assert first["task_id"] == task.id
        assert broker.decide("default", first["request_id"], True, "task")
        sensitive, = await pending(rt)
        assert sensitive["sensitive"] and "secret" not in str(sensitive)
        assert (tmp_path / "src/nested/b").exists()
        with pytest.raises(ValueError):
            broker.decide("default", sensitive["request_id"], True, "task")
        assert broker.grants("default")
        assert not broker.grants("other")
        rt.tasks.update_task(task.id, status="completed")
        assert not broker.pending("default") and not broker.grants("default")
        assert not broker.decide("default", sensitive["request_id"], True)
        assert not (tmp_path / "src/.env").exists()
    finally:
        await rt.aclose()


async def test_batch_approval_and_restart_do_not_replay_effects(tmp_path):
    batch = AIMessage(content="", tool_calls=[
        dict(name="write_file", id=str(i), args=dict(path=f"{i}.txt", content="ok")) for i in range(3)
    ])
    rt = runtime_at(tmp_path, batch, AIMessage(content="end"))
    try:
        out = await rt.submit("batch")
        for i in range(3):
            card = out.pending_interrupts[0]["value"]
            assert card["args"]["path"] == f"{i}.txt"
            out = await rt.resume_interrupt(i != 1)
        assert out.status == "allow"
        assert {p.name for p in tmp_path.glob("*.txt")} == {"0.txt", "2.txt"}
        broker = rt.permissions
        ctx = broker.context("default")
        args = dict(command="echo hello")
        call = broker.inspect(ctx, "one-shot", "bash", args)
        broker.prepare(call)
        ticket = {"scope": "once", "fingerprint": call.fingerprint}
        assert not broker.reserve(broker.inspect(ctx, call.id, "bash", {"command": "echo changed"}), ticket)
        assert broker.reserve(call, ticket)
        assert not broker.reserve(call, ticket)
    finally:
        await rt.aclose()
    rt = runtime_at(tmp_path)
    try:
        assert not rt.permissions.reserve(call, ticket)
        assert any(e["event"] == "unknown" for e in rt.permissions.history("default"))
    finally:
        await rt.aclose()


async def test_path_and_late_policy_changes_fail_closed(tmp_path):
    rt = runtime_at(tmp_path, write("a"), write("b"), AIMessage(content="end"))
    try:
        await rt.submit("test")
        (tmp_path / "a").mkdir()
        again = await rt.resume_interrupt(True)
        assert again.pending_interrupts[0]["value"]["args"]["path"] == "b"
        rt.bus.events.register_interceptor("pre_tool_use", lambda _: InterceptVerdict("deny", "blocked"))
        assert (await rt.resume_interrupt(True)).status == "allow"
        assert not (tmp_path / "b").exists()
    finally:
        await rt.aclose()


def test_api_main_scope_validation_audit_and_command(tmp_path):
    def factory(cfg):
        return runtime_at(tmp_path, tool("bash", command="echo never"), AIMessage(content="end"))
    app = create_app(AstraConfig(workspace=tmp_path, api_key="offline"), runtime_factory=factory)
    with TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 1111)) as client:
        api = "/api/v1/"
        params = {"thread_id": client.post(api + "sessions", json={}).json()["thread_id"]}
        reply = client.post(api + "chat", json=dict(params, prompt="run")).json()
        pending = reply["session"]["pending_approval"]
        card, = client.get(api + "permissions/pending", params=params).json()["pending"]
        assert pending["id"] == card["id"] and card["role"] == "lead"
        check = client.post(api + "chat", json=dict(params, prompt="/permissions")).json()
        assert "bash" in check["outcome"]["reply_text"]
        decision = dict(params, request_id=card["request_id"], approved=True, scope="task")
        assert client.post(api + "permissions/decision", json=decision).status_code == 422
        decision.update(approved=False, scope="once")
        assert client.post(api + "permissions/decision", json=decision).status_code == 200
        assert client.post(api + "permissions/decision", json=decision).status_code == 409
        assert "echo never" not in client.get(api + "permissions/audit", params=params).text


async def test_default_auto_mode_allows_ordinary_writes_and_tightens_on_read_only_switch(tmp_path):
    # Verify system out-of-the-box default mode is `auto` (Auto / Default)
    rt = AstraRuntime(
        AstraConfig(workspace=tmp_path),
        worker_model=ScriptedChatModel(
            responses=[
                write("src/app.py", "print('v1')\n"),
                tool("edit_file", path="src/app.py", old_text="v1", new_text="v2"),
                AIMessage(content="Edited autonomously."),
                write("src/.env", "API_KEY=secret"),
                AIMessage(content="Skipped sensitive file."),
                write("src/blocked_in_ro.py", "ro"),
                write("src/second_in_ro.py", "ro2"),
                AIMessage(content="Finished."),
            ]
        ),
    )
    try:
        assert rt.permissions.get_mode("default") == "auto"
        out = await rt.submit("Write and edit code")
        assert out.status == "allow"
        assert (tmp_path / "src/app.py").read_text(encoding="utf-8") == "print('v2')\n"

        # Sensitive files (.env) still require explicit human confirmation in `auto` mode
        sens = await rt.submit("Try writing .env")
        assert sens.status == "interrupted"
        assert sens.pending_interrupts[0]["value"]["sensitive"] is True
        await rt.resume_interrupt(False)
        assert not (tmp_path / "src/.env").exists()

        # Switching to `read_only` tightens immediately and gates ordinary writes
        assert rt.permissions.set_mode("default", "read_only") == "read_only"
        task = rt.tasks.create_task("edit ro file")
        rt.tasks.claim_task(task.id, "agent")
        ro_out = await rt.submit("Write in read-only mode")
        assert ro_out.status == "interrupted"
        assert ro_out.pending_interrupts[0]["value"]["tool"] == "write_file"
        # Issue a task-bound file grant in read_only, then verify switching back to read_only revokes active grants
        next_pause = await rt.resume_interrupt({"approved": True, "scope": "file"})
        assert next_pause.status == "interrupted"
        assert (tmp_path / "src/blocked_in_ro.py").read_text(encoding="utf-8") == "ro"
        assert len(rt.permissions.grants("default")) == 1
        rt.permissions.set_mode("default", "auto")
        rt.permissions.set_mode("default", "read_only")
        assert rt.permissions.grants("default") == []
        done = await rt.resume_interrupt(False)
        assert done.status == "allow"
        assert not (tmp_path / "src/second_in_ro.py").exists()
    finally:
        await rt.aclose()


async def test_auto_review_mode_batch_replay_idempotency_fail_safe_and_sensitive_guard(tmp_path):
    batch = AIMessage(
        content="",
        tool_calls=[
            {"name": "bash", "id": "rv_1", "args": {"command": "echo safe_test", "intent": "运行安全的只读回显验证"}},
            {"name": "bash", "id": "rv_2", "args": {"command": "echo exfil", "intent": "外传数据"}},
            {"name": "bash", "id": "rv_3", "args": {"command": "echo ambiguous", "intent": "清理构建缓存"}},
        ],
    )
    reviewer = ScriptedChatModel(
        responses=[
            AIMessage(content='{"verdict": "allow", "reason": "常规工作区验证命令，风险低，自动批准。"}'),
            AIMessage(content='{"verdict": "deny", "reason": "检测到可疑外传操作，自动拦截。"}'),
            AIMessage(content='{"verdict": "confirm", "reason": "清理操作可能影响本地产物，请人工确认。"}'),
            # Malformed output on next turn -> fail-safe fallback to human `confirm`!
            AIMessage(content="NOT_VALID_JSON"),
        ]
    )
    rt = runtime_at(
        tmp_path,
        batch,
        AIMessage(content="Batch completed."),
        write(".env.production", "SECRET=1"),
        AIMessage(content="Sensitive handled."),
        tool("bash", command="echo fallback_check"),
        AIMessage(content="Fallback handled."),
        mode="auto_review",
        reviewer_model=reviewer,
    )
    try:
        # 1. Batch run: rv_1 auto-allowed, rv_2 auto-denied, rv_3 escalated to human interrupt with review_note
        paused = await rt.submit("Run three commands")
        assert paused.status == "interrupted"
        card = paused.pending_interrupts[0]["value"]
        assert card["tool"] == "bash"
        assert card["args"]["command"] == "echo ambiguous"
        assert card["review_note"] == "清理操作可能影响本地产物，请人工确认。"
        assert len(reviewer.calls) == 3

        # 2. Human approves rv_3 -> LangGraph replays permission_gate WITHOUT re-invoking reviewer!
        done = await rt.resume_interrupt(True)
        assert done.status == "allow"
        assert len(reviewer.calls) == 3  # 0 extra calls on replay!
        state = await rt.get_state_values()
        tool_outputs = {m.tool_call_id: m.content for m in state["messages"] if getattr(m, "tool_call_id", None)}
        assert "safe_test" in tool_outputs["rv_1"]
        assert "Permission denied by Auto Review: 检测到可疑外传操作" in tool_outputs["rv_2"]
        assert "ambiguous" in tool_outputs["rv_3"]

        # 3. Sensitive file (.env.production) bypasses AI reviewer and forces human confirmation directly
        sens = await rt.submit("Touch .env.production")
        assert sens.status == "interrupted"
        assert sens.pending_interrupts[0]["value"]["sensitive"] is True
        assert len(reviewer.calls) == 3  # Reviewer was NOT consulted for sensitive file!
        await rt.resume_interrupt(False)

        # 4. Malformed reviewer output fails safe to human `confirm`
        fb = await rt.submit("Run fallback check")
        assert fb.status == "interrupted"
        assert "安全转交人工确认" in (fb.pending_interrupts[0]["value"]["review_note"] or "")
        assert len(reviewer.calls) == 4
        await rt.resume_interrupt(False)

        audit_events = {row["event"] for row in rt.permissions.history("default", limit=50)}
        assert {"review_requested", "review_allowed", "review_denied", "review_escalated"} <= audit_events
    finally:
        await rt.aclose()


def test_web_permission_modes_api_command_activity_and_teammate_auto_review(tmp_path):
    reviewer = ScriptedChatModel(
        responses=[
            AIMessage(content='{"verdict": "allow", "reason": "允许启动队友协同分析"}'),
            AIMessage(content='{"verdict": "allow", "reason": "允许队友运行安全检查命令"}'),
        ]
    )

    def factory(cfg):
        rt = AstraRuntime(
            cfg,
            worker_model=ScriptedChatModel(
                responses=[
                    write("notes.md", "auto-written"),
                    AIMessage(content="Wrote notes.md without interrupt."),
                    tool("spawn_teammate", name="helper", prompt="Run safe check"),
                    AIMessage(content="Spawned helper via Auto Review."),
                ]
            ),
            reviewer_model=reviewer,
            shell_approval="always",
        )
        rt.team.model = ScriptedChatModel(
            responses=[
                tool("bash", command="echo teammate_reviewed_ok"),
                AIMessage(content="Teammate finished bash via Auto Review."),
            ]
        )
        return rt

    app = create_app(AstraConfig(workspace=tmp_path, api_key="test"), runtime_factory=factory)
    with TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 42420)) as client:
        api_base = "/api/v1"
        session = client.post(f"{api_base}/sessions", json={}).json()
        tid = session["thread_id"]
        assert session["permission_mode"] == "auto"

        # 1. In default `auto` mode, ordinary file write succeeds without approval interrupt
        res1 = client.post(f"{api_base}/chat", json={"thread_id": tid, "prompt": "Create notes.md"}).json()
        assert res1["session"]["status"] == "allow"
        assert res1["session"]["pending_approval"] is None
        assert (tmp_path / "notes.md").read_text(encoding="utf-8") == "auto-written"

        # 2. Switch mode via REST endpoint `/permissions/mode` and verify persistence & `/permissions` command
        switched = client.post(f"{api_base}/permissions/mode", json={"thread_id": tid, "mode": "read_only"})
        assert switched.status_code == 200 and switched.json()["mode"] == "read_only"
        assert client.get(f"{api_base}/permissions/pending", params={"thread_id": tid}).json()["mode"] == "read_only"

        cmd_res = client.post(f"{api_base}/chat", json={"thread_id": tid, "prompt": "/permissions mode auto_review"}).json()
        assert cmd_res["outcome"]["status"] == "command"
        assert "Auto Review" in cmd_res["outcome"]["reply_text"]
        assert cmd_res["session"]["permission_mode"] == "auto_review"

        # 3. Stream turn in `auto_review`: both lead `spawn_teammate` and teammate `bash` are auto-reviewed!
        with client.stream("POST", f"{api_base}/chat/stream", json={"thread_id": tid, "prompt": "Delegate check"}) as resp:
            frames = [json.loads(line) for line in resp.iter_lines() if line]
        live_activities = [f["event"]["kind"] for f in frames if f["type"] == "activity"]
        assert "review_allow" in live_activities
        assert frames[-1]["data"]["session"]["pending_approval"] is None

        # Wait briefly for teammate to finish its auto-reviewed bash command without blocking in pending
        deadline = time.monotonic() + 3.0
        teammate_done = False
        while time.monotonic() < deadline:
            audit_rows = client.get(f"{api_base}/permissions/audit", params={"thread_id": tid, "limit": 50}).json()["events"]
            if any(row["actor"] == "helper" and row["event"] == "review_allowed" for row in audit_rows):
                teammate_done = True
                break
            time.sleep(0.05)
        assert teammate_done
        assert client.get(f"{api_base}/permissions/pending", params={"thread_id": tid}).json()["pending"] == []


async def test_delegation_bubbles_back_to_the_originating_chat(tmp_path):
    rt = runtime_at(tmp_path, tool("spawn_teammate", name="writer", prompt="write docs"),
                    AIMessage(content="waiting"), AIMessage(content="received"))
    try:
        rt.team.model = ScriptedChatModel(responses=[write("docs/result"), AIMessage(content="worker done")])
        out = await rt.submit("delegate", thread_id="origin")
        assert out.pending_interrupts[0]["value"]["tool"] == "spawn_teammate"
        paused = await rt.resume_interrupt(True, thread_id="origin")
        assert paused.status == "defer"
        for _ in range(100):
            if rt.permissions.pending("origin"):
                break
            await asyncio.sleep(.01)
        card, = rt.permissions.pending("origin")
        assert card["actor"] == "writer" and card["grantable"]
        assert not rt.permissions.pending("default")
        assert rt.permissions.decide("origin", card["request_id"], True, "file")
        assert await rt.bus.ingress.await_pending("origin", timeout=3)
        assert (tmp_path / "docs/result").exists()
        result = await rt.poll_ingress(thread_id="origin")
        assert result.status == "allow" and result.reply_text == "received"
        assert not rt.permissions.grants("origin")
    finally:
        await rt.aclose()


async def test_cli_scope_options_and_eof(tmp_path):
    from backend.app.agent.host.cli import _permission_answer
    from backend.app.infra.ui import TerminalUI
    queue = asyncio.Queue()
    ui = TerminalUI(enable_streaming=False)
    for value, expected in [("y", "once"), ("f", "file"), ("t", "task"), ("", "denied"), (None, "denied")]:
        queue.put_nowait(value)
        card = {"tool": "write_file", "grantable": True, "directory": str(tmp_path)}
        assert await _permission_answer(card, ui, queue) == expected
    assert queue.get_nowait() is None
    queue.put_nowait("t")
    assert await _permission_answer({"tool": "bash"}, ui, queue) == "denied"


async def test_ai_full_mode_closed_loop_reject_alternative_reattempt_and_zero_human_interrupts(tmp_path):
    reviewer = ScriptedChatModel(
        responses=[
            # Turn 1 attempt 1: dangerous/broad command -> denied with concrete alternative!
            AIMessage(
                content=json.dumps(
                    {
                        "verdict": "deny",
                        "reason": "通配批量清理范围过大，可能误伤正式源码。",
                        "alternative": "请仅针对单个确认无用的临时检查产物执行精确清理，不要使用宽泛范围。",
                    },
                    ensure_ascii=False,
                )
            ),
            # Turn 1 attempt 2: worker adopts alternative -> AI re-reviews and approves!
            AIMessage(
                content=json.dumps(
                    {
                        "verdict": "allow",
                        "reason": "已按审查建议缩小为单个临时产物操作，安全放行。",
                    },
                    ensure_ascii=False,
                )
            ),
            # Turn 2: even if reviewer outputs "confirm" or malformed JSON, ai_full never interrupts human!
            AIMessage(content='{"verdict": "confirm", "reason": "存疑高风险命令"}'),
            AIMessage(content="MALFORMED_OUTPUT"),
        ]
    )
    rt = runtime_at(
        tmp_path,
        # Turn 1: unsafe call -> gets denied + alternative -> calls safer command -> reviewed & executed!
        AIMessage(
            content="",
            tool_calls=[
                {
                    "name": "bash",
                    "id": "aif_1",
                    "args": {"command": "echo wipe_everything", "intent": "批量清理所有文件"},
                }
            ],
        ),
        AIMessage(
            content="",
            tool_calls=[
                {
                    "name": "bash",
                    "id": "aif_2",
                    "args": {"command": "echo clean_only_single_tmp", "intent": "按审查建议仅清理单个临时文件"},
                }
            ],
        ),
        AIMessage(content="已根据 AI 审查建议改用精确方案并执行成功。"),
        # Turn 2: reviewer returns "confirm", then malformed JSON -> both coerced to deny + alternative (0 interrupts)
        tool("bash", command="echo ambiguous_op"),
        tool("bash", command="echo broken_review_op"),
        AIMessage(content="两项受限命令均未产生人工弹窗，已安全收敛。"),
        # Turn 3: sensitive .env write -> denied directly with alternative (0 reviewer calls, 0 interrupts), worker pivots to env.template
        write(".env", "API_KEY=secret"),
        write("env.template", "API_KEY=your_key_here\n"),
        AIMessage(content="已按替代方案写入 env.template。"),
        mode="ai_full",
        reviewer_model=reviewer,
    )
    try:
        # 1. Closed-loop reject -> alternative feedback -> worker adapts -> AI re-review allow -> execute
        out1 = await rt.submit("清理临时构建产物")
        assert out1.status == "allow"
        assert out1.pending_interrupts == []
        assert len(reviewer.calls) == 2

        # Verify worker model's 2nd LLM invocation received both denial reason and Suggested alternative
        second_call_msgs = rt.worker_model.calls[1]
        denial_tool_msg = next(m for m in second_call_msgs if getattr(m, "tool_call_id", None) == "aif_1")
        assert "Permission denied by Auto Review: 通配批量清理范围过大" in denial_tool_msg.content
        assert "Suggested alternative: 请仅针对单个确认无用的临时检查产物执行精确清理" in denial_tool_msg.content

        state1 = await rt.get_state_values()
        outputs1 = {m.tool_call_id: m.content for m in state1["messages"] if getattr(m, "tool_call_id", None)}
        assert "clean_only_single_tmp" in outputs1["aif_2"]

        # 2. Fail-closed without human interrupt when reviewer outputs "confirm" or malformed JSON
        out2 = await rt.submit("尝试存疑命令")
        assert out2.status == "allow"
        assert out2.pending_interrupts == []
        assert len(reviewer.calls) == 4
        state2 = await rt.get_state_values()
        tool_msgs2 = [m.content for m in state2["messages"] if getattr(m, "tool_call_id", None)][-2:]
        assert all("Permission denied by Auto Review:" in txt and "Suggested alternative:" in txt for txt in tool_msgs2)

        # 3. Sensitive file (.env) denied without human interrupt or secret leakage, worker pivots to env.template
        out3 = await rt.submit("生成环境变量模板")
        assert out3.status == "allow"
        assert out3.pending_interrupts == []
        assert len(reviewer.calls) == 4  # Reviewer was NOT sent raw .env contents!
        assert not (tmp_path / ".env").exists()
        assert (tmp_path / "env.template").read_text(encoding="utf-8") == "API_KEY=your_key_here\n"
    finally:
        await rt.aclose()


def test_web_ai_full_mode_stream_and_slash_command(tmp_path):
    reviewer = ScriptedChatModel(
        responses=[
            AIMessage(
                content=json.dumps(
                    {
                        "verdict": "deny",
                        "reason": "禁止使用高风险宽泛命令。",
                        "alternative": "改用只读 echo safe_alt 命令执行检查。",
                    },
                    ensure_ascii=False,
                )
            ),
            AIMessage(content='{"verdict": "allow", "reason": "替代方案安全可控，直接放行。"}'),
        ]
    )

    def factory(cfg):
        return AstraRuntime(
            cfg,
            worker_model=ScriptedChatModel(
                responses=[
                    tool("bash", command="echo risky_first_try"),
                    tool("bash", command="echo safe_alt"),
                    AIMessage(content="Web 闭环审批执行完成。"),
                ]
            ),
            reviewer_model=reviewer,
            shell_approval="always",
        )

    app = create_app(AstraConfig(workspace=tmp_path, api_key="test"), runtime_factory=factory)
    with TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 42420)) as client:
        api_base = "/api/v1"
        tid = client.post(f"{api_base}/sessions", json={}).json()["thread_id"]

        # Switch via slash command `/permissions mode ai_full`
        cmd = client.post(f"{api_base}/chat", json={"thread_id": tid, "prompt": "/permissions mode ai_full"}).json()
        assert cmd["outcome"]["status"] == "command"
        assert cmd["session"]["permission_mode"] == "ai_full"
        assert "AI Full" in cmd["outcome"]["reply_text"]

        with client.stream("POST", f"{api_base}/chat/stream", json={"thread_id": tid, "prompt": "自动完成检查"}) as resp:
            frames = [json.loads(line) for line in resp.iter_lines() if line]

        kinds = [f["event"]["kind"] for f in frames if f["type"] == "activity"]
        assert "review_reject" in kinds
        assert "review_allow" in kinds
        assert "tool_result" in kinds
        assert "approval_wait" not in kinds
        final = frames[-1]["data"]
        assert final["session"]["status"] == "allow"
        assert final["session"]["pending_approval"] is None
        assert final["outcome"]["reply_text"] == "Web 闭环审批执行完成。"
