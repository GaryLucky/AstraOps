"""Tests for Cron next-occurrence calculation, human-readable summaries, and lock-free `/api/v1/crons*` endpoints."""
from __future__ import annotations

from datetime import datetime
from pathlib import Path

from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

from backend.app.agent.config import AstraConfig
from backend.app.agent.engines.cron import describe_cron_expression, next_cron_occurrence
from backend.app.agent.host import AstraRuntime
from backend.app.infra.llm import ScriptedChatModel
from backend.app.main import create_app


def test_next_cron_occurrence_and_readable_descriptions() -> None:
    base = datetime(2026, 12, 23, 15, 18, 42)  # Wednesday

    assert next_cron_occurrence("*/5 * * * *", after=base) == datetime(2026, 12, 23, 15, 20)
    assert next_cron_occurrence("0 9 * * *", after=base) == datetime(2026, 12, 24, 9, 0)
    # Next Monday (2026-12-28) at 09:30
    assert next_cron_occurrence("30 9 * * 1", after=base) == datetime(2026, 12, 28, 9, 30)
    # DOM + DOW OR semantics when neither is '*': 25th (Fri) OR Monday -> hits Dec 25 first
    assert next_cron_occurrence("0 10 25 * 1", after=base) == datetime(2026, 12, 25, 10, 0)
    # Leap year Feb 29th (next leap year after 2026 is 2028)
    assert next_cron_occurrence("15 8 29 2 *", after=base) == datetime(2028, 2, 29, 8, 15)
    # Impossible calendar date returns None safely
    assert next_cron_occurrence("0 0 31 2 *", after=base) is None

    assert describe_cron_expression("*/5 * * * *") == "每 5 分钟"
    assert describe_cron_expression("0 * * * *") == "每小时整点"
    assert describe_cron_expression("30 9 * * 1-5") == "每周一至周五 09:30"
    assert describe_cron_expression("0 18 * * 1,3,5") == "每周一、三、五 18:00"


def test_web_cron_api_crud_session_titles_pending_delivery_and_lock_independence(tmp_path: Path) -> None:
    cfg = AstraConfig(workspace=tmp_path, api_key="test-key", model_id="mock-model")

    def make_runtime(c: AstraConfig) -> AstraRuntime:
        return AstraRuntime(c, worker_model=ScriptedChatModel(responses=[AIMessage(content="ok")]))

    app = create_app(cfg, runtime_factory=make_runtime)
    with TestClient(app, base_url="http://127.0.0.1:8000", client=("127.0.0.1", 50000)) as client:
        # Create two sessions and rename one
        s1 = client.post("/api/v1/sessions", json={}).json()["thread_id"]
        s2 = client.post("/api/v1/sessions", json={}).json()["thread_id"]
        client.post("/api/v1/sessions/rename", json={"thread_id": s1, "title": "生产巡检会话"})

        # Pause background worker so fired one-shot job stays in `pending_delivery` for inspection
        service = app.state.chat
        client.portal.call(service.set_worker_paused, True)

        # 1. Invalid cron returns 422 INVALID_CRON
        bad_res = client.post(
            "/api/v1/crons",
            json={"cron": "99 * * * *", "prompt": "Invalid minute", "recurring": True, "thread_id": s1},
        )
        assert bad_res.status_code == 422
        assert bad_res.json()["code"] == "INVALID_CRON"

        # 2. Create a recurring job on s1 and a one-shot job on s2
        r1 = client.post(
            "/api/v1/crons",
            json={"cron": "*/10 * * * *", "prompt": "检查数据库连接池", "recurring": True, "thread_id": s1},
        )
        assert r1.status_code == 200
        job1_id = r1.json()["created_id"]

        r2 = client.post(
            "/api/v1/crons",
            json={"cron": "* * * * *", "prompt": "单次生成日报", "recurring": False, "thread_id": s2},
        )
        assert r2.status_code == 200
        job2_id = r2.json()["created_id"]

        # Trigger tick manually on runtime cron so one-shot job enters pending_delivery + ingress queue
        service.runtime.cron.tick(datetime(2026, 12, 23, 15, 30))

        # 3. Verify GET /api/v1/crons and POST /api/v1/crons/cancel work WITHOUT waiting for `chat._operation` lock!
        async def acquire_op() -> None:
            await service._operation.acquire()

        client.portal.call(acquire_op)
        try:
            listing = client.get("/api/v1/crons")
            assert listing.status_code == 200
            body = listing.json()
            assert body["scheduler_running"] is True
            assert len(body["jobs"]) == 2
            by_id = {item["id"]: item for item in body["jobs"]}

            assert by_id[job1_id]["thread_title"] == "生产巡检会话"
            assert by_id[job1_id]["cron_readable"] == "每 10 分钟"
            assert by_id[job1_id]["next_fire_at"] is not None
            assert by_id[job1_id]["status"] == "active"

            assert by_id[job2_id]["pending_delivery"] is True
            assert by_id[job2_id]["queued_in_ingress"] is True
            assert by_id[job2_id]["next_fire_at"] is None
            assert by_id[job2_id]["status"] == "pending_delivery"

            # Cancel one-shot job while chat operation lock is still held -> cleans disk & ingress queue!
            cancel_res = client.post("/api/v1/crons/cancel", json={"job_id": job2_id})
            assert cancel_res.status_code == 200
            assert len(cancel_res.json()["jobs"]) == 1
            assert not service.runtime.bus.ingress.has_job_event(job2_id)
        finally:
            client.portal.call(service._operation.release)
