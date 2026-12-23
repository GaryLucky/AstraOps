"""Pluggable CompactionStage chain-of-responsibility components."""
from __future__ import annotations

from pathlib import Path

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import BaseMessage, HumanMessage, ToolMessage

from backend.app.agent.engines.bus.events import EventBus
from backend.app.agent.engines.compaction.protocols import (
    ARCHIVE_PREFIX,
    PERSISTED_MARKER,
    CompactionContext,
    SpillStore,
    TranscriptArchiver,
)
from backend.app.infra.text import extract_message_text, render_message_for_transcript


def safe_tail_boundary(messages: list[BaseMessage], keep_tail: int = 4) -> list[BaseMessage]:
    """Keep at most `keep_tail` recent messages without splitting AIMessage(tool_calls) from ToolMessages."""
    if len(messages) <= keep_tail:
        return list(messages)
    start = max(0, len(messages) - keep_tail)
    while start > 0 and isinstance(messages[start], ToolMessage):
        start -= 1
    return list(messages[start:])


class LargeOutputSpillStage:
    """Stage 1: Spill any ToolMessage exceeding `persist_threshold` chars to SpillStore."""

    name = "large_output_spill"

    def __init__(self, spill_store: SpillStore) -> None:
        self.spill_store = spill_store

    def spill_messages(self, messages: list[BaseMessage], threshold: int) -> list[BaseMessage]:
        updated: list[BaseMessage] = []
        for msg in messages:
            if isinstance(msg, ToolMessage):
                txt = extract_message_text(msg)
                if len(txt) > threshold and not txt.startswith(PERSISTED_MARKER):
                    preview = self.spill_store.spill(msg.tool_call_id, txt)
                    updated.append(msg.model_copy(update={"content": preview}))
                    continue
            updated.append(msg)
        return updated

    async def apply(self, messages: list[BaseMessage], ctx: CompactionContext) -> list[BaseMessage]:
        return self.spill_messages(messages, ctx.persist_threshold)


class ArchiveSnipStage:
    """Stage 2: If multiple archive summaries exist, drop everything before the newest archive."""

    name = "archive_snip"

    @staticmethod
    def snip(messages: list[BaseMessage]) -> list[BaseMessage]:
        last_archive_idx = -1
        for idx, msg in enumerate(messages):
            if isinstance(msg, HumanMessage) and extract_message_text(msg).startswith(ARCHIVE_PREFIX):
                last_archive_idx = idx
        if last_archive_idx > 0:
            return list(messages[last_archive_idx:])
        return list(messages)

    async def apply(self, messages: list[BaseMessage], ctx: CompactionContext) -> list[BaseMessage]:
        return self.snip(messages)


class MicroCompactToolStage:
    """Stage 3: Compact older ToolMessages to 1-line summaries while keeping recent N untouched."""

    name = "micro_compact_tools"

    def __init__(self, *, min_chars: int = 240, preview_chars: int = 160) -> None:
        self.min_chars = min_chars
        self.preview_chars = preview_chars

    def compact(
        self,
        messages: list[BaseMessage],
        target_budget: int,
        ctx: CompactionContext,
    ) -> list[BaseMessage]:
        tool_indices = [i for i, m in enumerate(messages) if isinstance(m, ToolMessage)]
        keep_n = ctx.keep_recent_tool_results
        protected = set(tool_indices[-keep_n:]) if keep_n > 0 else set()
        out = list(messages)
        for idx in tool_indices:
            if ctx.estimate(out) <= target_budget:
                break
            if idx in protected:
                continue
            tm = out[idx]
            assert isinstance(tm, ToolMessage)
            txt = extract_message_text(tm)
            if len(txt) > self.min_chars:
                first_line = next((ln for ln in txt.splitlines() if ln.strip()), "")[: self.preview_chars]
                compact_txt = f"[compacted tool_result ({len(txt)} chars): {first_line} ...]"
                out[idx] = tm.model_copy(update={"content": compact_txt})
        return out

    async def apply(self, messages: list[BaseMessage], ctx: CompactionContext) -> list[BaseMessage]:
        if not ctx.over_budget(messages):
            return list(messages)
        return self.compact(messages, ctx.target_budget, ctx)


class ProportionalFitStage:
    """Stage 4: Trim even recent large ToolMessages (head + tail) if still over budget."""

    name = "proportional_fit_tools"

    def __init__(self, *, min_chars: int = 800, head_chars: int = 500, tail_chars: int = 200) -> None:
        self.min_chars = min_chars
        self.head_chars = head_chars
        self.tail_chars = tail_chars

    def fit(
        self,
        messages: list[BaseMessage],
        target_budget: int,
        ctx: CompactionContext,
    ) -> list[BaseMessage]:
        out = list(messages)
        kept = self.head_chars + self.tail_chars
        for idx in range(len(out)):
            if ctx.estimate(out) <= target_budget:
                break
            msg = out[idx]
            if isinstance(msg, ToolMessage):
                txt = extract_message_text(msg)
                if len(txt) > self.min_chars:
                    trimmed = (
                        txt[: self.head_chars]
                        + f"\n...[trimmed {max(0, len(txt) - kept)} chars]...\n"
                        + txt[-self.tail_chars :]
                    )
                    out[idx] = msg.model_copy(update={"content": trimmed})
        return out

    async def apply(self, messages: list[BaseMessage], ctx: CompactionContext) -> list[BaseMessage]:
        if not ctx.over_budget(messages):
            return list(messages)
        return self.fit(messages, ctx.target_budget, ctx)


class HistorySummaryStage:
    """Stage 5: Archive full transcript and summarize older turns while preserving tool_call pairing."""

    name = "history_summary"

    def __init__(
        self,
        archiver: TranscriptArchiver,
        *,
        model: BaseChatModel | None = None,
        event_bus: EventBus | None = None,
        keep_tail: int = 4,
    ) -> None:
        self.archiver = archiver
        self.model = model
        self.event_bus = event_bus
        self.keep_tail = keep_tail

    def set_model(self, model: BaseChatModel | None) -> None:
        self.model = model

    async def summarize(
        self,
        messages: list[BaseMessage],
        *,
        workspace: Path,
        active_request: str = "",
    ) -> list[BaseMessage]:
        if len(messages) <= 2:
            return list(messages)
        transcript_path = self.archiver.archive(messages)
        if transcript_path is not None:
            try:
                rel_transcript = str(transcript_path.relative_to(workspace))
            except ValueError:
                rel_transcript = str(transcript_path)
        else:
            rel_transcript = "(in-memory)"

        tail = safe_tail_boundary(messages, keep_tail=self.keep_tail)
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
        if self.event_bus is not None:
            await self.event_bus.apublish(
                "compaction.summarized",
                {
                    "before_count": len(messages),
                    "after_count": len(compacted),
                    "transcript": rel_transcript,
                },
                source="compaction",
            )
        return compacted

    async def apply(self, messages: list[BaseMessage], ctx: CompactionContext) -> list[BaseMessage]:
        if not ctx.over_budget(messages):
            return list(messages)
        return await self.summarize(messages, workspace=ctx.workspace, active_request=ctx.active_request)
