"""Regression coverage for failed durable writes and scheduler recovery."""
import asyncio
from datetime import datetime
import json

import pytest

from backend.app.agent.config import AstraConfig
from backend.app.agent.engines.bus import AstraBus, IngressBus
from backend.app.agent.engines.cron import CronEngine
from backend.app.agent.host.runtime import AstraRuntime
from backend.app.infra.llm import ScriptedChatModel


def fail_write(*args, **kwargs):
    raise PermissionError("Simulated failure writing durable state")


@pytest.mark.parametrize("operation", ["enqueue", "lease", "ack", "nack"])
def test_ingress_failed_write_keeps_previous_state(tmp_path, monkeypatch, operation):
    path = tmp_path / "queue.json"
    bus = IngressBus(path)
    old = bus.enqueue(kind="external.trigger", content="first")
    if operation in {"ack", "nack"}:
        bus.lease_pending()
    trailing = bus.enqueue(kind="external.trigger", content="second", thread_id="other")
    before = path.read_bytes()
    operations = {
        "enqueue": lambda: bus.enqueue(kind="external.trigger", content="another"),
        "lease": bus.lease_pending,
        "ack": lambda: bus.ack([old.id]),
        "nack": lambda: bus.nack([old.id]),
    }
    with monkeypatch.context() as patch:
        patch.setattr("backend.app.infra.storage.os.replace", fail_write)
        with pytest.raises(PermissionError):
            operations[operation]()

    assert path.read_bytes() == before
    assert list(tmp_path.glob(".tmp-*.json")) == []
    assert bus.has_pending("default") is (operation in {"enqueue", "lease"})
    assert bus.has_pending("other")
    result = operations[operation]()
    rows = json.loads(path.read_bytes())
    if operation == "enqueue":
        assert [row["id"] for row in rows] == [old.id, trailing.id, result.id]
    elif operation == "ack":
        assert [row["id"] for row in rows] == [trailing.id]
    else:
        assert [row["id"] for row in rows] == [old.id, trailing.id]
        assert rows[0]["status"] == ("inflight" if operation == "lease" else "pending")


async def test_cron_polling_recovers_from_one_failed_write(tmp_path, monkeypatch, caplog):
    bus = AstraBus(tmp_path)
    cron = CronEngine(tmp_path, bus)
    first = cron.schedule("* * * * *", "first", durable=False)
    second = cron.schedule("* * * * *", "second", durable=False)
    now = datetime(2026, 12, 10, 10, 30)
    tick = cron.tick
    enqueue = bus.ingress.enqueue
    seen = []
    recovered = asyncio.Event()

    def enqueue_with_failure(**kwargs):
        if not seen:
            seen.append("failed")
            fail_write()
        event = enqueue(**kwargs)
        seen.append(event.metadata["job_id"])
        if first.id in seen:
            recovered.set()
        return event

    monkeypatch.setattr(bus.ingress, "enqueue", enqueue_with_failure)
    monkeypatch.setattr(cron, "tick", lambda: tick(now))
    cron.start(poll_seconds=0.01)
    try:
        await asyncio.wait_for(recovered.wait(), timeout=2)
        assert tick(now) == []
    finally:
        await cron.stop()
    assert seen == ["failed", second.id, first.id]
    assert "Could not persist Cron job" in caplog.text
    persisted = IngressBus(tmp_path / ".agent" / "ingress_queue.json").lease_pending()
    assert [event.metadata["job_id"] for event in persisted] == [second.id, first.id]


def test_cron_schedule_and_cancel_fail_without_mutating_jobs(tmp_path, monkeypatch):
    bus = AstraBus(tmp_path)
    cron = CronEngine(tmp_path, bus)
    first = cron.schedule("* * * * *", "first")
    with monkeypatch.context() as patch:
        patch.setattr("backend.app.agent.engines.cron.engine.atomic_write_json", fail_write)
        with pytest.raises(PermissionError):
            cron.schedule("* * * * *", "second")
        with pytest.raises(PermissionError):
            cron.cancel(first.id)
    assert cron.list_jobs() == CronEngine(tmp_path, bus).list_jobs() == [first]
    assert cron.cancel(first.id)
    assert CronEngine(tmp_path, bus).list_jobs() == []


async def test_runtime_closes_other_resources_after_cron_error(tmp_path, monkeypatch):
    runtime = AstraRuntime(AstraConfig(workspace=tmp_path), worker_model=ScriptedChatModel(responses=[]))
    cleaned = []
    close_saver = runtime.checkpointer.close
    runtime.acquire_workspace_lock()

    async def failed_stop():
        raise RuntimeError("simulated Cron task crash")

    def close_database():
        close_saver()
        cleaned.append("checkpointer")

    monkeypatch.setattr(runtime.cron, "stop", failed_stop)
    monkeypatch.setattr(runtime.background, "stop_all", lambda: cleaned.append("background"))
    monkeypatch.setattr(runtime.mcp, "close_all", lambda: cleaned.append("mcp"))
    monkeypatch.setattr(runtime.checkpointer, "close", close_database)
    with pytest.raises(RuntimeError, match="Cron task crash"):
        await runtime.aclose()
    assert cleaned == ["background", "mcp", "checkpointer"]
    assert not runtime._lock_held


def test_cron_persists_last_fired_minute_and_acknowledges_one_shot_jobs(tmp_path):
    bus = AstraBus(tmp_path)
    cron = CronEngine(tmp_path, bus)
    one_shot = cron.schedule("51 20 10 12 *", "rename file once", recurring=False, durable=True)
    recurring = cron.schedule("51 20 * * *", "daily report", recurring=True, durable=True)
    target_dt = datetime(2026, 12, 10, 20, 51)

    fired = cron.tick(target_dt)
    assert [job.id for job in fired] == [one_shot.id, recurring.id]

    # Reloading CronEngine in the same minute must NOT re-fire either job
    reloaded = CronEngine(tmp_path, AstraBus(tmp_path))
    assert reloaded.tick(target_dt) == []
    assert reloaded.count_for_thread("default") == 2

    # Once the model turn acknowledges the one-shot job, it is removed from disk
    reloaded.acknowledge([one_shot.id, recurring.id])
    assert [job.id for job in reloaded.list_jobs()] == [recurring.id]
    assert [job.id for job in CronEngine(tmp_path, AstraBus(tmp_path)).list_jobs()] == [recurring.id]
