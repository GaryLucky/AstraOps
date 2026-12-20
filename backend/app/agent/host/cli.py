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

from backend.app.agent.config import AstraConfig
from backend.app.agent.host.commands import CommandError, parse_command
from backend.app.agent.host.runtime import AstraRuntime, TurnOutcome
from backend.app.agent.host.sessions import list_saved_sessions
from backend.app.infra.locking import LockBusyError, file_lock
from backend.app.infra.ui import TerminalUI
from backend.app.core.paths import bundled_skills_dir, default_env_file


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


async def _permission_answer(card: dict, ui: TerminalUI, lines: asyncio.Queue[str | None]) -> str:
    ui.render_interrupt_card(card)
    options = "y 单次 / N 拒绝"
    choices = {"y": "once", "yes": "once"}
    if card.get("grantable"):
        choices["f"] = "file"
        options += " / f 授权此文件"
        if card.get("directory"):
            choices["t"] = "task"
            options += " / t 授权此目录及子目录"
    print(f"  Allow execution? [{options}] ", end="", flush=True)
    deadline = card.get("expires_at")
    try:
        answer = await asyncio.wait_for(lines.get(), max(0, deadline - time.time()) if deadline else None)
    except TimeoutError:
        return "denied"
    if answer is None:
        lines.put_nowait(None)
    return choices.get((answer or "").strip().lower(), "denied")


async def _handle_interrupts_interactively(
    runtime: AstraRuntime, outcome: TurnOutcome, thread_id: str, ui: TerminalUI,
    stdin_lines: asyncio.Queue[str | None],
) -> TurnOutcome:
    while outcome.status == "interrupted" and outcome.pending_interrupts:
        intr = outcome.pending_interrupts[0]["value"]
        answer = await _permission_answer(intr, ui, stdin_lines)
        decision = {"approved": True, "scope": answer} if answer in {"file", "task"} else answer == "once"
        outcome = await runtime.resume_interrupt(decision, thread_id=thread_id)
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
    parser.add_argument(
        "--permission-mode",
        choices=("read_only", "auto", "auto_review", "ai_full"),
        default=None,
        help="Initial permission mode for the active session (read_only, auto, auto_review, ai_full)",
    )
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

    cfg = AstraConfig.from_env(
        workspace=args.workspace, env_file=args.env or default_env_file(), max_turns=args.max_turns,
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
        permission_mode=args.permission_mode,
        console_trace=not args.no_trace,
        trace_content=args.trace_content,
    )
    if args.permission_mode:
        runtime.permissions.set_mode(args.thread_id, args.permission_mode)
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

        async def handle_workers():
            nonlocal stdin_lines
            tid = runtime.default_thread_id
            while pending := runtime.permissions.pending(tid):
                if stdin_lines is None:
                    stdin_lines = _start_stdin_reader()
                card = pending[0]
                answer = await _permission_answer(card, ui, stdin_lines)
                runtime.permissions.decide(tid, card["request_id"], answer != "denied", answer)

        async def restore_approval():
            snapshot = await runtime.session_snapshot(runtime.default_thread_id)
            if not snapshot.interrupts:
                return None
            outcome = TurnOutcome(status="interrupted", pending_interrupts=[
                {"id": item.id, "value": item.value} for item in snapshot.interrupts
            ])
            return await handle_interrupts(outcome)

        if args.prompt:
            if restored := await restore_approval():
                ui.print_outcome(restored)
                if restored.status == "defer":
                    print("上一请求仍在执行，本次输入未提交。")
                    return 2
            outcome = await runtime.submit(args.prompt, thread_id=runtime.default_thread_id)
            outcome = await handle_interrupts(outcome)
            deadline = time.monotonic() + args.wait_seconds
            while outcome.status == "defer" and time.monotonic() < deadline:
                await handle_workers()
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
        if restored := await restore_approval():
            ui.print_outcome(restored)
        print(ui.prompt_string(runtime.default_thread_id), end="", flush=True)

        while True:
            await handle_workers()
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
            try:
                command = parse_command(line)
            except CommandError as exc:
                ui.print_outcome(TurnOutcome(status="command", reply_text=str(exc)))
                print(ui.prompt_string(runtime.default_thread_id), end="", flush=True)
                continue
            if command and command.name == "stream":
                ui.enable_streaming = command.arg == "on"
                ui.print_outcome(TurnOutcome(status="command", reply_text=f"Live token streaming: {command.arg.upper()}"))
            elif line.strip():
                outcome = await runtime.submit(line, thread_id=runtime.default_thread_id)
                outcome = await handle_interrupts(outcome)
                ui.print_outcome(outcome, query_hint=line)
                if command and command.name == "use" and (restored := await restore_approval()):
                    ui.print_outcome(restored)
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
