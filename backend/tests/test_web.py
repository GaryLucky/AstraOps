"""Exercise the real FastAPI and LangGraph boundary with offline scripted models."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

from astraops.config import AstraConfig
from astraops.host.runtime import AstraRuntime
from astraops.infra.llm import ScriptedChatModel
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


def test_web_serves_frontend_and_reports_missing_setup(tmp_path):
    with client_for(AstraConfig(workspace=tmp_path)) as client:
        assert client.get(f"{API}/health").json()["status"] == "setup_required"
        assert client.get(f"{API}/sessions").json()["code"] == "SETUP_REQUIRED"
        assert "今天要处理什么" in client.get("/").text
        for asset in ("studio.js", "studio.css", "api.js"):
            assert client.get(f"/assets/{asset}").status_code == 200
        assert client.get("/docs").status_code == 200
        paths = client.get("/openapi.json").json()["paths"]
        assert paths[f"{API}/chat/approval"]["post"]["responses"]["409"]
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
        assert client.post(f"{API}/chat", json=chat).json()["code"] == "APPROVAL_REQUIRED"
    with client_for(settings, AIMessage(content="Finished")) as restarted:
        decision = {"thread_id": thread_id, "interrupt_id": first["id"], "approved": False}
        resumed = restarted.post(f"{API}/chat/approval", json=decision).json()
        second = resumed["session"]["pending_approval"]
        assert second["id"] != first["id"]
        assert second["args"]["command"] == "echo second"
        assert restarted.post(f"{API}/chat/approval", json=decision).json()["code"] == "STALE_APPROVAL"
        decision.update(interrupt_id=second["id"], approved=True)
        done = restarted.post(f"{API}/chat/approval", json=decision).json()
        assert done["outcome"]["reply_text"] == "Finished"
        assert done["session"]["pending_approval"] is None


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
        assert client.post(f"{API}/chat", json={"thread_id": thread_id, "prompt": "/new"}).status_code == 422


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
        assert client.post(f"{API}/chat/poll", json={"thread_id": thread_id}).json()["outcome"] is None
