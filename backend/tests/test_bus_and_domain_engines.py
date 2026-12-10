"""Unit tests for Bus Engine, Memory, Skills, Compaction, Cron, Locking, and TaskWorktree engines."""
from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
import subprocess

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
import pytest

from backend.app.agent.engines.bus import AstraBus, InterceptVerdict
from backend.app.agent.engines.compaction import ARCHIVE_PREFIX, PERSISTED_MARKER, CompactionEngine
from backend.app.agent.engines.cron import CronEngine, validate_cron_expression
from backend.app.agent.engines.memory import MemoryEngine
from backend.app.agent.engines.skills import SkillEngine
from backend.app.agent.engines.task_worktree import TaskWorktreeEngine
from backend.app.infra.llm import ScriptedChatModel
from backend.app.infra.locking import LockBusyError, file_lock
from backend.app.infra.ui import (
    TerminalUI,
    build_live_markdown_preview,
    split_completed_markdown_blocks,
)


async def test_bus_engine_pubsub_interceptors_ingress_and_mailbox(tmp_path: Path) -> None:
    bus = AstraBus(tmp_path, default_thread_id="t1")

    # 1. EventBus wildcard pub/sub + ordered interceptors
    seen: list[str] = []
    bus.events.subscribe("workflow.*", lambda ev: seen.append(f"{ev.topic}:{ev.payload.get('step')}"))
    await bus.events.apublish("workflow.phase", {"step": "Review"})
    await bus.events.apublish("other.topic", {"step": "Ignored"})
    assert seen == ["workflow.phase:Review"]

    bus.events.register_interceptor(
        "pre_tool_use",
        lambda ctx: InterceptVerdict("confirm", "needs review") if ctx.get("risky") else None,
        priority=50,
    )
    bus.events.register_interceptor(
        "pre_tool_use",
        lambda ctx: InterceptVerdict("deny", "hard block") if ctx.get("forbidden") else None,
        priority=10,
    )
    assert bus.events.run_interceptors("pre_tool_use", {"forbidden": True, "risky": True}).action == "deny"
    assert bus.events.run_interceptors("pre_tool_use", {"risky": True}).action == "confirm"
    assert bus.events.run_interceptors("pre_tool_use", {}).action == "allow"

    # 2. IngressBus lease -> nack rollback -> re-lease -> ack + crash reload
    ev = bus.ingress.enqueue(kind="cron.fired", thread_id="t1", content="run daily audit")
    leased = bus.ingress.lease_pending("t1")
    assert [x.id for x in leased] == [ev.id]
    assert not bus.ingress.has_pending("t1")

    # Simulate crash recovery / nack rollback
    bus.ingress.nack([ev.id])
    assert bus.ingress.has_pending("t1")
    reloaded_bus = AstraBus(tmp_path, default_thread_id="t1")
    leased2 = reloaded_bus.ingress.lease_pending("t1")
    assert len(leased2) == 1 and leased2[0].content == "run daily audit"
    reloaded_bus.ingress.ack([leased2[0].id])
    assert not reloaded_bus.ingress.has_pending("t1")

    # 3. MailboxBus point-to-point + protocol tracking + automatic lead forwarding
    with pytest.raises(ValueError):
        reloaded_bus.mailbox.send("worker1", "../escape", "bad")

    req = reloaded_bus.mailbox.create_protocol_request(
        protocol_type="plan_approval", sender="worker1", target="lead", payload="Step 1, Step 2"
    )
    reloaded_bus.mailbox.send(
        "worker1",
        "lead",
        "Please approve plan",
        msg_type="plan_approval_request",
        metadata={"request_id": req.request_id},
    )
    # Sending to 'lead' automatically enqueues a wakeup on IngressBus!
    assert reloaded_bus.ingress.has_pending("t1")
    inbox = reloaded_bus.mailbox.read_inbox("lead")
    assert len(inbox) == 1 and inbox[0]["from"] == "worker1"


async def test_memory_engine_filtering_store_sync_recall_and_rollback(tmp_path: Path) -> None:
    model = ScriptedChatModel(
        responses=[
            # 1. Extraction response: 1 persistent, 1 temporary (should be filtered out)
            AIMessage(
                content=json.dumps(
                    [
                        {
                            "name": "Preferred Test Runner",
                            "type": "user",
                            "scope": "persistent",
                            "description": "User prefers pytest -q",
                            "body": "Always run pytest -q for verification.",
                        },
                        {
                            "name": "Temp Debug Flag",
                            "type": "project",
                            "scope": "persistent",
                            "description": "Use debug flag for this session only",
                            "body": "Temporary flag for this session.",
                        },
                    ]
                )
            ),
            # 2. Recall catalog selection
            AIMessage(content="[0]"),
            # 3. Malformed consolidation output -> triggers rollback protection
            AIMessage(content="[]"),
        ]
    )
    mem = MemoryEngine(tmp_path, model=model, consolidate_threshold=3)
    stored = await mem.extract_from_turn([HumanMessage(content="Remember I prefer pytest -q")])
    assert stored == 1
    assert "Preferred Test Runner" in mem.read_index()

    # Synced into LangGraph BaseStore
    items = mem.store.search(("memories", "user"))
    assert len(items) == 1
    assert items[0].value["name"] == "Preferred Test Runner"

    recalled = await mem.recall_context([HumanMessage(content="Run tests now")])
    assert "pytest -q" in recalled

    # Add two more records and verify failed consolidation rolls back cleanly
    mem.write_record("Architecture Fact", "project", "Uses LangGraph", "StateGraph based runtime.")
    mem.write_record("Coding Style", "feedback", "Type hints required", "Use Python 3.11+ annotations.")
    with pytest.raises(ValueError):
        await mem.consolidate()
    assert len(mem.list_records()) == 3


async def test_memory_consolidation_restores_documents_after_write_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = ScriptedChatModel(responses=[AIMessage(content=json.dumps([
        {"name": "Merged First", "type": "project", "description": "New note", "body": "New text"},
        {"name": "Merged Second", "type": "project", "description": "New note", "body": "New text"},
    ]))])
    memory = MemoryEngine(tmp_path, model=model, consolidate_threshold=2)
    memory.write_record("First Original", "project", "Original note", "First text")
    memory.write_record("Second Original", "project", "Original note", "Second text")
    before = {path.name: path.read_bytes() for path in memory.memory_dir.glob("*.md")}
    write_text = Path.write_text

    def fail_second_replacement(path: Path, *args, **kwargs):
        if path.name == "merged-second.md":
            assert (path.parent / "merged-first.md").is_file()
            assert not (path.parent / "first-original.md").exists()
            raise OSError("simulated consolidation write failure")
        return write_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", fail_second_replacement)
    with pytest.raises(OSError, match="simulated consolidation write failure"):
        await memory.consolidate()

    assert {path.name: path.read_bytes() for path in memory.memory_dir.glob("*.md")} == before
    assert {item.key for item in memory.store.search(("memories", "project"))} == {
        "first-original.md", "second-original.md",
    }


def test_skill_and_cron_and_locking_engines(tmp_path: Path) -> None:
    # Locking
    lock_file = tmp_path / "test.lock"
    with file_lock(lock_file, non_blocking=True):
        # Re-entrant within the same thread works
        with file_lock(lock_file, non_blocking=True):
            assert lock_file.exists()

    # Skills
    skill_dir = tmp_path / "skills" / "code-review"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: code-review\ndescription: Thorough security and correctness review\n---\n\nCheck SQLi and XSS.\n",
        encoding="utf-8",
    )
    skills = SkillEngine(tmp_path)
    assert "code-review" in skills.format_catalog()
    assert "Check SQLi and XSS." in skills.load_skill("code-review")

    # Cron
    bus = AstraBus(tmp_path)
    cron = CronEngine(tmp_path, bus)
    with pytest.raises(ValueError):
        validate_cron_expression("99 * * * *")
    job = cron.schedule("*/15 9 * * 1-5", "Check CI health", durable=True)
    dt = datetime(2026, 12, 9, 9, 30)  # Wednesday 09:30
    fired = cron.tick(dt)
    assert len(fired) == 1 and fired[0].id == job.id
    # Calling tick again in the same minute does not duplicate
    assert cron.tick(dt) == []
    assert bus.ingress.has_pending("default")


async def test_compaction_engine_5_tiers_preserve_tool_pairing(tmp_path: Path) -> None:
    summarizer = ScriptedChatModel(
        responses=[AIMessage(content="Modified app.py and ran pytest with exit_code=0.")]
    )
    comp = CompactionEngine(
        tmp_path,
        model=summarizer,
        context_limit=1200,
        persist_threshold=500,
        keep_recent_tool_results=1,
    )

    huge_output = "A" * 900
    messages = [
        HumanMessage(content="Refactor app.py"),
        AIMessage(
            content="",
            tool_calls=[{"id": "tc_1", "name": "read_file", "args": {"path": "app.py"}}],
        ),
        ToolMessage(content=huge_output, tool_call_id="tc_1", name="read_file"),
        AIMessage(
            content="",
            tool_calls=[{"id": "tc_2", "name": "bash", "args": {"command": "pytest"}}],
        ),
        ToolMessage(content="exit_code=0\n" + ("B" * 400), tool_call_id="tc_2", name="bash"),
        AIMessage(content="Tests passed."),
    ]

    # Tier 1 spills tc_1 output to disk
    spilled = comp.persist_large_outputs(messages)
    assert isinstance(spilled[2], ToolMessage)
    assert str(spilled[2].content).startswith(PERSISTED_MARKER)
    assert list((tmp_path / ".task_outputs" / "tool-results").glob("*.txt"))

    # Tier 3 micro-compacts older tool outputs while keeping recent tool result intact
    tier3, mutated3 = await comp.prepare_messages(messages, active_request="Refactor app.py")
    assert mutated3 is True
    assert "[compacted tool_result" in str(tier3[2].content)

    # Tier 5 triggers full transcript archival + summarization when under tight limit
    comp.context_limit = 450
    processed, mutated = await comp.prepare_messages(messages, active_request="Refactor app.py")
    assert mutated is True
    assert str(processed[0].content).startswith(ARCHIVE_PREFIX)
    # Ensure no orphan ToolMessage exists at the start of tail
    for idx, msg in enumerate(processed):
        if isinstance(msg, ToolMessage):
            assert idx > 0 and isinstance(processed[idx - 1], AIMessage)
    assert list((tmp_path / ".transcripts").glob("*.jsonl"))


def test_task_worktree_dag_cycle_and_gate_decoupling(tmp_path: Path) -> None:
    bus = AstraBus(tmp_path)
    events_seen: list[str] = []
    bus.events.subscribe("task.*", lambda ev: events_seen.append(ev.topic))

    gate_locked = True
    tasks = TaskWorktreeEngine(
        tmp_path,
        event_bus=bus.events,
        can_complete_gate=lambda owner, _t: (not gate_locked, f"Plan required for {owner}"),
    )
    t1 = tasks.create_task("Design schema")
    t2 = tasks.create_task("Implement API")
    tasks.update_task(t2.id, add_blocked_by=[t1.id])

    # Cycle detection: t1 cannot depend on t2
    with pytest.raises(ValueError, match="cycle"):
        tasks.update_task(t1.id, add_blocked_by=[t2.id])

    # Blocked task cannot be claimed yet
    with pytest.raises(ValueError, match="blocked"):
        tasks.claim_task(t2.id, "alice")

    tasks.claim_task(t1.id, "alice")
    # Plan gate blocks premature completion
    with pytest.raises(PermissionError, match="Plan required"):
        tasks.complete_task(t1.id, "alice")

    gate_locked = False
    tasks.complete_task(t1.id, "alice")
    # Now t2 is unblocked
    claimed = tasks.claim_task(t2.id, "alice")
    assert claimed.status == "in_progress"
    assert "task.created" in events_seen and "task.assignment_changed" in events_seen
    _ = LockBusyError


def test_task_worktree_git_lifecycle(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(
        [
            "git", "-c", "user.name=AstraOps Test", "-c", "user.email=test@example.invalid",
            "-c", "commit.gpgsign=false", "commit", "-q", "--allow-empty", "-m", "Initial commit",
        ],
        cwd=tmp_path, check=True, capture_output=True,
    )
    bus = AstraBus(tmp_path)
    events = []
    bus.events.subscribe("worktree.created", lambda event: events.append(event.payload))
    tasks = TaskWorktreeEngine(tmp_path, event_bus=bus.events)
    task = tasks.create_task("Verify worktree")
    tasks.claim_task(task.id, "alice")

    path = tasks.create_worktree("lifecycle", task.id)
    assert path == tmp_path.resolve() / ".worktrees" / "lifecycle"
    assert (path / ".git").is_file()
    assert tasks.load_task(task.id).worktree == "lifecycle"
    assert tasks.cwd_for_owner("alice") == path
    assert events == [{"name": "lifecycle", "task_id": task.id, "path": str(path)}]
    with pytest.raises(RuntimeError, match="still in progress"):
        tasks.remove_worktree("lifecycle")

    tasks.complete_task(task.id, "alice")
    assert tasks.cwd_for_owner("alice") == tmp_path.resolve()
    assert tasks.remove_worktree("lifecycle") == "Removed worktree 'lifecycle'"
    assert not path.exists()


def test_incremental_markdown_block_splitter_and_live_preview(tmp_path: Path) -> None:
    stream_sample = (
        "## 1. Overview\n\n"
        "| Col | Val |\n|---|---|\n| A | 1 |\n\n"
        "```python\ndef demo():\n\n    return 42\n```\n\n"
        "Final **bold** tail"
    )
    done, rem = split_completed_markdown_blocks(stream_sample)
    # Heading, entire table, and entire fenced code block (despite internal blank line!) commit cleanly
    assert len(done) == 3
    assert done[0] == "## 1. Overview"
    assert "| A | 1 |" in done[1]
    assert "def demo():\n\n    return 42" in done[2]
    assert rem == "Final **bold** tail"

    # Unclosed code fence auto-closes for live syntax highlighting
    unclosed_code = "```python\ndef add(x, y):\n    return x + y"
    preview = build_live_markdown_preview(unclosed_code)
    assert preview.endswith("```")

    # Simulate token-by-token bus streaming into TerminalUI without error
    bus = AstraBus(tmp_path)
    ui = TerminalUI(enable_streaming=True)
    ui.attach_bus(bus.events)
    try:
        bus.events.publish("user.prompt_submit", {"query": "test"})
        bus.events.publish("llm.stream_start", {"turn": 1}, ephemeral=True)
        for ch_idx in range(0, len(stream_sample), 7):
            bus.events.publish(
                "llm.stream_delta",
                {"turn": 1, "delta": stream_sample[ch_idx : ch_idx + 7]},
                ephemeral=True,
            )
        bus.events.publish("llm.stream_end", {"turn": 1}, ephemeral=True)
    finally:
        ui.detach_bus()
