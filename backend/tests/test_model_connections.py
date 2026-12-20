"""Local HTTP protocol tests using the production SDKs, runtime, tool loop and Web routes."""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading

from fastapi.testclient import TestClient
import pytest

from backend.app.agent.config import AstraConfig
from backend.app.core.model_connections import ModelConnection, ModelConnections
from backend.app.main import create_app
from backend.app.core.paths import bundled_skills_dir

URL = "/api/v1/model-connection"


def claude_stream(model, tool):
    message = dict(id="msg_1", model=model, role="assistant", type="message", content=[],
                   usage=dict(input_tokens=11, output_tokens=0), stop_reason=None, stop_sequence=None)
    yield dict(type="message_start", message=message)
    if tool:
        block = dict(type="tool_use", id="call_1", name="load_skill", input={})
        deltas = [dict(type="input_json_delta", partial_json=part) for part in ('{"name":', '"skill-loader"}')]
    else:
        block = dict(type="text", text="")
        deltas = [dict(type="text_delta", text=part) for part in ["Hello", " world"]]
    yield dict(type="content_block_start", index=0, content_block=block)
    for delta in deltas:
        yield dict(type="content_block_delta", index=0, delta=delta)
    yield dict(type="content_block_stop", index=0)
    yield dict(type="message_delta", delta=dict(stop_reason="tool_use" if tool else "end_turn",
                                               stop_sequence=None), usage=dict(output_tokens=5))
    yield dict(type="message_stop")


def openai_stream(model, tool):
    deltas = [dict(role="assistant")]
    if tool:
        call = dict(index=0, id="call_1", type="function", function=dict(name="load_skill", arguments='{"name":'))
        deltas.append(dict(tool_calls=[call]))
        deltas.append(dict(tool_calls=[dict(index=0, function=dict(arguments='"skill-loader"}'))]))
    else:
        deltas.extend(dict(content=part) for part in ["Hello", " world"])
    for delta in [*deltas, {}]:
        finish = None if delta else ("tool_calls" if tool else "stop")
        yield dict(id="chatcmpl-1", object="chat.completion.chunk", model=model, created=1,
                   choices=[dict(index=0, delta=delta, finish_reason=finish)])


@contextmanager
def gateway():
    received = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            received.append((self.path, self.headers, body))
            claude = self.path == "/proxy/v1/messages"
            if not claude and self.path != "/proxy/v1/chat/completions":
                self.send_error(404)
                return
            model = body["model"]
            if model == "denied":
                self.send_error(401, "secret-from-server")
                return
            if body.get("stream"):
                tool = not any("tool_result" in str(m) or m["role"] == "tool" for m in body["messages"])
                events = claude_stream(model, tool) if claude else openai_stream(model, tool)
                chunks = []
                for event in events:
                    prefix = "event: " + event["type"] + "\n" if claude else ""
                    chunks.append(prefix + "data: " + json.dumps(event) + "\n\n")
                if not claude:
                    chunks.append("data: [DONE]\n\n")
                data = "".join(chunks).encode()
                content_type = "text/event-stream"
            else:
                if claude:
                    reply = dict(id="msg_test", type="message", role="assistant", model=model,
                                 content=[{"type": "text", "text": "OK"}], stop_reason="end_turn",
                                 usage=dict(input_tokens=2, output_tokens=1))
                else:
                    reply = dict(id="chatcmpl-test", object="chat.completion", model=model, created=1,
                                 choices=[dict(index=0, finish_reason="stop", message=dict(role="assistant", content="OK"))])
                data = json.dumps(reply).encode()
                content_type = "application/json"
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/proxy", received
        finally:
            server.shutdown()
            thread.join()


def web(config):
    return TestClient(create_app(config), base_url="http://127.0.0.1", client=("127.0.0.1", 42420))


def test_protocol_switch_and_tool_stream(tmp_path):
    cfg = AstraConfig(workspace=tmp_path, skills_fallback_dir=bundled_skills_dir(), max_retries=1)
    with gateway() as (base, received), web(cfg) as client:
        assert client.get("/api/v1/health").json()["status"] == "setup_required"
        for provider, endpoint in [("anthropic", "/v1/messages"), ("openai", "/v1/chat/completions")]:
            received.clear()
            profile = dict(provider=provider, base_url=base + endpoint, model_id="custom:chat", api_key="private-key")
            probe = client.post(URL + "/test", json=profile)
            assert probe.status_code == 200, (probe.text, received)
            if provider == "anthropic":
                assert not (tmp_path / ".agent/model-connections.json").exists()
            saved = client.post(URL, json=profile)
            assert saved.status_code == 200, saved.text
            assert "private-key" not in saved.text
            assert client.get("/api/v1/health").json()["model_id"] == "custom:chat"
            runtime = client.app.state.chat.runtime
            assert runtime.worker_model is runtime.subagent.model is runtime.team.model
            assert runtime.goal.evaluator.model is runtime.permissions.reviewer.model is runtime.worker_model
            tid = client.post("/api/v1/sessions", json={}).json()["thread_id"]
            response = client.post("/api/v1/chat/stream", json={"thread_id": tid, "prompt": "Load skill-loader"})
            frames = [json.loads(line) for line in response.iter_lines() if line]
            assert [f["text"] for f in frames if f["type"] == "delta"] == ["Hello", " world"], frames
            assert frames[-1]["data"]["outcome"]["reply_text"] == "Hello world"
            streamed = [body for _, _, body in received if body.get("stream")]
            assert len(streamed) == 2
            for path, headers, body in received:
                assert body["model"] == "custom:chat" and path == "/proxy" + endpoint
                if provider == "anthropic":
                    assert headers["x-api-key"] == "private-key" and headers["anthropic-version"]
                    assert not headers.get("authorization")
                else:
                    assert headers["authorization"] == "Bearer private-key"
            assert "tools" in streamed[0]
            assert "skill-loader" in str(streamed[1]["messages"])
            assert "call_1" in str(streamed[1]["messages"])
            assert "private-key" not in client.get(URL).text
            assert client.post(URL, json={**profile, "api_key": "", "base_url": base + "/other"}).status_code == 422
        assert client.post(URL, json=dict(provider="anthropic", model_id="second", base_url=base)).status_code == 200
        assert client.get("/api/v1/sessions/detail", params={"thread_id": tid}).json()["messages"][-1]["content"] == "Hello world"
    with web(cfg) as restored:
        assert restored.get(URL).json()["active"] == "anthropic"
        assert restored.get("/api/v1/health").json()["model_id"] == "second"
        assert restored.app.state.config.api_key == "private-key"


def test_claude_token_and_invalid_connections(tmp_path, monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "claude")
    monkeypatch.setenv("MODEL_ID", "example")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "env-token")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr("backend.app.core.environment.default_env_file", lambda: tmp_path / "empty")
    with gateway() as (base, received):
        monkeypatch.setenv("ANTHROPIC_BASE_URL", base)
        config = AstraConfig.from_env(workspace=tmp_path)
        assert config.provider == "anthropic" and config.auth_mode == "bearer"
        with web(config) as client:
            profile = dict(provider="anthropic", model_id="example", base_url=base, auth_mode="bearer")
            assert client.post(URL + "/test", json=profile).status_code == 200
            assert received[-1][1]["authorization"] == "Bearer env-token"
            assert not received[-1][1].get("x-api-key")
            denied = client.post(URL + "/test", json={**profile, "model_id": "denied"})
            assert denied.status_code == 502 and "secret-from-server" not in denied.text
            assert "env-token" not in denied.text
            for bad in ("file:///tmp/models", "https://me:secret@host", "https://host?key=private"):
                assert client.post(URL, json={**profile, "base_url": bad}).status_code == 422
            assert client.post(URL, json=profile).status_code == 200
            assert "env-token" not in (tmp_path / ".agent/model-connections.json").read_text()
            assert client.post(URL, json={**profile, "auth_mode": "api_key"}).status_code == 422
            runtime = client.app.state.chat.runtime
            monkeypatch.setattr("backend.app.core.model_connections.atomic_write_json",
                                lambda *args: pytest.fail("busy request tried to write"))
            client.portal.call(client.app.state.chat._operation.acquire)
            try:
                assert client.post(URL, json={**profile, "model_id": "busy"}).status_code == 409
                assert runtime.config.model_id == "example"
            finally:
                client.portal.call(client.app.state.chat._operation.release)


def test_env_profiles_are_bound_to_endpoint_and_protocol(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "openai-env-key")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://example.org/proxy/v1")
    defaults = AstraConfig(workspace=tmp_path, provider="deepseek", model_id="deepseek-chat",
                           api_key="deepseek-env-key", evaluator_model_id="deepseek-chat")
    profiles = ModelConnections(defaults, include_environment=True)
    public = profiles.public()
    assert "env-key" not in str(public)
    assert any(item["provider"] == "openai" and item["has_api_key"] for item in public["profiles"])
    body = ModelConnection(provider="openai", model_id="my-model",
                           base_url="https://example.org/proxy/v1/chat/completions")
    cfg = profiles.config_for(body)
    assert cfg.api_key == "openai-env-key" and cfg.evaluator_model_id is None
    assert not profiles.key_for(body.model_copy(update={"base_url": "https://example.org/elsewhere"}))
    profiles.save(body)
    assert "env-key" not in profiles.path.read_text()
    assert ModelConnections(defaults, include_environment=True).startup_config().api_key == "openai-env-key"
