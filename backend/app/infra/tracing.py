"""Vibrant TrueColor Call-Chain Tracer and durable JSONL Flight Recorder subscribed to AstraBus.events."""
from __future__ import annotations

import json
from hashlib import sha256
from pathlib import Path
import sys
import threading
import time
from typing import Any, Callable

from backend.app.agent.engines.bus.events import DomainEvent, EventBus
from backend.app.infra.storage import append_line_resilient

TRACE_METADATA_FIELDS = frozenset({
    "name", "source", "actor", "role", "outcome", "request_id", "task_id", "action", "active", "chars", "compacted", "count", "duration_ms",
    "exit_code", "failed", "message_id", "messages", "messages_count", "met",
    "status", "tokens", "tool", "tool_calls", "tools_count", "turn", "turns",
})

# 24-bit TrueColor ANSI palette (vibrant & readable on VS Code Dark/Light, Windows Terminal, iTerm2)
C_RESET = "\033[0m"
C_BOLD = "\033[1m"
C_TREE = "\033[38;2;56;189;248m"       # Electric Sky Blue (#38bdf8) for tree connectors
C_INGEST = "\033[38;2;96;165;250m"     # Soft Blue (#60a5fa)
C_CTX = "\033[38;2;167;139;250m"       # Lavender Violet (#a78bfa)
C_LLM = "\033[38;2;34;211;238m"        # Bright Cyan (#22d3ee)
C_GATE = "\033[38;2;129;140;248m"      # Indigo (#818cf8)
C_TOOL = "\033[38;2;251;191;36m"       # Warm Amber/Gold (#fbbf24)
C_RESULT = "\033[38;2;45;212;191m"     # Bright Teal (#2dd4bf)
C_GOAL = "\033[38;2;232;121;249m"      # Orchid Magenta (#e879f9)
C_OK = "\033[38;2;52;211;153m"         # Emerald Green (#34d399)
C_WARN = "\033[38;2;250;204;21m"       # Vivid Yellow (#facc15)
C_ERR = "\033[38;2;248;113;113m"       # Coral Red (#f87171)
C_WHITE = "\033[38;2;241;245;249m"     # Crisp Slate White (#f1f5f9)
C_MUTED = "\033[38;2;148;163;184m"     # Readable Cool Slate (#94a3b8)
C_SUBTLE = "\033[38;2;100;116;139m"    # Subtle Metric Grey (#64748b)


def _short(value: Any, limit: int = 120) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    single = " ".join(text.split())
    if len(single) <= limit:
        return single
    return single[: limit - 3] + "..."


class CallChainTracer:
    """Subscribes to `EventBus` (`*`) to render vivid colored call chains and persist JSONL traces."""

    def __init__(
        self,
        event_bus: EventBus,
        *,
        workspace: Path,
        thread_id: str,
        include_content: bool = False,
        console_output: bool = True,
        stream: Any = None,
        emitter: Callable[[str], None] | None = None,
    ) -> None:
        self.event_bus = event_bus
        self._trace_dir = workspace.resolve() / ".agent" / "traces"
        self._console_thread_id = thread_id
        self._include_content = include_content
        self.console_output = console_output
        self._stream = stream or sys.stdout
        self._emitter = emitter
        self._lock = threading.Lock()
        self._step_seq = 0
        self._turn_started_at = time.perf_counter()
        self._streamed_turns: set[int] = set()
        self._unsubscribe: Callable[[], None] = self.event_bus.subscribe("*", self._on_event)

    def trace_path(self, thread_id: str) -> Path:
        digest = sha256(thread_id.encode("utf-8")).hexdigest()
        return self._trace_dir / f"trace_{digest}.jsonl"

    def select_console_session(self, thread_id: str) -> None:
        with self._lock:
            self._console_thread_id = thread_id
            self._streamed_turns.clear()
            self._turn_started_at = time.perf_counter()

    def set_emitter(self, emitter: Callable[[str], None] | None) -> None:
        """Route console trace lines through a unified UI renderer."""
        self._emitter = emitter

    def close(self) -> None:
        self._unsubscribe()

    def set_console_enabled(self, enabled: bool) -> None:
        self.console_output = enabled

    def _trace_payload(self, event: DomainEvent) -> dict[str, Any]:
        if self._include_content:
            return event.payload
        return {key: value for key, value in event.payload.items() if key in TRACE_METADATA_FIELDS}

    def _write_jsonl(self, event: DomainEvent, thread_id: str) -> None:
        record = {
            "seq": self._step_seq,
            "ts": event.timestamp,
            "topic": event.topic,
            "source": event.source,
            "thread_id": thread_id,
            "payload": self._trace_payload(event),
        }
        line = json.dumps(record, ensure_ascii=False, default=str)
        path = self.trace_path(thread_id)
        if path.resolve() == path:
            append_line_resilient(path, line, swallow_os_error=True)

    def _emit_line(self, line: str) -> None:
        if not self.console_output:
            return
        if self._emitter is not None:
            self._emitter(line)
            return
        try:
            print(line, file=self._stream, flush=True)
        except UnicodeEncodeError:
            enc = getattr(self._stream, "encoding", None) or "utf-8"
            safe = line.encode(enc, errors="replace").decode(enc, errors="replace")
            print(safe, file=self._stream, flush=True)

    def _on_event(self, event: DomainEvent) -> None:
        thread_id = event.thread_id
        if thread_id is None:
            return
        with self._lock:
            show_in_console = self.console_output and thread_id == self._console_thread_id
            if event.topic.startswith("llm.stream_"):
                if show_in_console and event.topic == "llm.stream_start":
                    self._streamed_turns.add(int(event.payload.get("turn", 0)))
                return
            self._step_seq += 1
            self._write_jsonl(event, thread_id)
            if not show_in_console:
                return
            if event.topic in {"user.prompt_submit", "cron.prompt_submit"}:
                self._streamed_turns.clear()
            rendered = self._format_event(event)
            if rendered:
                self._emit_line(rendered)

    def _format_event(self, ev: DomainEvent) -> str | None:
        p = ev.payload
        t = ev.topic

        if t == "user.prompt_submit":
            self._turn_started_at = time.perf_counter()
            q = _short(p.get("query", ""), 96)
            return (
                f"\n{C_TREE}{C_BOLD}┌── ✦ CallChain Start{C_RESET} "
                f"{C_MUTED}query={C_WHITE}\"{q}\"{C_RESET}"
            )

        if t == "cron.prompt_submit":
            self._turn_started_at = time.perf_counter()
            q = _short(p.get("query", ""), 96)
            return (
                f"\n{C_TREE}{C_BOLD}┌── ⏰ Scheduled CallChain Start{C_RESET} "
                f"{C_MUTED}task={C_WHITE}\"{q}\"{C_RESET}"
            )

        if t == "graph.ingest":
            cnt = p.get("count", 0)
            if cnt:
                kinds = ", ".join(p.get("kinds", []))
                return (
                    f"{C_TREE}├─{C_RESET} {C_INGEST}{C_BOLD}[ingest_events]{C_RESET} "
                    f"{C_WARN}⚡ injected {cnt} event(s){C_RESET} {C_MUTED}({kinds}){C_RESET}"
                )
            return (
                f"{C_TREE}├─{C_RESET} {C_INGEST}[ingest_events]{C_RESET} "
                f"{C_SUBTLE}0 pending external events{C_RESET}"
            )

        if t == "graph.context":
            msgs = p.get("messages", 0)
            chars = int(p.get("chars", 0))
            comp_badge = f" {C_WARN}{C_BOLD}[COMPACTED]{C_RESET}" if p.get("compacted") else ""
            return (
                f"{C_TREE}├─{C_RESET} {C_CTX}[prepare_context]{C_RESET} "
                f"{C_MUTED}messages={C_WHITE}{msgs}{C_RESET} "
                f"{C_MUTED}chars={C_WHITE}{chars:,}{C_RESET}{comp_badge}"
            )

        if t == "llm.request":
            return (
                f"{C_TREE}├─{C_RESET} {C_LLM}{C_BOLD}[call_model ▸ LLM]{C_RESET} "
                f"{C_MUTED}turn={C_WHITE}#{p.get('turn')}{C_RESET} "
                f"{C_MUTED}tools={C_LLM}{p.get('tools_count')}{C_RESET} "
                f"{C_SUBTLE}(sending {p.get('messages_count')} msgs){C_RESET}"
            )

        if t == "llm.response":
            ms = int(p.get("duration_ms", 0))
            toks = int(p.get("tokens", 0))
            tcalls = p.get("tool_calls", [])
            metrics = f"{C_SUBTLE}({C_OK}{ms}ms{C_SUBTLE} · {C_LLM}+{toks:,} tok{C_SUBTLE}){C_RESET}"
            if tcalls:
                calls_str = ", ".join(f"{C_TOOL}{C_BOLD}{c}{C_RESET}" for c in tcalls)
                return (
                    f"{C_TREE}│  └─{C_RESET} {C_TOOL}⚡ tool_calls:{C_RESET} "
                    f"[{calls_str}] {metrics}"
                )
            if self._streamed_turns:
                return (
                    f"{C_TREE}│  └─{C_RESET} {C_OK}✨ stream_complete{C_RESET} {metrics}"
                )
            preview = _short(p.get("text_preview", ""), 86)
            return (
                f"{C_TREE}│  └─{C_RESET} {C_OK}💬 final_text{C_RESET} {metrics} "
                f"{C_MUTED}\"{preview}\"{C_RESET}"
            )

        if t == "llm.error":
            return f"{C_TREE}│  └─{C_RESET} {C_ERR}{C_BOLD}✖ LLM Error:{C_RESET} {C_ERR}{p.get('error')}{C_RESET}"

        if t == "policy.decision":
            action = str(p.get("action", "allow"))
            tool = p.get("tool", "")
            badge_color = C_OK if action == "allow" else (C_WARN if action == "confirm" else C_ERR)
            intent_str = (
                f" {C_LLM}intent=\"{_short(p['intent'], 72)}\"{C_RESET}"
                if p.get("intent") and action != "allow"
                else ""
            )
            reason = f" {C_MUTED}— {p.get('reason')}{C_RESET}" if p.get("reason") else ""
            return (
                f"{C_TREE}├─{C_RESET} {C_GATE}[permission_gate]{C_RESET} "
                f"{C_WHITE}{tool}{C_RESET} ▸ {badge_color}{C_BOLD}{action.upper()}{C_RESET}{intent_str}{reason}"
            )

        if t == "policy.reviewed":
            action = str(p.get("action", "confirm"))
            tool = p.get("tool", "")
            badge_color = C_OK if action == "allow" else (C_WARN if action == "confirm" else C_ERR)
            reason = f" {C_MUTED}— {p.get('reason')}{C_RESET}" if p.get("reason") else ""
            alt = f" {C_LLM}[alt: {_short(p['alternative'], 80)}]{C_RESET}" if p.get("alternative") else ""
            return (
                f"{C_TREE}│  └─{C_RESET} {C_LLM}[auto_review]{C_RESET} "
                f"{C_WHITE}{tool}{C_RESET} ▸ {badge_color}{C_BOLD}{action.upper()}{C_RESET}{reason}{alt}"
            )

        if t == "tool.start":
            return (
                f"{C_TREE}├─{C_RESET} {C_TOOL}{C_BOLD}[execute_tools] ▶ {p.get('tool')}{C_RESET}"
                f"{C_MUTED}({_short(p.get('args', {}), 105)}){C_RESET}"
            )

        if t == "tool.executed":
            ms = p.get("duration_ms", "")
            ms_str = f" {C_SUBTLE}({C_RESULT}{ms}ms{C_SUBTLE}){C_RESET}" if ms != "" else ""
            return (
                f"{C_TREE}│  └─{C_RESET} {C_RESULT}✔ result{C_RESET}{ms_str}: "
                f"{C_MUTED}{_short(p.get('preview', ''), 115)}{C_RESET}"
            )

        if t == "goal.evaluating":
            return (
                f"{C_TREE}├─{C_RESET} {C_GOAL}{C_BOLD}[goal_evaluate]{C_RESET} "
                f"{C_MUTED}judging:{C_RESET} {C_WHITE}\"{_short(p.get('condition', ''), 88)}\"{C_RESET}"
            )

        if t == "goal.status":
            if p.get("reason") == "goal set":
                return (
                    f"{C_GOAL}{C_BOLD}★ [Goal Armed]{C_RESET} "
                    f"{C_WHITE}{_short(p.get('condition', ''), 100)}{C_RESET}"
                )
            if p.get("met"):
                return (
                    f"{C_TREE}│  └─{C_RESET} {C_OK}{C_BOLD}🏆 ACHIEVED:{C_RESET} "
                    f"{C_OK}{_short(p.get('reason', ''), 115)}{C_RESET}"
                )
            if p.get("failed"):
                return (
                    f"{C_TREE}│  └─{C_RESET} {C_ERR}{C_BOLD}✖ FAILED:{C_RESET} "
                    f"{C_ERR}{_short(p.get('reason', ''), 115)}{C_RESET}"
                )
            if p.get("active"):
                return (
                    f"{C_TREE}│  └─{C_RESET} {C_WARN}{C_BOLD}🔄 BLOCK (continue):{C_RESET} "
                    f"{C_WARN}{_short(p.get('reason', ''), 115)}{C_RESET}"
                )
            return None

        if t == "graph.turn_end":
            elapsed = int((time.perf_counter() - self._turn_started_at) * 1000)
            st = str(p.get("status", "allow"))
            toks = int(p.get("tokens", 0))
            st_color = C_OK if st in {"allow", "achieved"} else (C_WARN if st == "defer" else C_ERR)
            return (
                f"{C_TREE}{C_BOLD}└── 🏁 CallChain End{C_RESET} "
                f"{C_MUTED}status={st_color}{C_BOLD}{st}{C_RESET} "
                f"{C_MUTED}turns={C_WHITE}{p.get('turns', 0)}{C_RESET} "
                f"{C_MUTED}tokens={C_LLM}{toks:,}{C_RESET} "
                f"{C_SUBTLE}({elapsed}ms){C_RESET}\n"
            )

        if t.startswith("workflow."):
            if t == "workflow.phase":
                return f"{C_TREE}│  ├─{C_RESET} {C_GOAL}[Workflow Phase]{C_RESET} {C_WHITE}{p.get('title')}{C_RESET}"
            if t == "workflow.agent":
                return (
                    f"{C_TREE}│  │  •{C_RESET} {C_CTX}[Workflow Agent]{C_RESET} "
                    f"{C_WHITE}{p.get('label')}{C_RESET} {C_OK}({p.get('status')}){C_RESET}"
                )
            if t == "workflow.completed":
                return (
                    f"{C_TREE}│  └─{C_RESET} {C_GOAL}[Workflow Done]{C_RESET} "
                    f"{C_OK}status={p.get('status')}{C_RESET} {C_MUTED}usage={p.get('usage')}{C_RESET}"
                )

        if t.startswith(("background.", "cron.", "mcp.", "team.", "mailbox.", "compaction.", "memory.")):
            return f"{C_TREE}│  •{C_RESET} {C_CTX}[{t}]{C_RESET} {C_MUTED}{_short(p, 108)}{C_RESET}"

        return None

    def format_recent_summary(self, thread_id: str, limit: int = 30) -> str:
        events = [event for event in self.event_bus.recent_events() if event.thread_id == thread_id][-limit:]
        if not events:
            return "(no trace events recorded yet)"
        lines = [f"Recent {len(events)} call-chain events:"]
        for idx, ev in enumerate(events, 1):
            lines.append(f"  {idx:02d}. [{ev.topic:<22}] {_short(self._trace_payload(ev), 95)}")
        lines.append(f"JSONL trace file: {self.trace_path(thread_id)}")
        return "\n".join(lines)
