"""Tests for componentized CompactionEngine and MemoryEngine protocols, decorators, and host wiring."""
from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage

from backend.app.agent.config import AstraConfig
from backend.app.agent.engines.compaction import (
    ARCHIVE_PREFIX,
    PERSISTED_MARKER,
    CompactionContext,
    CompactionEngine,
    HistorySummaryStage,
    InMemorySpillStore,
    NoOpTranscriptArchiver,
    StageSpec,
    WeightedTokenEstimator,
    register_compaction_stage,
    unregister_compaction_stage,
)
from backend.app.agent.engines.memory import (
    InMemoryMemoryRepository,
    KeywordMemoryRetriever,
    LLMMemoryConsolidator,
    LLMMemoryExtractor,
    LLMRerankRetriever,
    MemoryEngine,
    TurnCachedRetriever,
    parse_frontmatter,
)
from backend.app.agent.host import AstraRuntime
from backend.app.infra.llm import ScriptedChatModel
from backend.app.main import create_app


class _TaggingStage:
    name = "custom_tagger"

    def __init__(self) -> None:
        self.ran = 0

    async def apply(self, messages: list[BaseMessage], ctx: CompactionContext) -> list[BaseMessage]:
        self.ran += 1
        return list(messages)


async def test_compaction_pipeline_stages_reserved_budget_estimators_and_profiles(tmp_path: Path) -> None:
    spill = InMemorySpillStore(head_chars=120, tail_chars=60)
    comp = CompactionEngine(
        tmp_path,
        context_limit=2400,
        persist_threshold=1000,
        keep_recent_tool_results=1,
        spill_store=spill,
    )

    # 1. Custom stage registration & removal + disk-free InMemorySpillStore
    custom = _TaggingStage()
    comp.register_stage(custom, index=0)
    msgs: list[BaseMessage] = [
        HumanMessage(content="Analyze logs"),
        AIMessage(content="", tool_calls=[{"id": "t1", "name": "read_file", "args": {"path": "a.log"}}]),
        ToolMessage(content="LINE_A\n" + ("X" * 1300), tool_call_id="t1", name="read_file"),
        AIMessage(content="", tool_calls=[{"id": "t2", "name": "read_file", "args": {"path": "b.log"}}]),
        ToolMessage(content="LINE_B\n" + ("Y" * 500), tool_call_id="t2", name="read_file"),
    ]
    after_spill, mutated = await comp.prepare_messages(msgs, active_request="Analyze logs")
    assert custom.ran == 1
    assert mutated is True
    assert str(after_spill[2].content).startswith(PERSISTED_MARKER)
    assert len(spill.items) == 1
    assert not (tmp_path / ".task_outputs").exists()

    # Without reserved_budget, size (~850 chars) is well under context_limit=2400 -> older tool output is NOT micro-compacted yet
    assert not str(after_spill[2].content).startswith("[compacted tool_result")

    # 2. With reserved_budget=1900 (effective_limit=500), Stage 3 micro-compacts older tool output t1 while protecting recent t2!
    after_reserved, mutated_res = await comp.prepare_messages(
        after_spill, active_request="Analyze logs", reserved_budget=1900
    )
    assert mutated_res is True
    assert str(after_reserved[2].content).startswith("[compacted tool_result")
    assert "LINE_B" in str(after_reserved[4].content)

    # 3. Strategy swap: WeightedTokenEstimator changes instance estimate_size while class-level default stays intact
    token_comp = CompactionEngine(
        tmp_path,
        estimator=WeightedTokenEstimator(),
        context_limit=5000,
    )
    sample = [HumanMessage(content="这是一段用于验证分词近似预算估算器的中文测试文本" * 4)]
    assert token_comp.estimate_size(sample) < CompactionEngine.estimate_size(sample)

    # 4. Profile factories: `fast_no_llm` omits LLM HistorySummaryStage; `off` disables stages and `compact` tool
    summary_llm = ScriptedChatModel(responses=[AIMessage(content="Should never be called")])
    fast = CompactionEngine.from_profile(
        "fast_no_llm", tmp_path, model=summary_llm, context_limit=300, keep_recent_tool_results=0
    )
    assert all(not isinstance(s, HistorySummaryStage) for s in fast.stages)
    fast_out, _ = await fast.prepare_messages(msgs)
    assert len(summary_llm.calls) == 0
    assert not str(fast_out[0].content).startswith(ARCHIVE_PREFIX)

    off = CompactionEngine.from_profile("off", tmp_path)
    assert off.stages == ()
    assert off.build_compact_tool() is None
    off_out, off_mut = await off.prepare_messages(msgs)
    assert off_mut is False and off_out == msgs


async def test_memory_components_turn_cache_modes_inmemory_repo_and_crlf_frontmatter(tmp_path: Path) -> None:
    # 1. CRLF + embedded `---` inside YAML frontmatter round-trips cleanly
    rendered = (
        "---\r\n"
        "name: Rule --- Header\r\n"
        "description: 'Contains --- delimiter safely'\r\n"
        "type: project\r\n"
        "---\r\n\r\n"
        "Body line 1 --- Body line 2\r\n"
    )
    meta, body = parse_frontmatter(rendered)
    assert meta["name"] == "Rule --- Header"
    assert meta["description"] == "Contains --- delimiter safely"
    assert body == "Body line 1 --- Body line 2\r\n"

    # 2. TurnCachedRetriever decorator eliminates duplicate LLM selection calls within a multi-tool turn
    llm = ScriptedChatModel(
        responses=[
            AIMessage(content="[1]"),
            AIMessage(content="[2]"),
            AIMessage(content="[0]"),
        ]
    )
    repo = InMemoryMemoryRepository(tmp_path)
    mem = MemoryEngine(tmp_path, model=llm, repository=repo)
    mem.write_record("Pytest Convention", "user", "Run pytest -q", "Always use pytest -q.")
    mem.write_record("DB ReadOnly", "project", "PostgreSQL read-only account", "Use report_reader role.")
    assert not (tmp_path / ".memory").exists()  # InMemoryMemoryRepository touches zero disk files!

    assert isinstance(mem.retriever, TurnCachedRetriever)
    turn_messages: list[BaseMessage] = [HumanMessage(content="How should I run pytest tests?")]
    for step in range(5):
        turn_messages_loop = [
            *turn_messages,
            AIMessage(content="", tool_calls=[{"id": f"c{step}", "name": "glob", "args": {"pattern": "*.py"}}]),
            ToolMessage(content="test_a.py", tool_call_id=f"c{step}", name="glob"),
        ]
        recalled = await mem.recall_context(turn_messages_loop)
        assert "pytest -q" in recalled

    # 5 recall_context() calls in the same user turn -> ONLY 1 LLM invocation (4 cache hits)!
    assert len(llm.calls) == 1
    assert mem.retriever.misses == 1
    assert mem.retriever.hits == 4

    # Writing a new memory increments repo.revision -> invalidates cache automatically on next recall!
    mem.write_record("Lint Rule", "feedback", "Run vue-tsc", "Run npm run build before finishing.")
    await mem.recall_context(turn_messages)
    assert len(llm.calls) == 2

    # A brand-new user prompt changes query_hash -> triggers fresh LLM selection
    await mem.recall_context([*turn_messages, HumanMessage(content="Check PostgreSQL database stats")])
    assert len(llm.calls) == 3

    # 3. `keyword` mode performs zero-LLM lexical retrieval; `off` mode performs zero I/O and zero LLM calls
    kw_llm = ScriptedChatModel(responses=[])
    kw_mem = MemoryEngine.from_mode("keyword", tmp_path / "kw_ws", model=kw_llm)
    kw_mem.write_record("Docker Deploy", "project", "Compose deployment guide", "Use docker compose up -d.")
    kw_recalled = await kw_mem.recall_context([HumanMessage(content="help with docker deployment")])
    assert "docker compose up -d" in kw_recalled
    assert len(kw_llm.calls) == 0

    off_ws = tmp_path / "off_ws"
    off_mem = MemoryEngine.from_mode("off", off_ws, model=kw_llm)
    assert await off_mem.extract_from_turn([HumanMessage(content="Remember everything")]) == 0
    assert await off_mem.recall_context([HumanMessage(content="Remember everything")]) == ""
    assert not (off_ws / ".memory").exists()


async def test_runtime_model_propagation_and_teammate_lightweight_compaction(tmp_path: Path) -> None:
    initial_worker = ScriptedChatModel(responses=[AIMessage(content="ok")])
    rt = AstraRuntime(
        AstraConfig(workspace=tmp_path, memory_mode="hybrid", compaction_mode="full"),
        worker_model=initial_worker,
    )
    try:
        # 1. Verify model setter propagates into all inner memory & compaction components
        replacement_model = ScriptedChatModel(
            responses=[
                AIMessage(
                    content=json.dumps(
                        [
                            {
                                "name": "Switched Model Fact",
                                "type": "project",
                                "scope": "persistent",
                                "description": "Extracted after model hot-swap",
                                "body": "Hot-swapped model works across components.",
                            }
                        ]
                    )
                )
            ]
        )
        rt.memory.model = replacement_model
        rt.compaction.model = replacement_model

        assert isinstance(rt.memory.retriever, TurnCachedRetriever)
        assert isinstance(rt.memory.retriever.inner, LLMRerankRetriever)
        assert rt.memory.retriever.inner.model is replacement_model
        assert isinstance(rt.memory.extractor, LLMMemoryExtractor)
        assert rt.memory.extractor.model is replacement_model
        assert isinstance(rt.memory.consolidator, LLMMemoryConsolidator)
        assert rt.memory.consolidator.model is replacement_model
        summary_stage = next(s for s in rt.compaction.stages if isinstance(s, HistorySummaryStage))
        assert summary_stage.model is replacement_model

        stored = await rt.memory.extract_from_turn([HumanMessage(content="Save fact via swapped model")])
        assert stored == 1
        assert len(replacement_model.calls) == 1

        # 2. Verify teammate has lightweight `fast_no_llm` compaction wired
        assert rt.team.compaction_engine is not None
        assert rt.team.compaction_engine.profile == "fast_no_llm"
    finally:
        await rt.aclose()

    # 3. Verify `compaction_mode='off'` omits `compact` from assembled runtime tools
    rt_off = AstraRuntime(
        AstraConfig(workspace=tmp_path / "no_compact", compaction_mode="off", memory_mode="off"),
        worker_model=ScriptedChatModel(responses=[]),
    )
    try:
        tool_names = {t.name for t in rt_off._base_tools}
        assert "compact" not in tool_names
        assert "todo_write" in tool_names
        assert rt_off.team.compaction_engine is None
    finally:
        await rt_off.aclose()


def test_web_context_settings_api_hot_apply_persistence_registry_and_memory_crud(tmp_path: Path) -> None:
    cfg = AstraConfig(workspace=tmp_path, api_key="test-key", model_id="mock-model")
    aux_llm = ScriptedChatModel(
        responses=[
            AIMessage(
                content=json.dumps(
                    [
                        {
                            "name": "Unified Deployment Rule",
                            "type": "project",
                            "description": "Consolidated Docker Compose deployment instruction",
                            "body": "Always deploy with `docker compose up -d --build`.",
                        }
                    ]
                )
            )
        ]
    )

    def make_runtime(c: AstraConfig) -> AstraRuntime:
        return AstraRuntime(
            c,
            worker_model=ScriptedChatModel(responses=[AIMessage(content="ok")]),
            aux_model=aux_llm,
        )

    register_compaction_stage(
        StageSpec(
            name="plugin_audit_tagger",
            label="Stage X · 插件审计标记",
            description="动态注册的自定义流水线阶段测试",
            order=35,
            requires_llm=False,
            default_enabled=False,
            factory=lambda _eng: _TaggingStage(),
        )
    )
    try:
        app = create_app(cfg, runtime_factory=make_runtime)
        with TestClient(app, base_url="http://127.0.0.1:8000", client=("127.0.0.1", 50000)) as client:
            # 1. GET /api/v1/context-settings exposes dynamic catalog (including newly registered plugin stage)
            res = client.get("/api/v1/context-settings")
            assert res.status_code == 200
            payload = res.json()
            stage_names = [s["name"] for s in payload["catalog"]["compaction"]["stages"]]
            assert "plugin_audit_tagger" in stage_names
            assert (
                stage_names.index("micro_compact_tools")
                < stage_names.index("plugin_audit_tagger")
                < stage_names.index("proportional_fit_tools")
            )
            assert payload["settings"]["compaction"]["profile"] == "full"
            assert payload["settings"]["memory"]["mode"] == "hybrid"
            assert payload["stats"]["compact_tool_bound"] is True

            # 2. POST /api/v1/context-settings hot-swaps active runtime strategies & persists `.agent/context-settings.json`
            updated_body = {
                "compaction": {
                    "profile": "custom",
                    "stages": {
                        "large_output_spill": True,
                        "archive_snip": False,
                        "micro_compact_tools": True,
                        "plugin_audit_tagger": True,
                        "proportional_fit_tools": True,
                        "history_summary": False,
                    },
                    "estimator": "weighted_token",
                    "spill_store": "in_memory",
                    "archiver": "noop",
                    "context_limit": 24000,
                    "persist_threshold": 8000,
                    "keep_recent_tool_results": 2,
                    "teammate_compaction": False,
                },
                "memory": {
                    "mode": "keyword",
                    "repository": "markdown",
                    "enable_turn_cache": False,
                    "filters": {
                        "persistent_scope": True,
                        "temporary_marker": False,
                        "duplicate_content": True,
                    },
                    "recall_char_limit": 12000,
                    "consolidate_threshold": 10,
                },
            }
            save_res = client.post("/api/v1/context-settings", json=updated_body)
            assert save_res.status_code == 200
            saved = save_res.json()
            assert saved["settings"]["compaction"]["profile"] == "custom"
            assert (tmp_path / ".agent" / "context-settings.json").is_file()

            rt: AstraRuntime = app.state.chat.runtime
            assert isinstance(rt.compaction.estimator, WeightedTokenEstimator)
            assert isinstance(rt.compaction.spill_store, InMemorySpillStore)
            assert isinstance(rt.compaction.archiver, NoOpTranscriptArchiver)
            assert [s.name for s in rt.compaction.stages] == [
                "large_output_spill",
                "micro_compact_tools",
                "custom_tagger",
                "proportional_fit_tools",
            ]
            assert rt.team.compaction_engine is None
            assert rt.memory.mode == "keyword"
            assert isinstance(rt.memory.retriever, KeywordMemoryRetriever)
            assert len(rt.memory.filter_chain.filters) == 2

            # 3. Memory records inspection, deletion, forced consolidation (< consolidate_threshold=10), and cache clear
            rt.memory.write_record("Deploy A", "project", "Docker deploy v1", "Run docker compose up.")
            rt.memory.write_record("Deploy B", "project", "Docker deploy v2", "Run docker compose up -d --build.")
            rt.memory.write_record("Temp Note", "user", "Obsolete note", "Delete me.")

            list_res = client.get("/api/v1/memory/records")
            assert list_res.status_code == 200
            records = list_res.json()["records"]
            assert len(records) == 3
            temp_fname = next(r["filename"] for r in records if r["name"] == "Temp Note")

            del_res = client.post("/api/v1/memory/delete", json={"filename": temp_fname})
            assert del_res.status_code == 200
            assert del_res.json()["deleted"] is True
            assert del_res.json()["stats"]["memory"]["record_count"] == 2

            cons_res = client.post("/api/v1/memory/consolidate", json={})
            assert cons_res.status_code == 200
            assert cons_res.json()["consolidated"] == 1
            assert len(cons_res.json()["records"]) == 1
            assert cons_res.json()["records"][0]["name"] == "Unified Deployment Rule"

            clear_res = client.post("/api/v1/memory/cache/clear", json={})
            assert clear_res.status_code == 200
            assert clear_res.json()["cleared"] is True

        # 4. Restarting a fresh FastAPI app automatically loads `.agent/context-settings.json` onto the new runtime
        app_restarted = create_app(cfg, runtime_factory=make_runtime)
        with TestClient(app_restarted, base_url="http://127.0.0.1:8000", client=("127.0.0.1", 50000)) as client2:
            rt2: AstraRuntime = app_restarted.state.chat.runtime
            assert isinstance(rt2.compaction.estimator, WeightedTokenEstimator)
            assert rt2.memory.mode == "keyword"
            assert rt2.team.compaction_engine is None

            # 5. Reset restores workspace defaults and removes override file
            reset_res = client2.post("/api/v1/context-settings/reset", json={})
            assert reset_res.status_code == 200
            assert reset_res.json()["settings"]["compaction"]["profile"] == "full"
            assert reset_res.json()["settings"]["memory"]["mode"] == "hybrid"
            assert not (tmp_path / ".agent" / "context-settings.json").exists()
            assert rt2.team.compaction_engine is not None
            assert isinstance(rt2.memory.retriever, TurnCachedRetriever)
    finally:
        unregister_compaction_stage("plugin_audit_tagger")
