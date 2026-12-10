"""Cross-platform file and thread locking utilities (Windows msvcrt + POSIX fcntl)."""
from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
import threading
from typing import Iterator

try:
    import fcntl
except ImportError:
    fcntl = None  # type: ignore[assignment]

try:
    import msvcrt
except ImportError:
    msvcrt = None  # type: ignore[assignment]


class LockBusyError(RuntimeError):
    """Raised when a non-blocking lock cannot be acquired."""


_REGISTRY_GUARD = threading.Lock()
_THREAD_LOCKS: dict[Path, threading.RLock] = {}
_LOCAL_STATE = threading.local()


def _get_thread_lock(path: Path) -> threading.RLock:
    resolved = path.resolve()
    with _REGISTRY_GUARD:
        lock = _THREAD_LOCKS.get(resolved)
        if lock is None:
            lock = threading.RLock()
            _THREAD_LOCKS[resolved] = lock
        return lock


def _os_lock(fd: int, non_blocking: bool) -> None:
    if fcntl is not None:
        flags = fcntl.LOCK_EX | (fcntl.LOCK_NB if non_blocking else 0)
        try:
            fcntl.flock(fd, flags)
        except BlockingIOError as exc:
            raise LockBusyError("Resource lock is already held by another process") from exc
    elif msvcrt is not None:
        os.lseek(fd, 0, os.SEEK_SET)
        mode = msvcrt.LK_NBLCK if non_blocking else msvcrt.LK_LOCK
        try:
            msvcrt.locking(fd, mode, 1)
        except OSError as exc:
            raise LockBusyError("Resource lock is already held by another process") from exc


def _os_unlock(fd: int) -> None:
    if fcntl is not None:
        fcntl.flock(fd, fcntl.LOCK_UN)
    elif msvcrt is not None:
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        except OSError:
            pass


@contextmanager
def file_lock(lock_path: Path, *, non_blocking: bool = False) -> Iterator[None]:
    """Acquire a re-entrant thread lock plus a cross-process OS file lock."""
    resolved = lock_path.resolve()
    tlock = _get_thread_lock(resolved)
    acquired = tlock.acquire(blocking=not non_blocking)
    if not acquired:
        raise LockBusyError(f"Lock already active in current process: {resolved}")

    depths: dict[Path, int] = getattr(_LOCAL_STATE, "depths", None) or {}
    handles: dict[Path, object] = getattr(_LOCAL_STATE, "handles", None) or {}
    _LOCAL_STATE.depths = depths
    _LOCAL_STATE.handles = handles

    depth = depths.get(resolved, 0)
    handle = None
    try:
        if depth == 0:
            resolved.parent.mkdir(parents=True, exist_ok=True)
            if not resolved.exists() or resolved.stat().st_size == 0:
                resolved.write_bytes(b"0")
            handle = resolved.open("r+b")
            try:
                _os_lock(handle.fileno(), non_blocking=non_blocking)
            except Exception:
                handle.close()
                raise
            handles[resolved] = handle
        depths[resolved] = depth + 1
        yield
    finally:
        current = depths.get(resolved, 1) - 1
        if current <= 0:
            depths.pop(resolved, None)
            active_handle = handles.pop(resolved, None)
            if active_handle is not None:
                try:
                    _os_unlock(active_handle.fileno())  # type: ignore[attr-defined]
                finally:
                    active_handle.close()  # type: ignore[attr-defined]
        else:
            depths[resolved] = current
        tlock.release()
