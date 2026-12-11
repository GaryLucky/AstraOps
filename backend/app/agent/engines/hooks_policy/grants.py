"""Short-lived capabilities. SQLite is an audit trail, never a source of authority."""
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from .models import Call, PermissionContext


@dataclass(frozen=True)
class Grant:
    id: str
    context: PermissionContext
    path: Path
    directory: bool

    @classmethod
    def issue(cls, call: Call, scope: str) -> "Grant":
        if not call.grantable or call.target is None or scope not in {"task", "file"}:
            raise ValueError("该操作只能单次批准")
        parent = call.target.parent
        directory = scope == "task" and parent != call.context.cwd and parent.is_relative_to(call.context.cwd)
        return cls(uuid4().hex, call.context, parent if directory else call.target, directory)

    def covers(self, context: PermissionContext, path: Path) -> bool:
        return self.context.binding == context.binding and (
            path.is_relative_to(self.path) if self.directory else path == self.path)

    def public(self) -> dict:
        ctx = self.context
        return dict(id=self.id, actor=ctx.actor, role=ctx.role, path=str(self.path),
                    directory=self.directory, task_id=ctx.task_id, version=ctx.version,
                    thread_id=ctx.thread_id, message_id=ctx.message_id)
