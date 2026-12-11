"""Exercise the real FastAPI and LangGraph boundary with offline scripted models."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import json
from threading import Event
import time

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, AIMessageChunk

from backend.app.agent.config import AstraConfig
from backend.app.agent.host import AstraRuntime
from backend.app.infra.llm import ScriptedChatModel
from backend.app.main import create_app

API = "/api/v1"


def client_for(config, *responses):
    def runtime(settings):
        return AstraRuntime(
            settings, worker_model=ScriptedChatModel(responses=responses), shell_approval="always",
        )

    return TestClient(
        create_app(config, runtime_factory=runtime),
        base_url="http://127.0.0.1",
        client=("127.0.0.1", 42420),
    )


def new_thread(client):
    response = client.post(f"{API}/sessions", json={})
    assert response.status_code == 201, response.text
    data = response.json()
    assert data["status"] == "idle" and data["messages"] == []
    return data["thread_id"]


def test_web_consumes_late_teammate_mail_after_an_allow_turn(tmp_path):
    settings = AstraConfig(workspace=tmp_path, api_key="test")
    with client_for(settings, AIMessage(content="Lead turn complete"), AIMessage(content="Late reply received")) as client:
        thread_id = new_thread(client)
        other_thread = new_thread(client)
        first = client.post(f"{API}/chat", json={"thread_id": thread_id, "prompt": "Check the status"})
        assert first.json()["session"]["status"] == "allow"
        assert not first.json()["session"]["team_sync"]

        service = client.app.state.chat
        client.portal.call(service.set_worker_paused, True)
        service.runtime.bus.mailbox.send(
            "checker", "lead", "Late update", metadata={"thread_id": thread_id, "worker_instance": "test-worker"},
        )
        route = f"{API}/sessions/detail"
        pending = client.get(route, params={"thread_id": thread_id}).json()
        assert pending["status"] == "allow" and pending["team_sync"]
        assert not client.get(route, params={"thread_id": other_thread}).json()["team_sync"]
        client.portal.call(service.set_worker_paused, False)

        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            response = client.get(route, params={"thread_id": thread_id})
            if response.status_code == 200:
                session = response.json()
                if session["messages"][-1]["content"] == "Late reply received":
                    break
            time.sleep(0.04)
        else:
            pytest.fail("Web worker did not consume the late teammate reply")

        assert not session["team_sync"]
        assert [msg["content"] for msg in session["messages"]] == [
            "Check the status", "Lead turn complete", "Late reply received",
        ]
        assert not service.runtime.bus.ingress.has_pending(thread_id, kinds={"team.message"})


def test_backend_serves_api_only_and_reports_missing_setup(tmp_path):
    with client_for(AstraConfig(workspace=tmp_path)) as client:
        assert client.get(f"{API}/health").json()["status"] == "setup_required"
        assert client.get(f"{API}/sessions").json()["code"] == "SETUP_REQUIRED"
        assert client.get("/").status_code == 404
        assert client.get("/assets/studio.js").status_code == 404
        assert client.get("/docs").status_code == 200
        paths = client.get("/openapi.json").json()["paths"]
        assert paths[f"{API}/chat/approval"]["post"]["responses"]["409"]
        assert "application/x-ndjson" in paths[f"{API}/chat/stream"]["post"]["responses"]["200"]["content"]
        assert not (tmp_path / ".agent").exists()


def test_sessions_persist_and_chat_returns_a_checkpoint(tmp_path):
    settings = AstraConfig(workspace=tmp_path, api_key="test")
    with client_for(settings, AIMessage(content="Model reply")) as client:
        first = new_thread(client)
        second = new_thread(client)
        response = client.post(f"{API}/chat", json={"thread_id": first, "prompt": "Hello AstraOps"})
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["outcome"]["reply_text"] == "Model reply"
        assert result["session"]["messages"] == [
            {"role": "user", "content": "Hello AstraOps"},
            {"role": "assistant", "content": "Model reply"},
        ]
        assert result["session"]["title"] == "Hello AstraOps"
        listed = client.get(f"{API}/sessions").json()["sessions"]
        assert [item["thread_id"] for item in listed] == [first, second]
        assert client.post(f"{API}/chat/poll", json={"thread_id": first}).json()["outcome"] is None
    with client_for(settings) as restarted:
        restored = restarted.get(f"{API}/sessions/detail", params={"thread_id": first}).json()
        assert restored["messages"] == result["session"]["messages"]
        assert restarted.get(f"{API}/sessions/detail", params={"thread_id": second}).json()["status"] == "idle"


def test_streamed_chunks_match_the_saved_reply(tmp_path):
    class ChunkedModel(ScriptedChatModel):
        def bind_tools(self, tools, **kwargs):
            return self

        async def astream(self, input, config=None, **kwargs):
            yield AIMessageChunk(content="## 进度\n")
            yield AIMessageChunk(content="**完成**")

    def runtime(settings):
        return AstraRuntime(settings, worker_model=ChunkedModel())

    app = create_app(AstraConfig(workspace=tmp_path, api_key="test"), runtime_factory=runtime)
    with TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 42420)) as client:
        thread_id = new_thread(client)
        payload = {"thread_id": thread_id, "prompt": "Show progress"}
        with client.stream("POST", f"{API}/chat/stream", json=payload) as response:
            assert response.status_code == 200
            assert response.headers["content-type"] == "application/x-ndjson"
            frames = [json.loads(line) for line in response.iter_lines() if line]
        assert [frame for frame in frames[:-1] if frame["type"] != "activity"] == [
            {"type": "start", "turn": 1},
            {"type": "delta", "text": "## 进度\n"},
            {"type": "delta", "text": "**完成**"},
        ]
        saved = client.get(f"{API}/sessions/detail", params={"thread_id": thread_id}).json()
        assert frames[-1]["type"] == "result"
        assert frames[-1]["data"]["session"] == saved
        live_kinds = [frame["event"]["kind"] for frame in frames if frame["type"] == "activity"]
        assert live_kinds == ["context", "model_start", "model_result", "turn_end"]
        assert frames[1]["event"]["kind"] == "model_start"
        assert saved["activity"][0]["message_index"] == 0
        assert [event["kind"] for event in saved["activity"][0]["events"]] == live_kinds
        assert saved["messages"] == [
            {"role": "user", "content": "Show progress"},
            {"role": "assistant", "content": "## 进度\n**完成**"},
        ]
        invalid = client.post(f"{API}/chat/stream", json={**payload, "prompt": "/unknown"})
        assert json.loads(invalid.content)["code"] == "INVALID_REQUEST"
        again = client.post(f"{API}/chat", json=payload).json()["session"]
        assert [turn["message_index"] for turn in again["activity"]] == [0, 2]
        other = new_thread(client)
        assert client.get(f"{API}/sessions/detail", params={"thread_id": other}).json()["activity"] == []


def test_web_approvals_keep_stale_decisions_from_reaching_next_tool(tmp_path):
    requests = AIMessage(content="", tool_calls=[
        {"name": "bash", "id": "one", "args": {"command": "echo first"}},
        {"name": "bash", "id": "two", "args": {"command": "echo second"}},
    ])
    settings = AstraConfig(workspace=tmp_path, api_key="test")
    with client_for(settings, requests) as client:
        thread_id = new_thread(client)
        chat = {"thread_id": thread_id, "prompt": "Run both tools"}
        result = client.post(f"{API}/chat", json=chat).json()
        first = result["session"]["pending_approval"]
        assert first["args"]["command"] == "echo first"
        assert result["session"]["activity"][0]["events"][-1]["kind"] == "approval_wait"
        assert client.post(f"{API}/chat", json=chat).json()["code"] == "APPROVAL_REQUIRED"
    with client_for(settings, AIMessage(content="Finished")) as restarted:
        decision = {"thread_id": thread_id, "interrupt_id": first["id"], "approved": False}
        resumed = restarted.post(f"{API}/chat/approval", json=decision).json()
        second = resumed["session"]["pending_approval"]
        assert second["id"] != first["id"]
        assert second["args"]["command"] == "echo second"
        assert restarted.post(f"{API}/chat/approval", json=decision).json()["code"] == "STALE_APPROVAL"
        decision.update(interrupt_id=second["id"], approved=True)
        response = restarted.post(f"{API}/chat/approval/stream", json=decision)
        events = [json.loads(line) for line in response.iter_lines() if line]
        assert {"type": "delta", "text": "Finished"} in events
        activity_frames = [frame["event"] for frame in events if frame["type"] == "activity"]
        assert [event["kind"] for event in activity_frames[:3]] == ["approval_allow", "tool_start", "tool_result"]
        assert "echo second" not in json.dumps(activity_frames)
        assert events[-1]["type"] == "result"
        done = events[-1]["data"]
        assert done["outcome"]["reply_text"] == "Finished"
        assert done["session"]["pending_approval"] is None
        assert [turn["message_index"] for turn in done["session"]["activity"]] == [0]
        kinds = [event["kind"] for event in done["session"]["activity"][0]["events"]]
        assert kinds.count("approval_wait") == 2
        assert kinds.index("approval_reject") < kinds.index("approval_allow") < kinds.index("tool_start")


def test_todo_plan_streams_and_stays_with_its_request_after_approval_and_restart(tmp_path):
    initial = [
        {"content": "Inspect inputs", "status": "in_progress"},
        {"content": "Verify result", "status": "pending"},
    ]
    completed = [{**item, "status": "completed"} for item in initial]

    def plan_update(items, call_id):
        return AIMessage(content="", tool_calls=[
            {"name": "todo_write", "id": call_id, "args": {"todos": items}},
        ])

    approval_request = AIMessage(content="", tool_calls=[
        {"name": "bash", "id": "approve", "args": {"command": "echo plan-test"}},
    ])
    settings = AstraConfig(workspace=tmp_path, api_key="test")
    with client_for(settings, plan_update(initial, "plan-start"), approval_request) as client:
        thread_id = new_thread(client)
        response = client.post(f"{API}/chat/stream", json={"thread_id": thread_id, "prompt": "Check the plan"})
        frames = [json.loads(line) for line in response.iter_lines() if line]
        assert [frame["items"] for frame in frames if frame["type"] == "plan"] == [initial]
        session = frames[-1]["data"]["session"]
        assert session["plans"] == [{"message_index": 0, "items": initial}]
        pending = session["pending_approval"]

    with client_for(settings, plan_update(completed, "plan-finish"), AIMessage(content="Verified"),
                    AIMessage(content="Hello")) as client:
        detail = f"{API}/sessions/detail"
        restored = client.get(detail, params={"thread_id": thread_id}).json()
        assert restored["plans"] == session["plans"]
        decision = {"thread_id": thread_id, "interrupt_id": pending["id"], "approved": True}
        response = client.post(f"{API}/chat/approval/stream", json=decision)
        frames = [json.loads(line) for line in response.iter_lines() if line]
        assert [frame["items"] for frame in frames if frame["type"] == "plan"] == [completed]
        assert frames[-1]["data"]["session"]["plans"] == [{"message_index": 0, "items": completed}]
        assert frames[-1]["data"]["session"]["activity"][0]["message_index"] == 0

        plain = client.post(f"{API}/chat", json={"thread_id": thread_id, "prompt": "Hello"})
        assert plain.json()["session"]["plans"] == [{"message_index": 0, "items": completed}]
        other_thread = new_thread(client)
        assert client.get(detail, params={"thread_id": other_thread}).json()["plans"] == []


def test_validation_and_web_request_boundaries(tmp_path):
    with client_for(AstraConfig(workspace=tmp_path, api_key="test")) as client:
        wrong_origin = client.post(f"{API}/sessions", json={}, headers={"Origin": "http://example.invalid"})
        assert wrong_origin.status_code == 403
        assert client.post(f"{API}/sessions", content="{}").status_code == 415
        assert client.get(f"{API}/health", headers={"Host": "example.invalid"}).status_code == 400
        thread_id = new_thread(client)
        assert client.post(f"{API}/chat", json={"thread_id": thread_id, "prompt": " "}).status_code == 422
        response = client.get(f"{API}/sessions/detail", params={"thread_id": "missing"})
        assert response.status_code == 404 and response.json()["code"] == "SESSION_NOT_FOUND"
        assert client.post(f"{API}/chat", json={"thread_id": thread_id, "prompt": "/unknown"}).status_code == 422


def test_busy_runtime_rejects_concurrent_turn(tmp_path):
    entered, release = Event(), Event()

    def answer(messages):
        entered.set()
        assert release.wait(4)
        return AIMessage(content="Ready")

    with client_for(AstraConfig(workspace=tmp_path, api_key="test"), answer) as client:
        thread_id = new_thread(client)
        chat = {"thread_id": thread_id, "prompt": "First"}
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(client.post, f"{API}/chat", json=chat)
            try:
                assert entered.wait(4)
                busy = client.post(f"{API}/chat", json={**chat, "prompt": "Second"})
                assert busy.status_code == 409 and busy.json()["code"] == "WORKSPACE_BUSY"
            finally:
                release.set()
            assert pending.result(timeout=5).status_code == 200


def test_deferred_turn_resumes_only_when_an_event_is_ready(tmp_path):
    background_running = True
    worker = ScriptedChatModel(responses=[
        AIMessage(content="Waiting for the check"), AIMessage(content="Check complete"),
    ])
    evaluator = ScriptedChatModel(responses=[
        AIMessage(content='{"ok": true, "reason": "Check confirmed", "impossible": false}'),
    ])

    def factory(settings):
        runtime = AstraRuntime(settings, worker_model=worker, evaluator_model=evaluator, shell_approval="always")
        runtime.background.has_running_tasks = lambda _thread_id=None: background_running
        return runtime

    app = create_app(AstraConfig(workspace=tmp_path, api_key="test"), runtime_factory=factory)
    with TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 42420)) as client:
        thread_id = new_thread(client)
        deferred = client.post(f"{API}/chat", json={"thread_id": thread_id, "prompt": "/goal Complete the check"})
        assert deferred.json()["session"]["status"] == "defer"
        assert client.post(f"{API}/chat/poll", json={"thread_id": thread_id}).json()["outcome"] is None
        background_running = False
        app.state.chat.runtime.bus.ingress.enqueue(
            kind="external.trigger", thread_id=thread_id, content="The background check completed.",
        )
        resumed = client.post(f"{API}/chat/poll", json={"thread_id": thread_id}).json()
        assert resumed["session"]["status"] == "achieved"
        assert resumed["outcome"]["reply_text"] == "Check complete"
        assert [message["content"] for message in resumed["session"]["messages"] if message["role"] == "user"] == [
            "/goal Complete the check",
        ]
        assert any(message.content == "The background check completed." for message in worker.calls[-1])
        assert client.post(f"{API}/chat/poll", json={"thread_id": thread_id}).json()["outcome"] is None


def test_scheduled_cron_runs_autonomously_in_web_background_without_swallowing(tmp_path):
    worker = ScriptedChatModel(responses=[
        AIMessage(content="Initial reply"),
        AIMessage(content="User follow-up reply"),
        AIMessage(content="", tool_calls=[
            {"name": "write_file", "id": "cron_w1", "args": {"path": "scheduled_done.txt", "content": "ok"}},
        ]),
        AIMessage(content="Scheduled task completed."),
    ])
    settings = AstraConfig(workspace=tmp_path, api_key="test")
    app = create_app(
        settings,
        runtime_factory=lambda cfg: AstraRuntime(cfg, worker_model=worker, shell_approval="always"),
    )
    with TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 42420)) as client:
        thread_id = new_thread(client)
        first = client.post(f"{API}/chat", json={"thread_id": thread_id, "prompt": "Start session"}).json()
        assert first["session"]["status"] == "allow"

        # Register a one-shot scheduled job targeting this web session
        service = app.state.chat
        job = service.runtime.cron.schedule(
            "51 20 10 12 *", "Create scheduled_done.txt", recurring=False, thread_id=thread_id,
        )
        detail_before = client.get(f"{API}/sessions/detail", params={"thread_id": thread_id}).json()
        assert detail_before["scheduled_jobs"] == 1

        # Pause background worker briefly to prove a concurrent user prompt does NOT swallow cron.fired
        service.set_worker_paused(True)
        service.runtime.cron.tick(datetime(2026, 12, 10, 20, 51))
        assert service.runtime.bus.ingress.has_pending(thread_id, kinds={"cron.fired"})

        followup = client.post(f"{API}/chat", json={"thread_id": thread_id, "prompt": "Quick question"}).json()
        assert followup["outcome"]["reply_text"] == "User follow-up reply"
        # The due cron job remained isolated in IngressBus instead of piggybacking onto user chat!
        assert service.runtime.bus.ingress.has_pending(thread_id, kinds={"cron.fired"})

        # Resume autonomous background worker (no client /chat/poll call!)
        service.set_worker_paused(False)
        deadline = time.monotonic() + 4.0
        final_session = None
        while time.monotonic() < deadline:
            resp = client.get(f"{API}/sessions/detail", params={"thread_id": thread_id})
            if resp.status_code == 200:
                body = resp.json()
                if pending := body.get("pending_approval"):
                    assert pending["tool"] == "write_file"
                    assert not (tmp_path / "scheduled_done.txt").exists()
                    approved = client.post(f"{API}/chat/approval", json={
                        "thread_id": thread_id, "interrupt_id": pending["id"], "approved": True,
                    })
                    assert approved.status_code == 200
                    body = approved.json()["session"]
                if body["message_count"] >= 6:
                    final_session = body
                    break
            time.sleep(0.05)

        assert final_session is not None
        assert (tmp_path / "scheduled_done.txt").read_text(encoding="utf-8") == "ok"
        assert final_session["scheduled_jobs"] == 0
        assert final_session["messages"][-2] == {
            "role": "user",
            "content": f"[Scheduled ({job.id})] Create scheduled_done.txt",
        }
        assert final_session["messages"][-1] == {
            "role": "assistant",
            "content": "Scheduled task completed.",
        }
        # Cron turn activity is anchored to its own visible scheduled message index (index 4)
        activity_by_idx = {turn["message_index"]: turn["events"] for turn in final_session["activity"]}
        assert 4 in activity_by_idx
        assert any(ev["kind"] == "tool_result" and ev["tool"] == "write_file" for ev in activity_by_idx[4])


def test_scheduled_cron_respects_web_shell_approval_and_resumes_after_decision(tmp_path):
    worker = ScriptedChatModel(responses=[
        AIMessage(content="", tool_calls=[
            {"name": "bash", "id": "cron_sh1", "args": {"command": "echo renamed"}},
        ]),
        AIMessage(content="Shell task approved and finished."),
    ])
    settings = AstraConfig(workspace=tmp_path, api_key="test")
    app = create_app(
        settings,
        runtime_factory=lambda cfg: AstraRuntime(cfg, worker_model=worker, shell_approval="always"),
    )
    with TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 42420)) as client:
        thread_id = new_thread(client)
        service = app.state.chat
        job = service.runtime.cron.schedule(
            "52 20 10 12 *", "Run shell rename", recurring=False, thread_id=thread_id,
        )
        service.runtime.cron.tick(datetime(2026, 12, 10, 20, 52))

        # Wait for background loop to pause cleanly at permission_gate interrupt
        deadline = time.monotonic() + 4.0
        paused = None
        while time.monotonic() < deadline:
            resp = client.get(f"{API}/sessions/detail", params={"thread_id": thread_id})
            if resp.status_code == 200 and resp.json()["pending_approval"] is not None:
                paused = resp.json()
                break
            time.sleep(0.05)

        assert paused is not None
        assert paused["status"] == "interrupted"
        assert paused["pending_approval"]["tool"] == "bash"
        assert paused["scheduled_jobs"] == 0
        assert paused["messages"] == [
            {"role": "user", "content": f"[Scheduled ({job.id})] Run shell rename"},
        ]
        assert paused["activity"][0]["message_index"] == 0
        assert paused["activity"][0]["events"][-1]["kind"] == "approval_wait"

        resumed = client.post(f"{API}/chat/approval", json={
            "thread_id": thread_id,
            "interrupt_id": paused["pending_approval"]["id"],
            "approved": True,
        }).json()
        assert resumed["session"]["status"] == "allow"
        assert resumed["session"]["pending_approval"] is None
        assert resumed["outcome"]["reply_text"] == "Shell task approved and finished."


def test_web_approval_surfaces_model_intent_and_strips_it_from_args(tmp_path):
    from backend.app.core.runtime import CONFIRM_TOOLS

    worker = ScriptedChatModel(responses=[
        AIMessage(content="", tool_calls=[{
            "name": "bash",
            "id": "intent_web_1",
            "args": {
                "command": "echo backup",
                "intent": "将罗佳伟.md备份后再执行重命名操作",
            },
        }]),
        AIMessage(content="Backup completed."),
    ])
    settings = AstraConfig(workspace=tmp_path, api_key="test")

    def factory(cfg):
        rt = AstraRuntime(cfg, worker_model=worker, shell_approval="always")
        rt.policy.require_confirmation(*CONFIRM_TOOLS)
        return rt

    app = create_app(settings, runtime_factory=factory)
    with TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 42420)) as client:
        thread_id = new_thread(client)
        paused = client.post(f"{API}/chat", json={"thread_id": thread_id, "prompt": "Backup file"}).json()
        approval = paused["session"]["pending_approval"]
        assert approval is not None
        assert approval["tool"] == "bash"
        assert approval["intent"] == "将罗佳伟.md备份后再执行重命名操作"
        assert approval["args"] == {"command": "echo backup"}

        done = client.post(f"{API}/chat/approval", json={
            "thread_id": thread_id,
            "interrupt_id": approval["id"],
            "approved": True,
        }).json()
        assert done["session"]["status"] == "allow"
        assert done["outcome"]["reply_text"] == "Backup completed."


def test_compaction_preserves_initial_session_title_and_hides_archive_summary(tmp_path):
    from langchain_core.messages import HumanMessage
    from backend.app.agent.engines.compaction import ARCHIVE_PREFIX

    worker = ScriptedChatModel(responses=[
        AIMessage(content="这是第一轮长回复：" + ("A" * 260)),
        AIMessage(content="这是第二轮长回复：" + ("B" * 260)),
        AIMessage(content="第三轮已完成清理。"),
    ])
    aux = ScriptedChatModel(responses=[
        AIMessage(content="历史摘要：用户此前编写了俄罗斯方块并继续清理文件。"),
        AIMessage(content="历史摘要2：继续执行后续步骤。"),
    ])
    settings = AstraConfig(workspace=tmp_path, api_key="test", context_limit=240)
    app = create_app(
        settings,
        runtime_factory=lambda cfg: AstraRuntime(cfg, worker_model=worker, aux_model=aux),
    )
    with TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 42420)) as client:
        thread_id = new_thread(client)
        first = client.post(f"{API}/chat", json={"thread_id": thread_id, "prompt": "编写俄罗斯方块游戏"}).json()
        assert first["session"]["title"] == "编写俄罗斯方块游戏"

        client.post(f"{API}/chat", json={"thread_id": thread_id, "prompt": "添加计分板与暂停功能"})
        third = client.post(f"{API}/chat", json={"thread_id": thread_id, "prompt": "确认全部删除"}).json()

        # Verify Tier-5 compaction actually replaced messages[0] with [Context Summary Archive]
        runtime = app.state.chat.runtime
        state = client.portal.call(runtime.get_state_values, thread_id)
        assert str(state["messages"][0].content).startswith(ARCHIVE_PREFIX)

        # Session title MUST remain the original locked title and archive summary MUST NOT leak as a user bubble
        assert third["session"]["title"] == "编写俄罗斯方块游戏"
        assert all(not msg["content"].startswith(ARCHIVE_PREFIX) for msg in third["session"]["messages"])
        listed = {row["thread_id"]: row["title"] for row in client.get(f"{API}/sessions").json()["sessions"]}
        assert listed[thread_id] == "编写俄罗斯方块游戏"

        # Simulate a legacy pre-fix checkpoint whose archive HumanMessage lacked internal metadata
        transcript_dir = tmp_path / ".transcripts"
        transcript_dir.mkdir(parents=True, exist_ok=True)
        legacy_tr = transcript_dir / "transcript_legacy.jsonl"
        legacy_tr.write_text(
            json.dumps({"type": "human", "id": "m1", "content": "旧会话原始需求：重构权限模块"}, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        legacy_tid = "web_legacycompacted"
        client.portal.call(
            runtime.graph.aupdate_state,
            runtime._run_config(legacy_tid),
            {
                "messages": [
                    HumanMessage(
                        content=f"{ARCHIVE_PREFIX} (full transcript: .transcripts/transcript_legacy.jsonl)\nSummary:\n略"
                    ),
                    HumanMessage(content="确认执行"),
                    AIMessage(content="已执行"),
                ],
                "status": "allow",
            },
            "extract_memory",
        )
        legacy_detail = client.get(f"{API}/sessions/detail", params={"thread_id": legacy_tid}).json()
        assert legacy_detail["title"] == "旧会话原始需求：重构权限模块"
        assert all(not msg["content"].startswith(ARCHIVE_PREFIX) for msg in legacy_detail["messages"])


def test_session_rename_api_command_during_approval_and_restart_persistence(tmp_path):
    def make_app():
        worker = ScriptedChatModel(responses=[
            AIMessage(content="Schema checked."),
            AIMessage(content="", tool_calls=[{"name": "bash", "id": "rn_sh1", "args": {"command": "echo migrate"}}]),
            AIMessage(content="Migration cancelled cleanly."),
        ])
        return create_app(
            AstraConfig(workspace=tmp_path, api_key="test"),
            runtime_factory=lambda cfg: AstraRuntime(cfg, worker_model=worker, shell_approval="always"),
        )

    with TestClient(make_app(), base_url="http://127.0.0.1", client=("127.0.0.1", 42420)) as client:
        thread_id = new_thread(client)
        # 1. Validation checks
        assert client.post(f"{API}/sessions/rename", json={"thread_id": "missing_tid", "title": "Valid"}).status_code == 404
        assert client.post(f"{API}/sessions/rename", json={"thread_id": thread_id, "title": "   "}).status_code == 422
        assert client.post(f"{API}/sessions/rename", json={"thread_id": thread_id, "title": "x" * 81}).status_code == 422

        # 2. Rename empty session BEFORE first prompt -> first prompt must not overwrite custom title
        renamed = client.post(f"{API}/sessions/rename", json={"thread_id": thread_id, "title": "  数据库迁移排障  "})
        assert renamed.status_code == 200
        assert renamed.json() == {"thread_id": thread_id, "title": "数据库迁移排障"}

        after_first = client.post(f"{API}/chat", json={"thread_id": thread_id, "prompt": "检查 schema.sql"}).json()
        assert after_first["session"]["title"] == "数据库迁移排障"

        # 3. Rename WHILE paused on tool approval (interrupted) -> succeeds without disturbing pending_approval
        paused = client.post(f"{API}/chat", json={"thread_id": thread_id, "prompt": "执行迁移脚本"}).json()
        approval = paused["session"]["pending_approval"]
        assert approval is not None
        renamed_paused = client.post(f"{API}/sessions/rename", json={"thread_id": thread_id, "title": "生产紧急变更"})
        assert renamed_paused.status_code == 200
        detail_paused = client.get(f"{API}/sessions/detail", params={"thread_id": thread_id}).json()
        assert detail_paused["title"] == "生产紧急变更"
        assert detail_paused["pending_approval"]["id"] == approval["id"]

        client.post(f"{API}/chat/approval", json={
            "thread_id": thread_id, "interrupt_id": approval["id"], "approved": False,
        })

        # 4. Rename via `/rename` slash command
        cmd_res = client.post(f"{API}/chat", json={"thread_id": thread_id, "prompt": "/rename 归档：数据库迁移"}).json()
        assert cmd_res["outcome"]["status"] == "command"
        assert cmd_res["session"]["title"] == "归档：数据库迁移"
        assert "归档：数据库迁移" in cmd_res["session"]["commands"][-1]["card"]["summary"]

    # 5. Restart persistence check
    with TestClient(make_app(), base_url="http://127.0.0.1", client=("127.0.0.1", 42420)) as client:
        restored = client.get(f"{API}/sessions/detail", params={"thread_id": thread_id}).json()
        assert restored["title"] == "归档：数据库迁移"
        listed = {row["thread_id"]: row["title"] for row in client.get(f"{API}/sessions").json()["sessions"]}
        assert listed[thread_id] == "归档：数据库迁移"
