"""Cross-platform async CLI & REPL for AstraOps (supports Windows, macOS, and Linux)."""
from __future__ import annotations

import argparse
import asyncio
import os
from pathlib import Path
import queue
import sys
import threading
import time

from astraops.config import AstraConfig
from astraops.host.runtime import AstraRuntime, TurnOutcome
from astraops.infra.locking import LockBusyError


async def _handle_interrupts_interactively(
    runtime: AstraRuntime, outcome: TurnOutcome, thread_id: str
) -> TurnOutcome:
    while outcome.status == "interrupted" and outcome.pending_interrupts:
        intr = outcome.pending_interrupts[0]["value"]
        reason = intr.get("reason") if isinstance(intr, dict) else str(intr)
        print(f"\n[Permission Interrupt] {reason}")
        ans = await asyncio.to_thread(input, "  Allow execution? [y/N] ")
        approved = ans.strip().lower() in {"y", "yes"}
        outcome = await runtime.resume_interrupt(approved, thread_id=thread_id)
    return outcome


def _print_outcome(outcome: TurnOutcome) -> None:
    if outcome.reply_text:
        print(outcome.reply_text)
    if outcome.stop_reason and outcome.status in {"achieved", "failed", "limit", "error"}:
        print(f"[{outcome.status}] {outcome.stop_reason}")


async def async_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AstraOps — 13-Engine LangChain & LangGraph Agent Runtime")
    parser.add_argument("prompt", nargs="?", help="One-shot task or `/goal <condition>`")
    parser.add_argument("--workspace", type=Path, default=Path.cwd())
    parser.add_argument("--env", type=Path, default=Path(".env"))
    parser.add_argument("--thread-id", type=str, default="default", help="Durable LangGraph thread_id")
    parser.add_argument("--max-turns", type=int, default=40)
    parser.add_argument("--wait-seconds", type=int, default=300)
    args = parser.parse_args(argv)

    if args.max_turns < 1 or args.wait_seconds < 0:
        parser.error("--max-turns must be >= 1 and --wait-seconds >= 0")

    cfg = AstraConfig.from_env(workspace=args.workspace, env_file=args.env, max_turns=args.max_turns)
    bundled_skills = Path(__file__).resolve().parents[3] / "skills"
    if bundled_skills.is_dir() and cfg.skills_fallback_dir is None:
        cfg.skills_fallback_dir = bundled_skills
    if not (
        cfg.api_key
        or os.getenv("ANTHROPIC_API_KEY")
        or os.getenv("OPENAI_API_KEY")
        or os.getenv("DEEPSEEK_API_KEY")
    ):
        parser.error("Please configure MODEL_ID and an API key (ANTHROPIC_API_KEY / OPENAI_API_KEY / DEEPSEEK_API_KEY)")

    runtime = AstraRuntime(cfg, default_thread_id=args.thread_id)
    try:
        runtime.acquire_workspace_lock()
    except LockBusyError:
        parser.error(f"Another AstraOps process already holds the lock for {cfg.workspace}")

    runtime.cron.start()
    try:
        if args.prompt:
            outcome = await runtime.submit(args.prompt, thread_id=args.thread_id)
            outcome = await _handle_interrupts_interactively(runtime, outcome, args.thread_id)
            deadline = time.monotonic() + args.wait_seconds
            while outcome.status == "defer" and time.monotonic() < deadline:
                await runtime.bus.ingress.await_pending(args.thread_id, timeout=0.25)
                polled = await runtime.poll_ingress(thread_id=args.thread_id)
                if polled is not None:
                    outcome = await _handle_interrupts_interactively(runtime, polled, args.thread_id)
            _print_outcome(outcome)
            return 0 if outcome.status in {"allow", "achieved", "command"} else 2

        print("AstraOps | /goal <cond> · /goal · /goal clear · /status · /continue · /exit")
        print(f"Workspace: {runtime.workspace} | Thread: {args.thread_id}")
        stdin_q: queue.Queue[str | None] = queue.Queue()

        def _stdin_reader() -> None:
            while True:
                try:
                    line = sys.stdin.readline()
                except Exception:
                    stdin_q.put(None)
                    return
                if not line:
                    stdin_q.put(None)
                    return
                stdin_q.put(line.rstrip("\r\n"))

        threading.Thread(target=_stdin_reader, daemon=True).start()
        print("astraops > ", end="", flush=True)

        while True:
            try:
                line = stdin_q.get_nowait()
            except queue.Empty:
                polled = await runtime.poll_ingress(thread_id=args.thread_id)
                if polled is not None:
                    print()
                    polled = await _handle_interrupts_interactively(runtime, polled, args.thread_id)
                    _print_outcome(polled)
                    print("astraops > ", end="", flush=True)
                await asyncio.sleep(0.15)
                continue

            if line is None or line.strip().lower() in {"/exit", "exit", "q"}:
                return 0
            if line.strip():
                outcome = await runtime.submit(line, thread_id=args.thread_id)
                outcome = await _handle_interrupts_interactively(runtime, outcome, args.thread_id)
                _print_outcome(outcome)
            print("astraops > ", end="", flush=True)
    except (KeyboardInterrupt, EOFError):
        return 130
    finally:
        await runtime.aclose()


def main_sync() -> None:
    sys.exit(asyncio.run(async_main()))


if __name__ == "__main__":
    main_sync()
