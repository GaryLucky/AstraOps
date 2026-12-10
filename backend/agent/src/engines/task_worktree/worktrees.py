"""Path validation and local Git operations for task worktrees."""
from __future__ import annotations

from pathlib import Path
import re
import subprocess

WORKTREE_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,48}$")


def resolve_worktree_dir(worktrees_dir: Path, name: str) -> Path:
    if not WORKTREE_NAME_RE.fullmatch(name) or name in {".", ".."}:
        raise ValueError(f"Invalid worktree name: {name!r}")
    root = worktrees_dir.resolve()
    target = (root / name).resolve()
    if not target.is_relative_to(root):
        raise ValueError(f"Worktree escapes root: {name!r}")
    return target


def _git(workspace: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(workspace),
        capture_output=True,
        text=True,
        check=False,
    )


def create_git_worktree(workspace: Path, worktrees_dir: Path, path: Path, branch: str) -> None:
    check = _git(workspace, "rev-parse", "--is-inside-work-tree")
    if check.returncode != 0:
        raise RuntimeError("Workspace is not a Git repository; cannot create worktree")
    worktrees_dir.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        result = _git(workspace, "worktree", "add", "-b", branch, str(path))
        if result.returncode != 0:
            fallback = _git(workspace, "worktree", "add", str(path), branch)
            if fallback.returncode != 0:
                raise RuntimeError(f"git worktree add failed: {result.stderr.strip() or fallback.stderr.strip()}")


def remove_git_worktree(workspace: Path, path: Path) -> None:
    result = _git(workspace, "worktree", "remove", str(path))
    if result.returncode != 0:
        raise RuntimeError(f"git worktree remove failed: {result.stderr.strip()}")
