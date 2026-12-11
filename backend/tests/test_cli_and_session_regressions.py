"""Regression coverage for CLI input, offline sessions, trace routing and durable reads."""
import asyncio
import io
import json
from pathlib import Path
import sys

from langchain_core.messages import AIMessage
import pytest

from backend.app.agent.config import AstraConfig
from backend.app.agent.engines.bus import AstraBus, IngressBus
from backend.app.agent.engines.cron import CronEngine
from backend.app.agent.host import cli
from backend.app.agent.host.runtime import AstraRuntime
from backend.app.infra.checkpointer import DurableSqliteSaver
from backend.app.infra.llm import ScriptedChatModel


def tool_request(name: str, **args: str) -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": "call_1"}])


@pytest.mark.parametrize(("stdin", "approved", "has_next_line"), [
    ("run\ny\n/status\n/exit\n", True, True),
    ("run\nn\n/status\n/exit\n", False, True),
    ("run\n", False, False),
])
async def test_repl_approval(tmp_path, monkeypatch, capsys, stdin, approved, has_next_line):
    worker = ScriptedChatModel(responses=[
        tool_request("bash", command="echo approved"),
        AIMessage(content="finished"),
    ])
    runtime = AstraRuntime(AstraConfig(workspace=tmp_path), worker_model=worker, shell_approval="always")
    answered = []
    resume_interrupt = runtime.resume_interrupt

    async def record_answer(answer, **kwargs):
        answered.append(answer)
        return await resume_interrupt(answer, **kwargs)

    monkeypatch.setattr(runtime, "resume_interrupt", record_answer)
    monkeypatch.setattr(cli, "AstraRuntime", lambda *args, **kwargs: runtime)
    monkeypatch.setattr(
        AstraConfig, "from_env", lambda **kwargs: AstraConfig(workspace=tmp_path, api_key="test")
    )
    monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))

    assert await asyncio.wait_for(
        cli.async_main(["--workspace", str(tmp_path), "--no-stream", "--no-trace"]), timeout=5
    ) == 0
    assert answered == [approved]
    output = capsys.readouterr().out
    assert "finished" in output
    assert ("worker_tokens=" in output) is has_next_line


async def test_list_sessions_offline(tmp_path, monkeypatch, capsys):
    worker = ScriptedChatModel(responses=[
        AIMessage(content="first saved reply"),
        tool_request("bash", command="echo approved"),
    ])
    runtime = AstraRuntime(AstraConfig(workspace=tmp_path), worker_model=worker, shell_approval="always")
    try:
        await runtime.submit("first request", thread_id="earlier")
        assert (await runtime.submit("needs approval", thread_id="later")).status == "interrupted"
    finally:
        await runtime.aclose()

    def unexpected_initialization(*args, **kwargs):
        pytest.fail("Offline listing initialized model configuration or runtime")

    monkeypatch.setattr(AstraConfig, "from_env", unexpected_initialization)
    monkeypatch.setattr(cli, "AstraRuntime", unexpected_initialization)
    monkeypatch.setattr(DurableSqliteSaver, "_load_from_disk", unexpected_initialization)
    for key in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "DEEPSEEK_API_KEY"):
        monkeypatch.delenv(key, raising=False)

    path = tmp_path / ".agent" / "checkpoints.sqlite"
    before = path.read_bytes()
    assert await cli.async_main(["--workspace", str(tmp_path), "--list-sessions"]) == 0
    output = capsys.readouterr().out
    assert output.index("later") < output.index("earlier")
    assert "status=interrupted" in output
    assert "first saved reply" in output
    assert path.read_bytes() == before

    absent = tmp_path / "absent"
    assert await cli.async_main(["--workspace", str(absent), "--list-sessions"]) == 0
    assert "no saved sessions" in capsys.readouterr().out
    assert not absent.exists()


@pytest.mark.parametrize("trace_content", [False, True])
async def test_traces_are_isolated_by_session(tmp_path, trace_content):
    worker = ScriptedChatModel(responses=[
        tool_request("write_file", path="sample.txt", content="sample tool content"),
        AIMessage(content="sample response"),
        AIMessage(content="second response"),
    ])
    first, second = "release/2026", "Release/2026"
    runtime = AstraRuntime(
        AstraConfig(workspace=tmp_path), worker_model=worker, default_thread_id=first,
        permission_mode="read_only",
        trace_content=trace_content,
    )
    try:
        assert (await runtime.submit("sample private prompt")).status == "interrupted"
        await runtime.resume_interrupt(True)
        job = runtime.cron.schedule("* * * * *", "sample scheduled prompt", durable=False)
        await runtime.switch_session(second)
        runtime.cron.tick()
        assert job.thread_id == first
        await runtime.submit("second prompt")

        first_path = runtime.tracer.trace_path(first)
        second_path = runtime.tracer.trace_path(second)
        assert first_path.parent == second_path.parent == tmp_path / ".agent" / "traces"
        assert first_path != second_path
        for tid, path in [(first, first_path), (second, second_path)]:
            records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
            assert {record["thread_id"] for record in records} == {tid}
            assert "user.prompt_submit" in {record["topic"] for record in records}
        first_log = first_path.read_text(encoding="utf-8")
        assert '"tool": "write_file"' in first_log
        for content in ("sample private prompt", "sample tool content", "sample response", "sample scheduled prompt"):
            assert (content in first_log) is trace_content

        assert "cron.fired" not in (await runtime.submit("/trace")).reply_text
        first_summary = (await runtime.submit("/trace", thread_id=first)).reply_text
        assert "cron.fired" in first_summary
        assert ("sample private prompt" in first_summary) is trace_content
    finally:
        await runtime.aclose()


def test_denied_durable_read_preserves_data(tmp_path, monkeypatch):
    bus = AstraBus(tmp_path)
    event = bus.ingress.enqueue(kind="external.trigger", content="queued")
    job = CronEngine(tmp_path, bus).schedule("0 8 * * *", "scheduled")
    ingress_path = tmp_path / ".agent" / "ingress_queue.json"
    cron_path = tmp_path / ".scheduled_tasks.json"
    original = {path: path.read_bytes() for path in (ingress_path, cron_path)}
    read_text = Path.read_text
    attempts = []

    def denied(path, *args, **kwargs):
        if path in original:
            attempts.append(path)
            raise PermissionError(f"Simulated sync-drive lock: {path}")
        return read_text(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_text", denied)
        patch.setattr("backend.app.infra.storage.time.sleep", lambda _: None)
        with pytest.raises(PermissionError):
            IngressBus(ingress_path)
        with pytest.raises(PermissionError):
            CronEngine(tmp_path, bus)

    assert attempts.count(ingress_path) == attempts.count(cron_path) == 5
    assert all(path.read_bytes() == data for path, data in original.items())
    assert [item.id for item in IngressBus(ingress_path).lease_pending()] == [event.id]
    assert [item.id for item in CronEngine(tmp_path, bus).list_jobs()] == [job.id]
