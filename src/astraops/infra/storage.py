"""Atomic file persistence and workspace path boundary guards."""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import time
from typing import Any


class WorkspaceBoundaryError(PermissionError):
    """Raised when a relative or absolute path escapes the workspace root."""


def safe_workspace_path(workdir: Path, candidate_path: str | Path) -> Path:
    """Resolve candidate_path inside workdir and reject any directory traversal."""
    root = workdir.resolve()
    raw = Path(candidate_path)
    resolved = (raw if raw.is_absolute() else (root / raw)).resolve()
    if not resolved.is_relative_to(root):
        raise WorkspaceBoundaryError(
            f"Path '{candidate_path}' escapes workspace '{root}'"
        )
    return resolved


def to_plain_json(value: Any) -> Any:
    """Convert Pydantic models, LangChain messages, or nested structures to JSON-safe types."""
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    if isinstance(value, dict):
        return {str(k): to_plain_json(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [to_plain_json(v) for v in value]
    if isinstance(value, Path):
        return str(value)
    return value


def atomic_write_json(path: Path, payload: Any) -> None:
    """Write JSON atomically via temp file + fsync + os.replace (with Windows retry)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".tmp-", suffix=".json")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(to_plain_json(payload), stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        for attempt in range(5):
            try:
                os.replace(tmp_path, path)
                break
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.02 * (attempt + 1))
    finally:
        tmp_path.unlink(missing_ok=True)


def read_json_or_default(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))
