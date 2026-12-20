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


def test_skill_snapshots_are_model_free_and_match_cli(tmp_path):
    with client_for(tmp_path) as client:
        runtime = client.app.state.chat.runtime
        assert "skill" in {s["name"] for s in client.get("/api/v1/commands").json()}
        send(client, "/new first")
        assert send(client, "/skill")["commands"][-1]["card"]["skills"] == []
        runtime.skills.save("workspace", "check", "inspect", "private procedure")
        runtime.skills.set_enabled("workspace", "check", False)
        reply = client.portal.call(runtime.submit, "/skill").reply_text
        event, = stream(client, "/skill")
        assert event["data"]["outcome"]["reply_text"] == reply
        assert "check" in reply and "已停用" in reply
        entry, = event["data"]["session"]["commands"][-1]["card"]["skills"]
        assert not entry["enabled"] and not entry["effective"]
        assert "path" not in entry and "body" not in entry
        runtime.skills.set_enabled("workspace", "check", True)
        snapshot = send(client, "/skill")
        assert snapshot["commands"][-1]["card"]["skills"][0]["effective"]
        assert snapshot["messages"] == [] and not runtime.worker_model.calls
    with client_for(tmp_path) as client:
        restored = client.get("/api/v1/sessions/detail", params={"thread_id": "first"}).json()
        assert restored["commands"] == snapshot["commands"]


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


def test_weixin_chat_pairing_is_transient_and_workspace_scoped(tmp_path, monkeypatch):
    import base64
    from backend.app.modules.chat.weixin import bridge

    pytest.importorskip("qrcode")
    monkeypatch.setenv("ASTRAOPS_WEB_WORKSPACE", str(tmp_path / "unrelated"))
    replies = iter([
        {"qrcode": "private-key", "qrcode_img_content": "https://weixin.qq.com/pair"},
        {"status": "scaned"},
        {"status": "need_verifycode"},
        {"status": "confirmed", "bot_token": "private-token", "ilink_user_id": "private-owner"},
        {"msgs": [{"from_user_id": "private-owner", "message_type": 1,
                   "group_id": "group", "context_token": "wrong"}]},
        {"msgs": [{"from_user_id": "private-owner", "message_type": 1, "context_token": "private-context"}]},
        {"qrcode": "second", "qrcode_img_content": "https://weixin.qq.com/new"},
        {"status": "expired"},
    ])
    endpoints = []

    def mock_request(origin, endpoint, *args, **kwargs):
        endpoints.append(endpoint)
        return next(replies)

    monkeypatch.setattr(bridge, "request", mock_request)
    with client_for(tmp_path) as client:
        def pair(action, **kwargs):
            response = client.post("/api/v1/weixin/pair", json={"action": action, **kwargs})
            assert response.status_code == 200, response.text
            assert response.headers["cache-control"] == "no-store"
            assert "private-" not in response.text
            return response.json()

        send(client, "/new first", None)
        assert any(r["name"] == "weixin" for r in client.get("/api/v1/commands").json())
        for text in ("/weixin", "/wechat", "绑定微信机器人", "帮我生成微信机器人二维码"):
            session = stream(client, text)[-1]["data"]["session"]
            assert session["commands"][-1]["card"]["name"] == "weixin"
        assert not client.app.state.chat.runtime.worker_model.calls
        assert not endpoints
        opened = pair("open")
        assert opened["status"] == "waiting"
        assert b"<svg" in base64.b64decode(opened["image"].split(",")[1])
        attempt = opened["attempt"]
        assert pair("poll", attempt="wrong")["status"] == "expired"
        assert pair("poll", attempt=attempt)["status"] == "scanned"
        assert pair("poll", attempt=attempt)["status"] == "verify"
        assert pair("poll", attempt=attempt, code="012345")["status"] == "message"
        assert "verify_code=012345" in endpoints[-1]
        assert pair("poll", attempt=attempt)["status"] == "message"
        assert "context" not in bridge.load_state(tmp_path)
        resumed = pair("open")
        assert resumed["status"] == "message"
        assert pair("poll", attempt=attempt)["status"] == "expired"
        assert pair("poll", attempt=resumed["attempt"]) == {"status": "ready"}
        assert bridge.load_state(tmp_path)["context"] == "private-context"
        assert pair("open") == {"status": "ready"}
        assert pair("poll", attempt=pair("rebind")["attempt"]) == {"status": "expired"}
        assert pair("open") == {"status": "ready"}
        restored = client.get("/api/v1/sessions/detail", params={"thread_id": "first"}).text
        for secret in ("private-", "data:image", attempt, "012345"):
            assert secret not in restored


async def test_weixin_cancel_discards_late_confirmation(tmp_path, monkeypatch):
    import asyncio
    import threading
    from backend.app.modules.chat.weixin import PairRequest, WeixinBinding, bridge

    pytest.importorskip("qrcode")
    started, release = threading.Event(), threading.Event()

    def request(origin, endpoint, *args, **kwargs):
        if endpoint.startswith("get_bot_qrcode"):
            return {"qrcode": "key", "qrcode_img_content": "https://weixin.qq.com/pair"}
        started.set()
        assert release.wait(5)
        return {"status": "confirmed", "bot_token": "secret", "ilink_user_id": "owner"}

    monkeypatch.setattr(bridge, "request", request)
    binding = WeixinBinding(tmp_path)
    attempt = (await binding.handle(PairRequest(action="open")))["attempt"]
    poll = asyncio.create_task(binding.handle(PairRequest(action="poll", attempt=attempt)))
    try:
        assert await asyncio.to_thread(started.wait, 3)
        await binding.handle(PairRequest(action="cancel", attempt=attempt))
    finally:
        release.set()
    assert await poll == {"status": "expired"}
    assert not bridge.state_path(tmp_path).exists()


def test_weixin_conversation_and_approval(tmp_path, monkeypatch):
    import asyncio
    from threading import Event
    import time
    from backend.app.modules.chat.weixin import bridge

    state = {"owner": "owner", "token": "secret", "context": "old", "cursor": "start",
             "base_url": bridge.ORIGIN}
    bridge.save_state(state, tmp_path)
    replies = []
    done, waiting, restarted = Event(), Event(), Event()

    async def updates(client, current):
        if current["cursor"] == "end":
            restarted.set()
            await asyncio.Event().wait()
        def message(index, text, **fields):
            return {"message_id": index, "message_type": 1, "from_user_id": "owner",
                    "create_time_ms": int(time.time() * 1000), "context_token": f"context-{index}",
                    "item_list": [{"type": 1, "text_item": {"text": text}}], **fields}
        return {"get_updates_buf": "end", "msgs": [
            message(0, "old", create_time_ms=1), message(1, "other", from_user_id="other"),
            message(2, "group", group_id="group"), message(3, "self", message_type=2),
            message(4, "hello"), message(4, "hello"), message(5, "follow up"),
            message(6, "/permissions mode auto"), message(7, "run a tool"),
        ]}

    def send_reply(origin, endpoint, body, token):
        assert endpoint == "sendmessage" and token == "secret"
        msg = body["msg"]
        assert msg["to_user_id"] == "owner"
        replies.append((msg["context_token"], msg["item_list"][0]["text_item"]["text"]))
        if len(replies) == 4:
            waiting.set()
        if len(replies) == 5:
            done.set()
        return {"ret": 0}

    monkeypatch.setattr(bridge, "updates", updates)
    monkeypatch.setattr(bridge, "request", send_reply)
    tool = AIMessage(content="", tool_calls=[{"name": "bash", "id": "one", "args": {"command": "echo hi"}}])
    path = "/api/v1/weixin/chat"
    with client_for(tmp_path, replies=[AIMessage(content="hi"), AIMessage(content="yes"), tool,
                                       AIMessage(content="denied")]) as client:
        assert not client.get(path).json()["enabled"]
        switched = client.post(path, json={"enabled": True}).json()
        tid = switched["thread_id"]
        assert switched["enabled"] and tid.startswith("weixin_")
        assert waiting.wait(6), replies
        assert replies[:2] == [("context-4", "hi"), ("context-5", "yes")]
        assert "工作台" in replies[2][1] and "审批" in replies[3][1]
        detail = client.get("/api/v1/sessions/detail", params={"thread_id": tid}).json()
        assert detail["permission_mode"] == "read_only"
        assert [row["content"] for row in detail["messages"]] == ["hello", "hi", "follow up", "yes", "run a tool"]
        assert client.post("/api/v1/chat/approval", json={
            "thread_id": tid, "interrupt_id": detail["pending_approval"]["id"], "approved": False,
        }).status_code == 200
        assert done.wait(5) and replies[-1] == ("context-7", "denied")
        assert restarted.wait(4)
        assert bridge.load_state(tmp_path)["cursor"] == "end"
        assert client.post("/api/v1/weixin/pair", json={"action": "rebind"}).status_code == 409
    restarted.clear()
    with client_for(tmp_path) as client:
        assert restarted.wait(5)
        assert client.get(path).json()["thread_id"] == tid
        assert not client.post(path, json={"enabled": False}).json()["enabled"]
        assert "chat_since" not in bridge.load_state(tmp_path)
        assert bridge.load_state(tmp_path)["context"] == "context-7"


async def test_weixin_async_updates_protocol():
    import httpx
    from backend.app.modules.chat.weixin import bridge

    def respond(request):
        assert request.url.path == "/ilink/bot/getupdates"
        assert request.headers["authorization"] == "Bearer private"
        assert json.loads(request.content)["get_updates_buf"] == "cursor"
        return httpx.Response(200, json={"ret": 0, "get_updates_buf": "next"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        result = await bridge.updates(client, {"base_url": bridge.ORIGIN, "token": "private", "cursor": "cursor"})
    assert result["get_updates_buf"] == "next"


def test_weixin_decisions_resume_lead_and_worker(tmp_path, monkeypatch):
    import asyncio
    import re
    from queue import Queue, Empty
    from backend.app.modules.chat.weixin import bridge

    inbox, outbox = Queue(), Queue()
    bridge.save_state({"owner": "owner", "token": "test", "context": "first",
                       "base_url": bridge.ORIGIN}, tmp_path)

    async def updates(client, state):
        while True:
            try:
                return {"msgs": inbox.get_nowait()}
            except Empty:
                await asyncio.sleep(.02)

    def message(index, text, **extra):
        return {"message_id": index, "from_user_id": "owner", "message_type": 1,
                "context_token": str(index), "item_list": [{"type": 1, "text_item": {"text": text}}], **extra}

    def respond(text, state):
        outbox.put(text)

    def until(fragment):
        for _ in range(8):
            reply = outbox.get(timeout=7)
            if fragment in reply:
                return reply
        raise AssertionError(fragment)

    def code(notice):
        return re.search(r"同意 ([A-F0-9]{8})", notice)[1]

    monkeypatch.setattr(bridge, "updates", updates)
    monkeypatch.setattr(bridge, "send", respond)
    delegate = AIMessage(content="", tool_calls=[dict(name="spawn_teammate", id="one",
                         args={"name": "writer", "prompt": "write docs"})])
    write = AIMessage(content="", tool_calls=[dict(name="write_file", id="two",
                      args={"path": "docs/result", "content": "hello"})])
    with client_for(tmp_path, replies=[delegate, AIMessage(content="waiting"), AIMessage(content="done")]) as client:
        runtime = client.app.state.chat.runtime
        runtime.team.model = ScriptedChatModel(responses=[write, AIMessage(content="worker done")])
        tid = client.post("/api/v1/weixin/chat", json={"enabled": True}).json()["thread_id"]
        inbox.put([message(1, "delegate")])
        lead = code(until("spawn_teammate"))
        inbox.put([message(2, "同意 " + lead, from_user_id="other"), message(3, "同意 " + lead, group_id="group"),
                   message(4, "同意"), message(5, "待审批")])
        assert code(until("spawn_teammate")) == lead
        inbox.put([message(6, "同意 " + lead)])
        worker = code(until("write_file"))
        assert worker != lead
        inbox.put([message(7, "同意 " + lead), message(8, "拒绝 " + worker)])
        until("已拒绝")
        until("done")
        assert not (tmp_path / "docs/result").exists()
        assert not runtime.permissions.grants(tid)
        assert not runtime.permissions.pending(tid)
        assert len(runtime.worker_model.calls) == 3


def test_weixin_approval_codes_expire_and_hide_sensitive_data(monkeypatch):
    from backend.app.modules.chat import weixin_approval as approvals

    book = approvals.WeixinApprovals()
    now = 10
    monkeypatch.setattr(approvals.time, "monotonic", lambda: now)
    cards = [(False, "one", {"tool": "bash", "args": {"command": "echo hi"}}),
             (True, "two", {"tool": "read_file", "sensitive": True, "args": {"path": "private"}})]
    notices = book.sync(cards)
    assert "private" not in str(notices) and "工作台" in notices[1]
    first, second = book.tickets
    assert book.lookup(first).key == "one" and book.lookup(second) is None
    now += 601
    assert book.lookup(first) is None
    book.sync(cards, repeat=True)
    assert first not in book.tickets
    book.sync([])
    assert not book.tickets
