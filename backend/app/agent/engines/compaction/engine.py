"""CompactionEngine: 5-tier context governance operating on LangChain BaseMessage lists."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import time

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import (
    BaseMessage,
    HumanMessage,
    ToolMessage,
)

from backend.app.agent.engines.bus.events import EventBus
from backend.app.infra.text import extract_message_text, render_message_for_transcript

ARCHIVE_PREFIX = "[Context Summary Archive]"
PERSISTED_MARKER = "[Persisted large tool output:"


class CompactionEngine:
    """Implements AITrace's 5-tier context compaction while preserving tool_call/ToolMessage pairs.

    Tiers:
    1. Large output disk spill (`persist_large_outputs`) -> `.task_outputs/tool-results/`
    2. Old archive marker pruning (`snip_compact`)
    3. Older tool result micro-compaction (`micro_compact`, preserving recent N tool results)
    4. Proportional recent tool result fitting (`fit_tool_results`)
    5. Transcript archival + LLM history summarization (`compact_history` & `reactive_compact`)
    """

    def __init__(
        self,
        workspace: Path,
        *,
        model: BaseChatModel | None = None,
        event_bus: EventBus | None = None,
        context_limit: int = 50000,
        persist_threshold: int = 30000,
        keep_recent_tool_results: int = 3,
    ) -> None:
        self.workspace = workspace.resolve()
        self.transcripts_dir = self.workspace / ".transcripts"
        self.tool_results_dir = self.workspace / ".task_outputs" / "tool-results"
        self.model = model
        self.event_bus = event_bus
        self.context_limit = context_limit
        self.persist_threshold = persist_threshold
        self.keep_recent_tool_results = keep_recent_tool_results

    @staticmethod
    def estimate_size(messages: list[BaseMessage]) -> int:
        total = 0
        for msg in messages:
            total += len(render_message_for_transcript(msg)) + 16
        return total

    def _persist_single_output(self, tool_call_id: str, content: str) -> str:
        self.tool_results_dir.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256(f"{tool_call_id}:{len(content)}".encode()).hexdigest()[:12]
        safe_id = "".join(c for c in tool_call_id if c.isalnum() or c in "-_")[:32] or "tool"
        out_path = self.tool_results_dir / f"{safe_id}_{digest}.txt"
        out_path.write_text(content, encoding="utf-8")
        rel = out_path.relative_to(self.workspace)
        head = content[:1200]
        tail = content[-600:] if len(content) > 1800 else ""
        return (
            f"{PERSISTED_MARKER} {rel} ({len(content)} chars)]\n"
            f"--- HEAD ---\n{head}\n"
            + (f"--- TAIL ---\n{tail}\n" if tail else "")
        )

    def persist_large_outputs(self, messages: list[BaseMessage]) -> list[BaseMessage]:
        """Tier 1: Spill any ToolMessage exceeding `persist_threshold` chars to disk."""
        updated: list[BaseMessage] = []
        for msg in messages:
            if isinstance(msg, ToolMessage):
                txt = extract_message_text(msg)
                if len(txt) > self.persist_threshold and not txt.startswith(PERSISTED_MARKER):
                    preview = self._persist_single_output(msg.tool_call_id, txt)
                    updated.append(
                        msg.model_copy(update={"content": preview})
                    )
                    continue
            updated.append(msg)
        return updated

    def snip_compact(self, messages: list[BaseMessage]) -> list[BaseMessage]:
        """Tier 2: If multiple archive summaries exist, drop everything before the newest archive."""
        last_archive_idx = -1
        for idx, msg in enumerate(messages):
            if isinstance(msg, HumanMessage) and extract_message_text(msg).startswith(ARCHIVE_PREFIX):
                last_archive_idx = idx
        if last_archive_idx > 0:
            return list(messages[last_archive_idx:])
        return list(messages)

    def micro_compact(self, messages: list[BaseMessage], target_chars: int) -> list[BaseMessage]:
        """Tier 3: Compact older ToolMessages while leaving the N newest ToolMessages untouched."""
        tool_indices = [i for i, m in enumerate(messages) if isinstance(m, ToolMessage)]
        protected = set(tool_indices[-self.keep_recent_tool_results :]) if self.keep_recent_tool_results > 0 else set()
        out = list(messages)
        for idx in tool_indices:
            if self.estimate_size(out) <= target_chars:
                break
            if idx in protected:
                continue
            tm = out[idx]
            assert isinstance(tm, ToolMessage)
            txt = extract_message_text(tm)
            if len(txt) > 240:
                first_line = next((ln for ln in txt.splitlines() if ln.strip()), "")[:160]
                compact_txt = f"[compacted tool_result ({len(txt)} chars): {first_line} ...]"
                out[idx] = tm.model_copy(update={"content": compact_txt})
        return out

    def fit_tool_results(self, messages: list[BaseMessage], target_chars: int) -> list[BaseMessage]:
        """Tier 4: Trim even recent large ToolMessages if still over target_chars."""
        out = list(messages)
        for idx in range(len(out)):
            if self.estimate_size(out) <= target_chars:
                break
            msg = out[idx]
            if isinstance(msg, ToolMessage):
                txt = extract_message_text(msg)
                if len(txt) > 800:
                    trimmed = txt[:500] + f"\n...[trimmed {len(txt) - 700} chars]...\n" + txt[-200:]
                    out[idx] = msg.model_copy(update={"content": trimmed})
        return out

    def write_transcript(self, messages: list[BaseMessage]) -> Path:
        self.transcripts_dir.mkdir(parents=True, exist_ok=True)
        path = self.transcripts_dir / f"transcript_{int(time.time() * 1000)}.jsonl"
        with path.open("w", encoding="utf-8") as handle:
            for msg in messages:
                rec = {
                    "type": msg.type,
                    "id": msg.id,
                    "content": render_message_for_transcript(msg),
                }
                handle.write(json.dumps(rec, ensure_ascii=False) + "\n")
        return path

    @staticmethod
    def _safe_tail_boundary(messages: list[BaseMessage], keep_tail: int = 4) -> list[BaseMessage]:
        """Keep at most `keep_tail` recent messages without splitting AIMessage(tool_calls) from ToolMessages."""
        if len(messages) <= keep_tail:
            return list(messages)
        start = max(0, len(messages) - keep_tail)
        while start > 0 and isinstance(messages[start], ToolMessage):
            start -= 1
        return list(messages[start:])

    async def compact_history(
        self, messages: list[BaseMessage], active_request: str = ""
    ) -> list[BaseMessage]:
        """Tier 5: Archive full transcript and summarize older turns into one HumanMessage."""
        if len(messages) <= 2:
            return list(messages)
        transcript_path = self.write_transcript(messages)
        rel_transcript = transcript_path.relative_to(self.workspace)
        tail = self._safe_tail_boundary(messages, keep_tail=4)
        head = messages[: len(messages) - len(tail)]
        if not head:
            head = messages[:-1]
            tail = messages[-1:]
            if isinstance(tail[0], ToolMessage):
                tail = []
                head = messages

        rendered_head = "\n\n".join(
            f"{m.type.upper()}: {render_message_for_transcript(m)}" for m in head
        )[:24000]

        summary_body = ""
        if self.model is not None:
            prompt = (
                "Summarize the conversation history below concisely for continuing engineering work.\n"
                "Preserve: active user goal, modified/inspected file paths, key command outputs & exit codes, "
                "and unfinished next steps.\n\n"
                f"Active request: {active_request}\n\nHistory:\n{rendered_head}"
            )
            try:
                resp = await self.model.ainvoke([HumanMessage(content=prompt)])
                summary_body = extract_message_text(resp).strip()
            except Exception:
                summary_body = ""

        if not summary_body:
            summary_body = rendered_head[-2500:]

        archive_msg = HumanMessage(
            content=(
                f"{ARCHIVE_PREFIX} (full transcript: {rel_transcript})\n"
                f"Active request: {active_request or '(continuing)'}\n"
                f"Summary:\n{summary_body}"
            ),
            response_metadata={"astraops_internal": True},
        )
        compacted = [archive_msg, *tail]
        if self.event_bus:
            await self.event_bus.apublish(
                "compaction.summarized",
                {"before_count": len(messages), "after_count": len(compacted), "transcript": str(rel_transcript)},
                source="compaction",
            )
        return compacted

    async def reactive_compact(
        self, messages: list[BaseMessage], active_request: str = ""
    ) -> list[BaseMessage]:
        """Emergency compaction triggered on prompt_too_long errors."""
        step1 = self.persist_large_outputs(messages)
        step2 = self.fit_tool_results(step1, max(4000, self.context_limit // 2))
        return await self.compact_history(step2, active_request)

    async def prepare_messages(
        self, messages: list[BaseMessage], active_request: str = ""
    ) -> tuple[list[BaseMessage], bool]:
        """Run the 5-tier pipeline; returns (processed_messages, was_mutated)."""
        current = self.persist_large_outputs(messages)
        snipped = self.snip_compact(current)
        mutated = snipped != messages or any(
            a.content != b.content for a, b in zip(snipped, messages) if len(snipped) == len(messages)
        )
        current = snipped

        if self.estimate_size(current) > self.context_limit:
            target = int(self.context_limit * 0.8)
            current = self.micro_compact(current, target)
            mutated = True
            if self.estimate_size(current) > self.context_limit:
                current = self.fit_tool_results(current, target)
            if self.estimate_size(current) > self.context_limit:
                current = await self.compact_history(current, active_request)

        return current, mutated
