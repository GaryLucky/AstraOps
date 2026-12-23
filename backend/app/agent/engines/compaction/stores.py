"""SpillStore and TranscriptArchiver strategies isolating filesystem side effects."""
from __future__ import annotations

from collections.abc import Sequence
import hashlib
import json
from pathlib import Path
import time

from langchain_core.messages import BaseMessage

from backend.app.agent.engines.compaction.protocols import PERSISTED_MARKER
from backend.app.infra.text import render_message_for_transcript


def _format_spill_preview(location_label: str, content: str, *, head_chars: int = 1200, tail_chars: int = 600) -> str:
    head = content[:head_chars]
    tail = content[-tail_chars:] if len(content) > (head_chars + tail_chars) else ""
    return (
        f"{PERSISTED_MARKER} {location_label} ({len(content)} chars)]\n"
        f"--- HEAD ---\n{head}\n"
        + (f"--- TAIL ---\n{tail}\n" if tail else "")
    )


class FileSpillStore:
    """Persists oversized tool outputs to `.task_outputs/tool-results/` inside workspace."""

    def __init__(
        self,
        workspace: Path,
        *,
        subdir: str = ".task_outputs/tool-results",
        head_chars: int = 1200,
        tail_chars: int = 600,
    ) -> None:
        self.workspace = workspace.resolve()
        self.tool_results_dir = (self.workspace / subdir).resolve()
        self.head_chars = head_chars
        self.tail_chars = tail_chars

    def spill(self, tool_call_id: str, content: str) -> str:
        self.tool_results_dir.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256(f"{tool_call_id}:{len(content)}".encode()).hexdigest()[:12]
        safe_id = "".join(c for c in tool_call_id if c.isalnum() or c in "-_")[:32] or "tool"
        out_path = self.tool_results_dir / f"{safe_id}_{digest}.txt"
        out_path.write_text(content, encoding="utf-8")
        try:
            rel: str | Path = out_path.relative_to(self.workspace)
        except ValueError:
            rel = out_path.name
        return _format_spill_preview(str(rel), content, head_chars=self.head_chars, tail_chars=self.tail_chars)


class InMemorySpillStore:
    """Disk-free SpillStore for isolated tests or ephemeral workers."""

    def __init__(self, *, head_chars: int = 1200, tail_chars: int = 600) -> None:
        self.head_chars = head_chars
        self.tail_chars = tail_chars
        self.items: dict[str, str] = {}

    def spill(self, tool_call_id: str, content: str) -> str:
        digest = hashlib.sha256(f"{tool_call_id}:{len(content)}".encode()).hexdigest()[:12]
        key = f"memory://{tool_call_id or 'tool'}_{digest}"
        self.items[key] = content
        return _format_spill_preview(key, content, head_chars=self.head_chars, tail_chars=self.tail_chars)


class JsonlTranscriptArchiver:
    """Archives full conversation history to `.transcripts/transcript_<ms>.jsonl`."""

    def __init__(self, workspace: Path, *, subdir: str = ".transcripts") -> None:
        self.workspace = workspace.resolve()
        self.transcripts_dir = (self.workspace / subdir).resolve()

    def archive(self, messages: Sequence[BaseMessage]) -> Path:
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


class NoOpTranscriptArchiver:
    """Null Object archiver when disk transcript archival is disabled."""

    def archive(self, messages: Sequence[BaseMessage]) -> Path | None:
        return None
