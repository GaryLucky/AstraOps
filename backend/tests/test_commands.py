"""Command routing, session isolation and Web projections using the actual graph."""
import json

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

from backend.app.agent.config import AstraConfig
from backend.app.agent.host import AstraRuntime
from backend.app.agent.host.commands import continuation_target
from backend.app.infra.llm import ScriptedChatModel
from backend.app.main import create_app
from backend.app.modules.chat.commands import goal_panels


def client_for(tmp_path, *, replies=(), verdicts=(), max_turns=4):
    def factory(settings):
        return AstraRuntime(
            settings, worker_model=ScriptedChatModel(responses=replies),
            evaluator_model=ScriptedChatModel(responses=[AIMessage(content=json.dumps(v)) for v in verdicts]),
            shell_approval="always",
        )

    app = create_app(AstraConfig(workspace=tmp_path, api_key="test", max_turns=max_turns), runtime_factory=factory)
    return TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 42420))


def send(client, prompt, thread="first"):
    response = client.post("/api/v1/chat", json={"thread_id": thread, "prompt": prompt})
    assert response.status_code == 200, response.text
    return response.json()["session"]


def stream(client, prompt):
    response = client.post("/api/v1/chat/stream", json={"thread_id": "first", "prompt": prompt})
    return [json.loads(line) for line in response.iter_lines() if line]


def test_navigation_catalog_and_command_snapshots(tmp_path):
    with client_for(tmp_path) as client:
        runtime = client.app.state.chat.runtime
        catalog = {s["name"]: s for s in client.get("/api/v1/commands").json()}
        assert "exit" not in catalog and catalog["use"]["aliases"] == ["resume"]
        assert "threads" not in catalog and catalog["sessions"]["aliases"] == ["threads"]
        first = send(client, "/new first", None)
        assert first["thread_id"] == "first"
        assert send(client, "/new second")["thread_id"] == "second"
        assert send(client, "/resume first", "second")["thread_id"] == "first"
        assert send(client, "/use second")["thread_id"] == "second"
        assert runtime.default_thread_id == "default"
        assert client.post("/api/v1/chat", json={"prompt": "/new first"}).status_code == 409
        assert client.post("/api/v1/chat", json={"prompt": "/use missing"}).status_code == 404
        assert set(runtime.list_thread_ids()) == {"first", "second"}
        for prompt in ("/help", "/threads", "/sessions", "/history", "/trace", "/graph",
                       "/trace off", "/stream on", "/goal", "/goal reset", "/status"):
            last = stream(client, prompt)[-1]
            assert last["type"] == "result", last
            session = last["data"]["session"]
            assert last["data"]["outcome"]["status"] == "command"
            assert session["commands"][-1]["card"]["prompt"] == prompt
            assert session["messages"] == []
        cards = {c["card"]["prompt"]: c["card"] for c in session["commands"]}
        assert cards["/threads"]["sessions"] == cards["/sessions"]["sessions"]
        assert cards["/graph"]["graph"]["__start__"] == ["ingest_events"]
        assert cards["/status"]["status"] == "idle"
        assert not cards["/trace off"]["enabled"] and cards["/stream on"]["enabled"]
        assert not runtime.worker_model.calls

    with client_for(tmp_path) as client:
        restored = client.get("/api/v1/sessions/detail", params={"thread_id": "first"}).json()
        assert session == restored
        second = client.get("/api/v1/sessions/detail", params={"thread_id": "second"}).json()
        assert [r["card"]["prompt"] for r in second["commands"]] == ["/new second", "/use second"]


def test_graph_returns_the_same_mermaid_source_as_cli(tmp_path):
    with client_for(tmp_path) as client:
        send(client, "/new first")
        runtime = client.app.state.chat.runtime
        source = client.portal.call(runtime.submit, "/graph").reply_text
        assert "graph TD" in source and "call_model -.-> permission_gate" in source
        result, = stream(client, "/graph")
        assert result["data"]["outcome"]["reply_text"] == source
        assert result["data"]["session"]["commands"][-1]["card"]["mermaid"] == source
        assert send(client, "/graph")["commands"][-1]["card"]["mermaid"] == source
        assert not runtime.worker_model.calls

    with client_for(tmp_path) as client:
        restored = client.get("/api/v1/sessions/detail", params={"thread_id": "first"}).json()
        assert [row["card"]["mermaid"] for row in restored["commands"][-2:]] == [source, source]


def test_invalid_commands_never_reach_the_model(tmp_path):
    with client_for(tmp_path) as client:
        send(client, "/new first")
        for prompt in ("/bogus", "/continue", "/continue now", "/status x", "/history 0", "/history 101",
                       "/history abc", "/use", "/new ../bad", "/stream", "/trace yes", "/exit", "/goal " + "x"*4001):
            error, = stream(client, prompt)
            assert error["type"] == "error" and error["status"] == 422, prompt
            assert error["message"]
        assert "4000" in error["message"]
        assert not client.app.state.chat.runtime.worker_model.calls


def test_repeat_continue_keeps_original_request_and_command_order(tmp_path):
    with client_for(tmp_path) as client:
        send(client, "/new first")
        send(client, "Inspect the project")
        send(client, "/status")
        send(client, "/continue")
        send(client, "/history 2")
        send(client, "/continue")
        session = send(client, "/trace")
        assert [row["position"] for row in session["commands"]] == [0, 2, 4, 6]
        assert [m["content"] for m in session["messages"][::2]] == ["Inspect the project", "/continue", "/continue"]
        assert session["commands"][-2]["card"]["history"] == session["messages"][2:4]
        assert session["commands"][-1]["card"]["events"]
        assert [turn["message_index"] for turn in session["activity"]] == [0, 2, 4]
        runtime = client.app.state.chat.runtime
        assert len(runtime.worker_model.calls) == 3
        for call in runtime.worker_model.calls[1:]:
            assert call[-1].content == "Continue the previous request: Inspect the project"
        state = client.portal.call(runtime.get_state_values, "first")
        assert state["active_request"] == "Inspect the project"
        assert len(state["messages"]) == 6
        assert continuation_target({"active_request": "Continue the previous request: " * 3 + "Task"}) == "Task"


def test_goal_stream_and_persisted_verdicts(tmp_path):
    with client_for(tmp_path, verdicts=[{"ok": False, "reason": "Missing evidence"},
                                         {"ok": True, "reason": "Verified"}]) as client:
        send(client, "/new first")
        frames = stream(client, "/goal\tVerify")
        live = [frame["event"] for frame in frames if frame["type"] == "goal"]
        assert [ev["state"] for ev in live] == ["active", "active", "achieved"]
        session = frames[-1]["data"]["session"]
        assert session["goal"] is None and session["messages"][0]["content"] == "/goal\tVerify"
        assert session["goals"] == [{"message_index": 0, "events": live}]
        assert live[-1]["iterations"] == 2 and live[-1]["tokens"] == 30
        assert send(client, "/goal")["commands"][-1]["card"]["goal"]["events"] == live
        assert send(client, "/history 10")["commands"][-1]["card"]["history"] == session["messages"]
        assert client.app.state.chat.runtime.worker_model.calls[0][-1].content == "Verify"


def test_clear_paused_goal_and_replacement(tmp_path):
    with client_for(tmp_path, max_turns=1, verdicts=[{"ok": False, "reason": "Retry"}] * 2) as client:
        send(client, "/new first")
        assert send(client, "/goal A")["status"] == "limit"
        assert send(client, "/goal B")["goals"][0]["events"][-1]["state"] == "replaced"
        cleared = send(client, "/goal clear")
        assert cleared["goal"] is None
        assert cleared["goals"][1]["events"][-1]["state"] == "cleared"
        assert len(client.app.state.chat.runtime.worker_model.calls) == 2


def test_query_during_approval_preserves_interrupt(tmp_path):
    request = AIMessage(content="", tool_calls=[{"name": "bash", "id": "one", "args": {"command": "echo hello"}}])
    with client_for(tmp_path, replies=[request, AIMessage(content="done")]) as client:
        send(client, "/new first")
        pending = send(client, "Run a tool")["pending_approval"]
        assert pending
        assert send(client, "/status")["pending_approval"] == pending
        assert stream(client, "/continue")[-1]["code"] == "APPROVAL_REQUIRED"
        result = client.post("/api/v1/chat/approval", json={
            "thread_id": "first", "interrupt_id": pending["id"], "approved": False,
        }).json()
        assert result["session"]["messages"][-1]["content"] == "done"
        assert result["session"]["commands"][-1]["position"] == 1


def test_old_and_new_goal_errors_do_not_expose_provider_details(tmp_path):
    legacy = {"type": "goal_status", "condition": "Check", "active": True, "iterations": 0}
    events = [
        {**legacy, "reason": "goal set"},
        {**legacy, "iterations": 1, "reason": "More evidence needed"},
        {**legacy, "iterations": 1, "reason": "Exception: private details"},
    ]
    panel, = goal_panels({"goal_events": events}, {})
    assert panel.message_index is None
    assert panel.events[1].reason == "More evidence needed"
    assert panel.events[-1].state == "error" and "private" not in panel.events[-1].reason
    with client_for(tmp_path, verdicts=[{"invalid": "private details"}]) as client:
        send(client, "/new first")
        frames = stream(client, "/goal Check")
        assert "private details" not in str(frames)
        result = frames[-1]["data"]
        assert result["session"]["goals"][0]["events"][-1]["state"] == "error"
        assert "核验" in result["outcome"]["reply_text"]


def test_command_history_is_bounded_per_session(tmp_path):
    with client_for(tmp_path) as client:
        send(client, "/new first")
        for _ in range(31):
            session = send(client, "/status")
        assert len(session["commands"]) == 30
        assert all(row["card"]["name"] == "status" for row in session["commands"])
        assert not session["messages"]


async def test_cli_help_and_invalid_commands(tmp_path):
    runtime = AstraRuntime(AstraConfig(workspace=tmp_path), worker_model=ScriptedChatModel())
    try:
        assert "/resume" in (await runtime.submit("/help")).reply_text
        assert "4000" in (await runtime.submit("/goal " + "x" * 4001)).reply_text
        assert (await runtime.submit("/continue")).status == "command"
        assert not runtime.worker_model.calls
    finally:
        await runtime.aclose()
