"""Background task tracking and delivery of ingress notifications."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import subprocess
import threading
import time
from typing import Literal

from backend.app.agent.engines.background.process import (
    format_shell_result,
    run_shell_command_sync,
    terminate_process_tree,
)
from backend.app.agent.engines.bus import AstraBus


@dataclass
class BackgroundTaskRecord:
    id: str
    command: str
    cwd: Path
    thread_id: str
    status: Literal["running", "completed", "failed"] = "running"
    exit_code: int | None = None
    output: str = ""
    started_at: float = field(default_factory=time.time)


class BackgroundEngine:
    """Runs long-lived shell commands asynchronously and notifies LangGraph via IngressBus."""

    def __init__(self, workspace: Path, bus: AstraBus) -> None:
        self.workspace = workspace.resolve()
        self.bus = bus
        self._lock = threading.RLock()
        self._procs_lock = threading.Lock()
        self._active_procs: set[subprocess.Popen[str]] = set()
        self._tasks: dict[str, BackgroundTaskRecord] = {}
        self._counter = 0

    def run_foreground(self, command: str, *, cwd: Path | None = None, timeout: float = 120.0) -> str:
        target_cwd = (cwd or self.workspace).resolve()
        out, code = run_shell_command_sync(
            command,
            target_cwd,
            timeout=timeout,
            active_procs=self._active_procs,
            procs_lock=self._procs_lock,
        )
        return format_shell_result(out, code)

    def start_background(
        self,
        command: str,
        *,
        cwd: Path | None = None,
        thread_id: str | None = None,
        timeout: float = 600.0,
    ) -> BackgroundTaskRecord:
        target_cwd = (cwd or self.workspace).resolve()
        target_tid = thread_id or self.bus.events.current_thread_id or self.bus.default_thread_id
        with self._lock:
            self._counter += 1
            bg_id = f"bg_{self._counter:04d}"
            rec = BackgroundTaskRecord(
                id=bg_id,
                command=command,
                cwd=target_cwd,
                thread_id=target_tid,
            )
            self._tasks[bg_id] = rec

        def _worker() -> None:
            out, code = run_shell_command_sync(
                command,
                target_cwd,
                timeout=timeout,
                active_procs=self._active_procs,
                procs_lock=self._procs_lock,
            )
            formatted = format_shell_result(out, code)
            status: Literal["completed", "failed"] = "completed" if code == 0 else "failed"
            with self._lock:
                rec.status = status
                rec.exit_code = code
                rec.output = formatted

            summary = formatted[:500] if len(formatted) > 500 else formatted
            notification = (
                f"<task_notification>\n"
                f"  <task_id>{bg_id}</task_id>\n"
                f"  <status>{status}</status>\n"
                f"  <command>{command}</command>\n"
                f"  <summary>{summary}</summary>\n"
                f"</task_notification>"
            )
            self.bus.ingress.enqueue(
                kind="background.completed",
                thread_id=target_tid,
                content=notification,
                metadata={"task_id": bg_id, "status": status, "exit_code": code},
            )
            self.bus.events.publish(
                "background.finished",
                {"task_id": bg_id, "status": status, "exit_code": code},
                source="background",
                thread_id=target_tid,
            )

        threading.Thread(target=_worker, daemon=True).start()
        self.bus.events.publish(
            "background.started", {"task_id": bg_id, "command": command},
            source="background", thread_id=target_tid,
        )
        return rec

    def has_running_tasks(self, thread_id: str | None = None) -> bool:
        with self._lock:
            return any(
                t.status == "running" and (thread_id is None or t.thread_id == thread_id)
                for t in self._tasks.values()
            )

    def is_cwd_busy(self, target_dir: Path) -> bool:
        resolved = target_dir.resolve()
        with self._lock:
            return any(
                t.status == "running" and (t.cwd == resolved or t.cwd.is_relative_to(resolved))
                for t in self._tasks.values()
            )

    def list_tasks(self) -> list[BackgroundTaskRecord]:
        with self._lock:
            return list(self._tasks.values())

    def stop_all(self) -> None:
        with self._procs_lock:
            procs = list(self._active_procs)
        for p in procs:
            terminate_process_tree(p)
