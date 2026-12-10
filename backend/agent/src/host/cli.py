"""Cross-platform async CLI & REPL for AstraOps (supports Windows, macOS, and Linux)."""
from __future__ import annotations

import argparse
import asyncio
import os
from pathlib import Path
import sqlite3
import sys
import threading
import time

from astraops.config import AstraConfig, bundled_skills_dir, checkout_root
from astraops.host.runtime import AstraRuntime, TurnOutcome
from astraops.host.sessions import list_saved_sessions
from astraops.infra.locking import LockBusyError, file_lock
from astraops.infra.ui import TerminalUI


def _start_stdin_reader() -> asyncio.Queue[str | None]:
    loop = asyncio.get_running_loop()
    lines: asyncio.Queue[str | None] = asyncio.Queue()
    stream = sys.stdin

    def _read() -> None:
        while True:
            try:
                line = stream.readline()
            except (OSError, ValueError):
                line = ""
            try:
                loop.call_soon_threadsafe(lines.put_nowait, line.rstrip("\r\n") if line else None)
            except RuntimeError:  # The CLI has closed its event loop.
                return
            if not line:
                return

    threading.Thread(target=_read, daemon=True).start()
    return lines


async def _handle_interrupts_interactively(
    runtime: AstraRuntime, outcome: TurnOutcome, thread_id: str, ui: TerminalUI,
    stdin_lines: asyncio.Queue[str | None],
) -> TurnOutcome:
    while outcome.status == "interrupted" and outcome.pending_interrupts:
        intr = outcome.pending_interrupts[0]["value"]
        ui.render_interrupt_card(intr)
        print("  Allow execution? [y/N] ", end="", flush=True)
        ans = await stdin_lines.get()
        if ans is None:
            stdin_lines.put_nowait(None)
        approved = ans is not None and ans.strip().lower() in {"y", "yes"}
        outcome = await runtime.resume_interrupt(approved, thread_id=thread_id)
    return outcome


async def async_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AstraOps — 13-Engine LangChain & LangGraph Agent Runtime")
    parser.add_argument("prompt", nargs="?", help="One-shot task or `/goal <condition>`")
    parser.add_argument("--workspace", type=Path, default=Path.cwd())
    parser.add_argument("--env", type=Path, help="Environment file (defaults to the checkout or current directory .env)")
    parser.add_argument("--thread-id", type=str, default="default", help="Durable LangGraph thread_id")
    parser.add_argument(
        "--resume",
        nargs="?",
        const="__LATEST__",
        default=None,
        help="Resume latest saved session (or pass a specific thread_id)",
    )
    parser.add_argument("--list-sessions", action="store_true", help="List all saved sessions in workspace and exit")
    parser.add_argument("--max-turns", type=int, default=40)
    parser.add_argument("--wait-seconds", type=int, default=300)
    parser.add_argument("--no-trace", action="store_true", help="Hide live call-chain trace in console")
    parser.add_argument(
        "--trace-content", action="store_true",
        help="Include prompts, tool arguments and previews in JSONL traces and /trace",
    )
    parser.add_argument("--no-stream", action="store_true", help="Disable real-time token streaming")
    args = parser.parse_args(argv)

    if args.max_turns < 1 or args.wait_seconds < 0:
        parser.error("--max-turns must be >= 1 and --wait-seconds >= 0")

    if args.list_sessions:
        try:
            summary = list_saved_sessions(args.workspace, args.thread_id)
        except (OSError, sqlite3.Error) as exc:
            parser.exit(2, f"Could not read saved sessions: {exc}\n")
        TerminalUI(enable_streaming=False).print_outcome(TurnOutcome(status="command", reply_text=summary))
        return 0

    root = checkout_root()
    repo_env = root / ".env" if root is not None else None
    default_env = repo_env if repo_env is not None and repo_env.is_file() else Path(".env")
    cfg = AstraConfig.from_env(
        workspace=args.workspace, env_file=args.env or default_env, max_turns=args.max_turns,
    )
    if cfg.skills_fallback_dir is None:
        cfg.skills_fallback_dir = bundled_skills_dir()
    if not (
        cfg.api_key
        or os.getenv("ANTHROPIC_API_KEY")
        or os.getenv("OPENAI_API_KEY")
        or os.getenv("DEEPSEEK_API_KEY")
    ):
        parser.error("Please configure MODEL_ID and an API key (ANTHROPIC_API_KEY / OPENAI_API_KEY / DEEPSEEK_API_KEY)")

    try:
        with file_lock(cfg.workspace / ".agent" / "session.lock", non_blocking=True):
            return await _run_cli(args, cfg)
    except LockBusyError:
        parser.error(f"Another AstraOps process already holds the lock for {cfg.workspace}")
    except OSError as exc:
        parser.exit(2, f"AstraOps workspace I/O failed: {exc}\n")


async def _run_cli(args: argparse.Namespace, cfg: AstraConfig) -> int:
    runtime = AstraRuntime(
        cfg,
        default_thread_id=args.thread_id,
        console_trace=not args.no_trace,
        trace_content=args.trace_content,
    )
    ui = TerminalUI(enable_streaming=not args.no_stream)
    runtime.tracer.set_emitter(ui.emit_trace_line)
    ui.attach_bus(runtime.bus.events)
    runtime.cron.start()
    try:
        active_tid = args.thread_id
        if args.resume is not None:
            if args.resume == "__LATEST__":
                saved_tids = runtime.list_thread_ids()
                active_tid = saved_tids[0] if saved_tids else args.thread_id
            else:
                active_tid = args.resume

        if active_tid in runtime.list_thread_ids():
            banner = await runtime.switch_session(active_tid)
            ui.print_session_restored(banner)
        elif active_tid != runtime.default_thread_id:
            await runtime.switch_session(active_tid)

        stdin_lines = None

        async def handle_interrupts(outcome: TurnOutcome) -> TurnOutcome:
            nonlocal stdin_lines
            if outcome.status != "interrupted" or not outcome.pending_interrupts:
                return outcome
            if stdin_lines is None:
                stdin_lines = _start_stdin_reader()
            return await _handle_interrupts_interactively(
                runtime, outcome, runtime.default_thread_id, ui, stdin_lines
            )

        if args.prompt:
            outcome = await runtime.submit(args.prompt, thread_id=runtime.default_thread_id)
            outcome = await handle_interrupts(outcome)
            deadline = time.monotonic() + args.wait_seconds
            while outcome.status == "defer" and time.monotonic() < deadline:
                await runtime.bus.ingress.await_pending(runtime.default_thread_id, timeout=0.25)
                polled = await runtime.poll_ingress(thread_id=runtime.default_thread_id)
                if polled is not None:
                    outcome = await handle_interrupts(polled)
            ui.print_outcome(outcome, query_hint=args.prompt)
            return 0 if outcome.status in {"allow", "achieved", "command"} else 2

        ui.print_welcome(
            workspace=runtime.workspace,
            thread_id=runtime.default_thread_id,
            model_id=cfg.model_id,
            trace_file=runtime.tracer.trace_path(runtime.default_thread_id),
        )
        stdin_lines = _start_stdin_reader()
        print(ui.prompt_string(runtime.default_thread_id), end="", flush=True)

        while True:
            try:
                line = stdin_lines.get_nowait()
            except asyncio.QueueEmpty:
                polled = await runtime.poll_ingress(thread_id=runtime.default_thread_id)
                if polled is not None:
                    print()
                    polled = await handle_interrupts(polled)
                    ui.print_outcome(polled)
                    print(ui.prompt_string(runtime.default_thread_id), end="", flush=True)
                await asyncio.sleep(0.15)
                continue

            if line is None or line.strip().lower() in {"/exit", "exit", "q"}:
                return 0
            if line.strip().lower() == "/stream on":
                ui.enable_streaming = True
                ui.print_outcome(TurnOutcome(status="command", reply_text="Live token streaming: ON"))
                print(ui.prompt_string(runtime.default_thread_id), end="", flush=True)
                continue
            if line.strip().lower() == "/stream off":
                ui.enable_streaming = False
                ui.print_outcome(TurnOutcome(status="command", reply_text="Live token streaming: OFF"))
                print(ui.prompt_string(runtime.default_thread_id), end="", flush=True)
                continue
            if line.strip():
                outcome = await runtime.submit(line, thread_id=runtime.default_thread_id)
                outcome = await handle_interrupts(outcome)
                ui.print_outcome(outcome, query_hint=line)
            print(ui.prompt_string(runtime.default_thread_id), end="", flush=True)
    except (KeyboardInterrupt, EOFError):
        return 130
    finally:
        runtime.tracer.set_emitter(None)
        ui.detach_bus()
        await runtime.aclose()


def main_sync() -> None:
    sys.exit(asyncio.run(async_main()))


if __name__ == "__main__":
    main_sync()
