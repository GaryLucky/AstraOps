"""TaskWorktreeEngine: Durable Task DAG + Git Worktree isolation (zero globals coupling)."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, dataclass
import json
from pathlib import Path
import re
import secrets
import subprocess
import threading

from astraops.engines.bus.events import EventBus
from astraops.infra.locking import file_lock
from astraops.infra.storage import atomic_write_json

TASK_ID_RE = re.compile(r"^task_[0-9a-f]{8}$")
WORKTREE_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,48}$")


@dataclass
class TaskRecord:
    id: str
    subject: str
    description: str
    status: str  # 'pending' | 'in_progress' | 'completed'
    owner: str | None
    blockedBy: list[str]
    worktree: str | None = None


class TaskWorktreeEngine:
    """Manages persistent Task DAGs, owner assignments, and task-bound Git worktrees.

    Completely eliminates legacy s15 `globals()` reaches by publishing
    `task.assignment_changed` events to `EventBus` and accepting explicit predicates
    (`can_complete_gate` and `is_cwd_busy`).
    """

    def __init__(
        self,
        workspace: Path,
        *,
        event_bus: EventBus | None = None,
        is_cwd_busy: Callable[[Path], bool] | None = None,
        can_complete_gate: Callable[[str, TaskRecord], tuple[bool, str]] | None = None,
    ) -> None:
        self.workspace = workspace.resolve()
        self.tasks_dir = self.workspace / ".tasks"
        self.worktrees_dir = self.workspace / ".worktrees"
        self.lock_path = self.tasks_dir / ".lock"
        self.event_bus = event_bus
        self.is_cwd_busy = is_cwd_busy or (lambda _p: False)
        self.can_complete_gate = can_complete_gate
        self._mem_lock = threading.RLock()
        self._assignments: dict[str, dict[str, object]] = {}
        self._versions: dict[str, int] = {}

    def _task_path(self, task_id: str) -> Path:
        if not isinstance(task_id, str) or not TASK_ID_RE.fullmatch(task_id):
            raise ValueError(f"Invalid task ID: {task_id!r}")
        root = self.tasks_dir.resolve()
        path = (root / f"{task_id}.json").resolve()
        if not root.is_relative_to(self.workspace) or not path.is_relative_to(root):
            raise ValueError(f"Task path escapes store: {task_id!r}")
        return path

    def _advance_version(self, owner: str) -> int:
        with self._mem_lock:
            ver = self._versions.get(owner, 0) + 1
            self._versions[owner] = ver
        if self.event_bus:
            self.event_bus.publish(
                "task.assignment_changed",
                {"owner": owner, "version": ver},
                source="task_worktree",
            )
        return ver

    def assignment_version(self, owner: str) -> int:
        with self._mem_lock:
            return self._versions.get(owner, 0)

    def create_task(self, subject: str, description: str = "") -> TaskRecord:
        clean = subject.strip()
        if not clean:
            raise ValueError("Task subject cannot be empty")
        with file_lock(self.lock_path):
            self.tasks_dir.mkdir(parents=True, exist_ok=True)
            for _ in range(64):
                tid = f"task_{secrets.token_hex(4)}"
                path = self._task_path(tid)
                if path.exists():
                    continue
                rec = TaskRecord(
                    id=tid,
                    subject=clean,
                    description=description,
                    status="pending",
                    owner=None,
                    blockedBy=[],
                )
                atomic_write_json(path, asdict(rec))
                if self.event_bus:
                    self.event_bus.publish("task.created", asdict(rec), source="task_worktree")
                return rec
        raise RuntimeError("Could not allocate unique task ID")

    def load_task(self, task_id: str) -> TaskRecord:
        path = self._task_path(task_id)
        if not path.exists():
            raise ValueError(f"Task not found: {task_id}")
        data = json.loads(path.read_text(encoding="utf-8"))
        return TaskRecord(**data)

    def save_task(self, task: TaskRecord) -> None:
        with file_lock(self.lock_path):
            atomic_write_json(self._task_path(task.id), asdict(task))

    def list_tasks(self) -> list[TaskRecord]:
        if not self.tasks_dir.exists():
            return []
        out: list[TaskRecord] = []
        with file_lock(self.lock_path):
            for p in sorted(self.tasks_dir.glob("task_*.json")):
                try:
                    out.append(TaskRecord(**json.loads(p.read_text(encoding="utf-8"))))
                except Exception:
                    continue
        return out

    def _depends_on(self, task_id: str, target_id: str) -> bool:
        stack = [task_id]
        visited: set[str] = set()
        while stack:
            cur = stack.pop()
            if cur in visited:
                continue
            visited.add(cur)
            try:
                t = self.load_task(cur)
            except ValueError:
                continue
            for dep in t.blockedBy:
                if dep == target_id:
                    return True
                stack.append(dep)
        return False

    def update_task(
        self,
        task_id: str,
        *,
        status: str | None = None,
        add_blocked_by: list[str] | None = None,
    ) -> TaskRecord:
        with file_lock(self.lock_path):
            task = self.load_task(task_id)
            if add_blocked_by:
                for dep_id in add_blocked_by:
                    if dep_id == task_id:
                        raise ValueError("Task cannot depend on itself")
                    _ = self.load_task(dep_id)
                    if self._depends_on(dep_id, task_id):
                        raise ValueError(f"Dependency cycle detected: {dep_id} -> {task_id}")
                    if dep_id not in task.blockedBy:
                        task.blockedBy.append(dep_id)
            if status is not None:
                if status not in {"pending", "in_progress", "completed"}:
                    raise ValueError(f"Invalid task status: {status}")
                task.status = status
            self.save_task(task)
            return task

    def incomplete_dependencies(self, task: TaskRecord) -> list[str]:
        missing: list[str] = []
        for dep_id in task.blockedBy:
            try:
                dep = self.load_task(dep_id)
                if dep.status != "completed":
                    missing.append(dep_id)
            except ValueError:
                missing.append(dep_id)
        return missing

    def claim_task(self, task_id: str, owner: str) -> TaskRecord:
        with file_lock(self.lock_path):
            for existing in self.list_tasks():
                if existing.owner == owner and existing.status == "in_progress" and existing.id != task_id:
                    raise ValueError(f"Owner '{owner}' already has active task {existing.id}")
            task = self.load_task(task_id)
            if task.status == "completed":
                raise ValueError(f"Task {task_id} is already completed")
            if task.owner and task.owner != owner and task.status == "in_progress":
                raise ValueError(f"Task {task_id} is already claimed by '{task.owner}'")
            blockers = self.incomplete_dependencies(task)
            if blockers:
                raise ValueError(f"Task {task_id} is blocked by: {', '.join(blockers)}")
            task.owner = owner
            task.status = "in_progress"
            self.save_task(task)
            cwd = self._worktree_dir(task.worktree) if task.worktree else self.workspace
            with self._mem_lock:
                self._assignments[owner] = {"task_id": task.id, "cwd": cwd}
            self._advance_version(owner)
            return task

    def claim_next_unclaimed(self, owner: str) -> TaskRecord | None:
        with file_lock(self.lock_path):
            for task in self.list_tasks():
                if task.status == "pending" and task.owner is None and not self.incomplete_dependencies(task):
                    return self.claim_task(task.id, owner)
        return None

    def complete_task(self, task_id: str, owner: str | None = None) -> TaskRecord:
        with file_lock(self.lock_path):
            task = self.load_task(task_id)
            effective_owner = owner or task.owner or "agent"
            if task.owner and owner and task.owner != owner:
                raise ValueError(f"Task {task_id} belongs to '{task.owner}', not '{owner}'")
            blockers = self.incomplete_dependencies(task)
            if blockers:
                raise ValueError(f"Cannot complete {task_id}; unfinished dependencies: {', '.join(blockers)}")
            if self.can_complete_gate is not None:
                ok, reason = self.can_complete_gate(effective_owner, task)
                if not ok:
                    raise PermissionError(reason)
            task.status = "completed"
            self.save_task(task)
            self.release_assignment(effective_owner)
            if self.event_bus:
                self.event_bus.publish("task.completed", asdict(task), source="task_worktree")
            return task

    def release_assignment(self, owner: str) -> None:
        with self._mem_lock:
            self._assignments.pop(owner, None)
        if self.event_bus:
            self.event_bus.publish(
                "task.assignment_released", {"owner": owner}, source="task_worktree"
            )

    def cwd_for_owner(self, owner: str = "agent") -> Path:
        with self._mem_lock:
            info = self._assignments.get(owner)
            if info and isinstance(info.get("cwd"), Path):
                return info["cwd"]
        return self.workspace

    # -- Git Worktrees --

    def _worktree_dir(self, name: str) -> Path:
        if not WORKTREE_NAME_RE.fullmatch(name) or name in {".", ".."}:
            raise ValueError(f"Invalid worktree name: {name!r}")
        root = self.worktrees_dir.resolve()
        target = (root / name).resolve()
        if not target.is_relative_to(root):
            raise ValueError(f"Worktree escapes root: {name!r}")
        return target

    def _git(self, *args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *args],
            cwd=str(cwd or self.workspace),
            capture_output=True,
            text=True,
            check=False,
        )

    def create_worktree(self, name: str, task_id: str) -> Path:
        wt_path = self._worktree_dir(name)
        branch = f"wt/{name}"
        with file_lock(self.lock_path):
            task = self.load_task(task_id)
            check = self._git("rev-parse", "--is-inside-work-tree")
            if check.returncode != 0:
                raise RuntimeError("Workspace is not a Git repository; cannot create worktree")
            self.worktrees_dir.mkdir(parents=True, exist_ok=True)
            if not wt_path.exists():
                res = self._git("worktree", "add", "-b", branch, str(wt_path))
                if res.returncode != 0:
                    res2 = self._git("worktree", "add", str(wt_path), branch)
                    if res2.returncode != 0:
                        raise RuntimeError(f"git worktree add failed: {res.stderr.strip() or res2.stderr.strip()}")
            task.worktree = name
            self.save_task(task)
            if task.owner and task.status == "in_progress":
                with self._mem_lock:
                    self._assignments[task.owner] = {"task_id": task.id, "cwd": wt_path}
        if self.event_bus:
            self.event_bus.publish(
                "worktree.created", {"name": name, "task_id": task_id, "path": str(wt_path)}, source="task_worktree"
            )
        return wt_path

    def remove_worktree(self, name: str) -> str:
        wt_path = self._worktree_dir(name)
        if self.is_cwd_busy(wt_path):
            raise RuntimeError(f"Cannot remove worktree '{name}': background tasks are still running inside it")
        with file_lock(self.lock_path):
            for t in self.list_tasks():
                if t.worktree == name and t.status == "in_progress":
                    raise RuntimeError(f"Cannot remove worktree '{name}': task {t.id} is still in progress")
            res = self._git("worktree", "remove", str(wt_path))
            if res.returncode != 0:
                raise RuntimeError(f"git worktree remove failed: {res.stderr.strip()}")
        return f"Removed worktree '{name}'"
