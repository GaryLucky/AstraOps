"""Conflict-free Incremental Markdown Streamer & Rich Terminal UI for AstraOps.

Design highlights:
1. Single unified `Rich.Console` writer (NO `soft_wrap=True`, so Rich line-height math is exact).
2. Incremental block-committing Markdown stream (`split_completed_markdown_blocks`):
   - Completed paragraphs, headings, lists, tables, and fenced code blocks immediately commit
     above the transient `Live` tail into permanent scrollback via `live.console.print(...)`.
   - Only the currently-typing active block stays inside `Live(transient=True)`, capped below
     the terminal viewport height so VS Code's integrated terminal NEVER truncates or smears!
   - Unclosed code fences/bold/inline-code are auto-closed on the live preview copy so syntax
     highlighting and Markdown styling appear live step-by-step as tokens arrive.
3. CallChainTracer lines route through `emit_trace_line` under the same UI lock so trace output
   and live Markdown streaming never collide.
"""
from __future__ import annotations

import ctypes
import json
import os
from pathlib import Path
import re
import sys
import threading
from typing import Any, Callable

from backend.app.agent.engines.bus.events import DomainEvent, EventBus
from backend.app.agent.host.runtime import TurnOutcome

try:
    from rich import box
    from rich.console import Console
    from rich.live import Live
    from rich.markdown import Markdown
    from rich.padding import Padding
    from rich.panel import Panel
    from rich.rule import Rule
    from rich.segment import Segment
    from rich.style import Style
    from rich.syntax import Syntax
    from rich.table import Table
    from rich.text import Text

    RICH_AVAILABLE = True
except ImportError:
    RICH_AVAILABLE = False


class _MonochromeRenderable:
    """Preserves Rich Markdown layout & bold/italic/underline while removing all colors."""

    def __init__(self, inner: Any) -> None:
        self.inner = inner

    def __rich_console__(self, console: Any, options: Any) -> Any:
        for seg in console.render(self.inner, options):
            if seg.control or seg.style is None:
                yield seg
            else:
                st = seg.style
                yield Segment(
                    seg.text,
                    Style(
                        bold=st.bold,
                        italic=st.italic,
                        underline=st.underline,
                        strike=st.strike,
                    ),
                )

_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")


def split_completed_markdown_blocks(buffer: str) -> tuple[list[str], str]:
    """Split streaming Markdown into (completed_blocks_ready_to_commit, active_tail).

    Never splits inside a fenced code block, table, or tight list; commits a block
    only once a blank line outside a fence is followed by the start of the next block.
    """
    lines = buffer.splitlines(keepends=True)
    if len(lines) < 2:
        return [], buffer

    completed: list[str] = []
    chunk_lines: list[str] = []
    in_fence = False
    fence_char = ""
    fence_len = 0

    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        stripped = line.lstrip(" ")
        leading = len(line) - len(stripped)
        m = _FENCE_RE.match(line) if leading <= 3 else None
        if m:
            tok = m.group(1)
            rest = m.group(2).strip()
            if not in_fence:
                in_fence = True
                fence_char = tok[0]
                fence_len = len(tok)
            elif tok[0] == fence_char and len(tok) >= fence_len and rest == "":
                in_fence = False
                fence_char = ""
                fence_len = 0

        chunk_lines.append(line)

        if not in_fence and line.strip() == "" and line.endswith("\n"):
            j = i + 1
            while j < n and lines[j].strip() == "" and lines[j].endswith("\n"):
                chunk_lines.append(lines[j])
                j += 1
            if j < n and lines[j].strip() != "":
                block = "".join(chunk_lines).strip()
                if block:
                    completed.append(block)
                chunk_lines = []
                i = j
                continue
        i += 1

    return completed, "".join(chunk_lines)


def build_live_markdown_preview(tail: str, *, max_viewport_lines: int = 16) -> str:
    """Auto-close open Markdown fences/emphasis on `tail` so Rich renders live formatted Markdown."""
    if not tail.strip():
        return "▍"

    lines = tail.splitlines(keepends=True)
    in_fence = False
    fence_char = ""
    fence_len = 0
    fence_header = ""
    fence_start_idx = 0

    for idx, line in enumerate(lines):
        stripped = line.lstrip(" ")
        leading = len(line) - len(stripped)
        m = _FENCE_RE.match(line) if leading <= 3 else None
        if m:
            tok = m.group(1)
            rest = m.group(2).strip()
            if not in_fence:
                in_fence = True
                fence_char = tok[0]
                fence_len = len(tok)
                fence_header = line if line.endswith("\n") else (line + "\n")
                fence_start_idx = idx
            elif tok[0] == fence_char and len(tok) >= fence_len and rest == "":
                in_fence = False

    if in_fence:
        body_lines = lines[fence_start_idx + 1 :]
        cap = max(6, max_viewport_lines - 3)
        if len(body_lines) > cap:
            omitted = len(body_lines) - cap
            visible = "".join(body_lines[-cap:])
            prefix = "".join(lines[:fence_start_idx])
            preview = f"{prefix}{fence_header}# ... ({omitted} lines streaming above) ...\n{visible}"
        else:
            preview = tail
        if not preview.endswith("\n"):
            preview += "\n"
        preview += fence_char * fence_len
        return preview

    # Outside a code fence: cap visible tail lines if an unusually long paragraph/table is active
    if len(lines) > max_viewport_lines:
        preview = "".join(lines[-max_viewport_lines:])
    else:
        preview = tail

    last_line = preview.splitlines()[-1] if preview.splitlines() else ""
    is_table_line = last_line.lstrip().startswith("|")

    # Auto-close unclosed inline code or bold on the active line so styling doesn't jump
    backticks = last_line.count("`")
    if backticks % 2 == 1:
        preview += "`"
    elif last_line.count("**") % 2 == 1:
        preview += "**"

    if not is_table_line:
        preview += " ▍"
    return preview


def _enable_windows_vt_mode() -> None:
    """Enable Win32 ENABLE_VIRTUAL_TERMINAL_PROCESSING so TrueColor ANSI always renders."""
    if os.name != "nt":
        return
    try:
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        for std_id in (-11, -12):  # STD_OUTPUT_HANDLE, STD_ERROR_HANDLE
            handle = kernel32.GetStdHandle(std_id)
            mode = ctypes.c_uint32()
            if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
                kernel32.SetConsoleMode(handle, mode.value | 0x0004)
    except Exception:
        pass


def _detect_real_tty() -> bool:
    for stream in (getattr(sys, "__stdout__", None), sys.stdout):
        if stream is not None and hasattr(stream, "isatty"):
            try:
                if stream.isatty():
                    return True
            except Exception:
                pass
    return False


class TerminalUI:
    """Unified Rich Console UI handling incremental live Markdown streaming + CallChain trace."""

    def __init__(self, *, enable_streaming: bool = True) -> None:
        _enable_windows_vt_mode()
        if sys.platform == "win32" and hasattr(sys.stdout, "reconfigure"):
            try:
                sys.stdout.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
        self._is_real_tty = _detect_real_tty()
        no_color = bool(os.getenv("NO_COLOR"))
        # Force TrueColor ANSI styling so VS Code terminals/runners never strip log & Markdown colors,
        # while gating cursor-up `Live` erasure strictly on `self._is_real_tty`!
        self.console = (
            Console(
                force_terminal=not no_color,
                color_system=None if no_color else "truecolor",
                legacy_windows=False,
                highlight=False,
            )
            if RICH_AVAILABLE
            else None
        )
        self.enable_streaming = enable_streaming
        self._lock = threading.RLock()
        self._live: Any = None
        self._pending_md = ""
        self._stream_turn = 1
        self._streamed_in_current_turn = False
        self._unsub: Callable[[], None] | None = None

    def _viewport_cap(self) -> int:
        if self.console is None:
            return 14
        return max(6, min(20, self.console.size.height - 6))

    def _render_md_block(self, md_text: str, *, bottom_pad: int = 1) -> Any:
        md = Markdown(
            md_text,
            code_theme="bw",
            inline_code_lexer="text",
            inline_code_theme="bw",
        )
        return _MonochromeRenderable(Padding(md, (0, 1, bottom_pad, 2)))

    def emit_trace_line(self, ansi_line: str) -> None:
        """Thread-safe trace emitter routed through the active Live console or main console."""
        with self._lock:
            if self.console is None:
                print(ansi_line, flush=True)
                return
            renderable = Text.from_ansi(ansi_line)
            if self._live is not None:
                self._live.console.print(renderable)
            else:
                self.console.print(renderable)

    def attach_bus(self, event_bus: EventBus) -> None:
        if self._unsub is not None:
            self._unsub()
        self._unsub = event_bus.subscribe("*", self._on_bus_event)

    def detach_bus(self) -> None:
        with self._lock:
            self._finalize_stream_locked()
            if self._unsub is not None:
                self._unsub()
                self._unsub = None

    def _finalize_stream_locked(self) -> None:
        if self._live is not None:
            try:
                self._live.stop()
            except Exception:
                pass
            self._live = None

        rem = self._pending_md.strip()
        self._pending_md = ""
        if rem:
            if self.console is not None:
                self.console.print(self._render_md_block(rem, bottom_pad=0))
            else:
                print(rem, flush=True)

        if self._streamed_in_current_turn and self.console is not None:
            self.console.print(
                Rule(
                    style="dim",
                    align="left",
                )
            )

    def _on_bus_event(self, ev: DomainEvent) -> None:
        if ev.topic == "user.prompt_submit":
            with self._lock:
                self._streamed_in_current_turn = False
                self._pending_md = ""
            return

        if not self.enable_streaming:
            return

        if ev.topic == "llm.stream_start":
            with self._lock:
                if self._live is not None:
                    self._finalize_stream_locked()
                self._pending_md = ""
                self._stream_turn = int(ev.payload.get("turn", 1))
                self._streamed_in_current_turn = True

                if self.console is not None:
                    self.console.print(
                        Rule(
                            title=f"✦ Turn {self._stream_turn}",
                            style="dim",
                            align="left",
                        )
                    )
                    if self._is_real_tty:
                        self._live = Live(
                            self._render_md_block("▍", bottom_pad=0),
                            console=self.console,
                            refresh_per_second=16,
                            transient=True,
                            vertical_overflow="crop",
                        )
                        self._live.start()
                else:
                    print(f"\n--- AstraOps (Turn {self._stream_turn}) ---", flush=True)
            return

        if ev.topic == "llm.stream_delta":
            delta = str(ev.payload.get("delta", ""))
            if not delta:
                return
            with self._lock:
                self._pending_md += delta
                done_blocks, remainder = split_completed_markdown_blocks(self._pending_md)
                self._pending_md = remainder

                if self.console is not None:
                    target_console = self._live.console if self._live is not None else self.console
                    for blk in done_blocks:
                        target_console.print(self._render_md_block(blk, bottom_pad=1))
                    if self._live is not None:
                        preview = build_live_markdown_preview(
                            self._pending_md, max_viewport_lines=self._viewport_cap()
                        )
                        self._live.update(self._render_md_block(preview, bottom_pad=0))
                else:
                    for blk in done_blocks:
                        print(blk + "\n", flush=True)
            return

        if ev.topic == "llm.stream_end":
            with self._lock:
                self._finalize_stream_locked()
            return

    def print_welcome(
        self,
        *,
        workspace: Path,
        thread_id: str,
        model_id: str,
        trace_file: Path | None,
    ) -> None:
        if not self.console:
            print(f"AstraOps | Workspace: {workspace} | Session: {thread_id} | Model: {model_id}")
            return

        stream_badge = "[bold green]ON (Incremental Markdown)[/bold green]" if self.enable_streaming else "[dim]OFF[/dim]"
        grid = Table.grid(padding=(0, 2))
        grid.add_column(style="bold cyan", justify="right")
        grid.add_column(style="white")
        grid.add_row("Workspace", str(workspace))
        grid.add_row("Session", f"[bold green]{thread_id}[/bold green]   [dim](SQLite durable)[/dim]")
        grid.add_row("Model", f"[bold magenta]{model_id}[/bold magenta]   [dim]Streaming:[/dim] {stream_badge}")
        if trace_file:
            grid.add_row("Trace Log", f"[dim]{trace_file}[/dim]")
        grid.add_row(
            "Commands",
            "[cyan]/goal <cond>[/cyan] · [cyan]/continue[/cyan] · [cyan]/sessions[/cyan] · "
            "[cyan]/resume <id>[/cyan] · [cyan]/new [id][/cyan] · [cyan]/history[/cyan] · "
            "[cyan]/stream on|off[/cyan] · [cyan]/trace on|off[/cyan] · [cyan]/graph[/cyan] · [cyan]/exit[/cyan]",
        )

        with self._lock:
            self.console.print(
                Panel(
                    grid,
                    title="[bold bright_cyan]✦ AstraOps[/bold bright_cyan] [dim]LangChain + LangGraph 13-Engine Runtime[/dim]",
                    border_style="bright_blue",
                    box=box.ROUNDED,
                    padding=(0, 1),
                )
            )

    def print_session_restored(self, summary_text: str) -> None:
        with self._lock:
            if not self.console:
                print(f"[Session Restored]\n{summary_text}\n")
                return
            self.console.print(
                Panel(
                    Text(summary_text),
                    title="[bold green]↻ Session Restored[/bold green]",
                    border_style="green",
                    box=box.ROUNDED,
                    padding=(0, 1),
                )
            )

    def print_outcome(self, outcome: TurnOutcome, *, query_hint: str = "") -> None:
        with self._lock:
            if self._live is not None or self._pending_md.strip():
                self._finalize_stream_locked()
            already_streamed = self._streamed_in_current_turn
            self._streamed_in_current_turn = False

            if not self.console:
                if outcome.reply_text and not already_streamed:
                    print(outcome.reply_text)
                if outcome.stop_reason and outcome.status in {"achieved", "failed", "limit", "error"}:
                    print(f"[{outcome.status}] {outcome.stop_reason}")
                return

            # 1. Slash command output
            if outcome.status == "command":
                if not outcome.reply_text:
                    return
                if query_hint.strip() == "/graph":
                    self.console.print(
                        Panel(
                            Syntax(outcome.reply_text, "mermaid", theme="monokai", word_wrap=True),
                            title="[bold cyan]LangGraph Topology (Mermaid)[/bold cyan]",
                            border_style="cyan",
                            box=box.ROUNDED,
                        )
                    )
                else:
                    self.console.print(
                        Panel(
                            Markdown(outcome.reply_text, code_theme="monokai")
                            if any(tok in outcome.reply_text for tok in ("```", "##", "**", "| "))
                            else Text(outcome.reply_text),
                            title="[bold cyan]⚙ System Info[/bold cyan]",
                            border_style="cyan",
                            box=box.ROUNDED,
                            padding=(0, 1),
                        )
                    )
                return

            # 2. Non-streamed fallback reply (e.g. when /stream off) — monochrome Markdown prose
            if outcome.reply_text and not already_streamed:
                self.console.print(Rule(style="dim", align="left"))
                self.console.print(self._render_md_block(outcome.reply_text, bottom_pad=0))
                self.console.print(Rule(style="dim", align="left"))

            # 3. Goal / Limit / Error callout badge
            if outcome.stop_reason and outcome.status in {"achieved", "failed", "limit", "error", "defer"}:
                badge_map = {
                    "achieved": ("✔ Goal Achieved", "green"),
                    "failed": ("✖ Goal Failed", "red"),
                    "limit": ("⚠ Turn Limit Reached (/continue to resume)", "yellow"),
                    "defer": ("⏸ Deferred (awaiting background/teammate events)", "yellow"),
                    "error": ("✖ Execution Error", "red"),
                }
                title_txt, color = badge_map.get(outcome.status, (outcome.status.upper(), "cyan"))
                self.console.print(
                    Panel(
                        Markdown(outcome.stop_reason, code_theme="monokai"),
                        title=f"[bold {color}]{title_txt}[/bold {color}]",
                        border_style=color,
                        box=box.ROUNDED,
                        padding=(0, 1),
                    )
                )

    def render_interrupt_card(self, interrupt_value: Any) -> None:
        with self._lock:
            if self._live is not None or self._pending_md.strip():
                self._finalize_stream_locked()
            if not self.console:
                reason = interrupt_value.get("reason") if isinstance(interrupt_value, dict) else str(interrupt_value)
                intent_txt = interrupt_value.get("intent") if isinstance(interrupt_value, dict) else None
                suffix = f" | Intent: {intent_txt}" if isinstance(intent_txt, str) and intent_txt.strip() else ""
                print(f"\n[Permission Interrupt] {reason}{suffix}")
                if isinstance(interrupt_value, dict):
                    print(json.dumps({k: interrupt_value.get(k) for k in
                          ("actor", "tool", "task_id", "cwd", "args", "directory", "diff")}, ensure_ascii=False))
                return

            if isinstance(interrupt_value, dict):
                tool_name = interrupt_value.get("tool", "unknown")
                intent_txt = interrupt_value.get("intent")
                args = interrupt_value.get("args", {})
                reason = interrupt_value.get("reason", "Approval required")
                args_json = json.dumps(args, ensure_ascii=False, indent=2)
                grid = Table.grid(padding=(0, 2))
                grid.add_column(style="bold yellow", justify="right")
                grid.add_column()
                grid.add_row("Tool", Text(tool_name, style="bold white"))
                for key in ("actor", "task_id", "cwd", "directory", "diff"):
                    if interrupt_value.get(key):
                        grid.add_row(key, Text(str(interrupt_value[key])))
                if isinstance(intent_txt, str) and intent_txt.strip():
                    grid.add_row("Intent", Text(intent_txt.strip(), style="bold bright_cyan"))
                review_note = interrupt_value.get("review_note")
                if isinstance(review_note, str) and review_note.strip():
                    grid.add_row("Auto Review", Text(review_note.strip(), style="bold yellow"))
                grid.add_row("Reason", Text(str(reason), style="yellow"))
                grid.add_row("Arguments", Syntax(args_json, "json", theme="monokai", word_wrap=True))
                body: Any = grid
            else:
                body = Text(str(interrupt_value))

            self.console.print(
                Panel(
                    body,
                    title="[bold yellow]🛡 Human-in-the-Loop Permission Gate (LangGraph Interrupt)[/bold yellow]",
                    border_style="yellow",
                    box=box.HEAVY,
                    padding=(0, 1),
                )
            )

    @staticmethod
    def prompt_string(thread_id: str) -> str:
        return f"\033[1;36mastraops\033[0m \033[90m({thread_id})\033[0m \033[1;32m❯\033[0m "
