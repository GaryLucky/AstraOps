"""Cross-platform shell subprocess execution and cleanup."""
from __future__ import annotations

import os
from pathlib import Path
import signal
import subprocess
import threading


def run_shell_command_sync(
    command: str,
    cwd: Path,
    *,
    timeout: float = 120.0,
    active_procs: set[subprocess.Popen[str]] | None = None,
    procs_lock: threading.Lock | None = None,
) -> tuple[str, int]:
    """Execute a shell command in an isolated process group with cross-platform cleanup."""
    popen_kwargs: dict[str, object] = {
        "shell": True,
        "cwd": str(cwd),
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "errors": "replace",
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        popen_kwargs["start_new_session"] = True

    proc = subprocess.Popen(command, **popen_kwargs)  # type: ignore[arg-type]
    if active_procs is not None and procs_lock is not None:
        with procs_lock:
            active_procs.add(proc)
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
        combined = ((stdout or "") + ("\n" + stderr if stderr else "")).strip()
        return combined, int(proc.returncode or 0)
    except subprocess.TimeoutExpired:
        terminate_process_tree(proc)
        return f"Error: Command timed out after {timeout}s", 124
    finally:
        if active_procs is not None and procs_lock is not None:
            with procs_lock:
                active_procs.discard(proc)


def terminate_process_tree(proc: subprocess.Popen[str]) -> None:
    if proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                capture_output=True,
                check=False,
            )
        else:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def format_shell_result(output: str, exit_code: int, max_chars: int = 40000) -> str:
    trimmed = output[-max_chars:] if len(output) > max_chars else output
    body = trimmed if trimmed else "(no output)"
    return f"exit_code={exit_code}\n{body}"
