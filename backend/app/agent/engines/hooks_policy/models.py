"""Immutable host identity, permission modes, and canonical tool-call binding."""
from dataclasses import asdict, dataclass
from hashlib import sha256
import json
from pathlib import Path
from typing import Any, Literal

PermissionMode = Literal["read_only", "auto", "auto_review", "ai_full"]
DEFAULT_PERMISSION_MODE: PermissionMode = "auto"
PERMISSION_MODES: tuple[PermissionMode, ...] = ("read_only", "auto", "auto_review", "ai_full")
PERMISSION_MODE_LABELS: dict[PermissionMode, str] = {
    "read_only": "Read Only（只读模式）",
    "auto": "Auto / Default（默认模式）",
    "auto_review": "Auto Review（自动审批模式）",
    "ai_full": "AI Full（全权 AI 审批模式）",
}
_MODE_ALIASES: dict[str, PermissionMode] = {
    "read_only": "read_only",
    "readonly": "read_only",
    "read-only": "read_only",
    "ro": "read_only",
    "auto": "auto",
    "default": "auto",
    "auto_review": "auto_review",
    "autoreview": "auto_review",
    "auto-review": "auto_review",
    "review": "auto_review",
    "ai_full": "ai_full",
    "aifull": "ai_full",
    "ai-full": "ai_full",
    "full_ai": "ai_full",
    "full-ai": "ai_full",
    "ai_autonomous": "ai_full",
    "ai_decide": "ai_full",
    "ai": "ai_full",
}


def normalize_permission_mode(value: str | None) -> PermissionMode:
    if not value:
        return DEFAULT_PERMISSION_MODE
    key = value.strip().lower()
    if key not in _MODE_ALIASES:
        raise ValueError(f"不支持的权限模式 '{value}'，可选：read_only、auto、auto_review、ai_full。")
    return _MODE_ALIASES[key]


def digest(value: Any) -> str:
    return sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, default=str,
                             separators=(",", ":")).encode()).hexdigest()


@dataclass(frozen=True)
class PermissionContext:
    thread_id: str
    role: str
    actor: str
    instance: str
    task_id: str | None
    version: int
    cwd: Path
    message_id: str

    @property
    def binding(self) -> str:
        return digest({**asdict(self), "message_id": "" if self.task_id else self.message_id})


@dataclass(frozen=True)
class Call:
    context: PermissionContext
    id: str
    tool: str
    fingerprint: str
    target: Path | None
    kind: str
    action: str
    reason: str
    grant_id: str | None = None
    review_note: str = ""

    @property
    def grantable(self) -> bool:
        return self.kind == "ordinary" and self.tool in {"write_file", "edit_file"} and bool(
            self.context.task_id or self.context.message_id)
