"""Host-side role and path boundaries shared by policy and filesystem tools."""
from pathlib import Path

from backend.app.infra.storage import safe_workspace_path

WRITES = {"write_file", "edit_file"}
FILES = WRITES | {"read_file"}
READ_ONLY = {"read_file", "glob"}
SKILL_TOOLS = {"save_skill", "delete_skill", "set_skill_enabled"}
STATE_MUTATING_TOOLS = {
    "create_task", "update_task", "claim_task", "complete_task", "schedule_cron", "cancel_cron",
}
CONFIRM_TOOLS = {"spawn_teammate", "subagent", "workflow", "connect_mcp", "create_worktree", "remove_worktree"}
INTERNAL = {".agent", ".tasks", ".git", ".mailboxes", ".worktrees", ".task_outputs",
            ".transcripts", ".scheduled_tasks.json", ".memory", ".mcp.json", "mcp.json", ".skills"}


def path_kind(root: Path, target: Path) -> str:
    parts = [part.casefold().rstrip(" .") for part in target.relative_to(root.resolve()).parts]
    if any(p in INTERNAL or ":" in p or not p for p in parts):
        return "internal"
    if parts and parts[0] == "skills":
        return "sensitive"
    if any(p.startswith(".env") or p in {".ssh", ".aws", ".gnupg", ".npmrc", ".netrc",
            "credentials", "credentials.json", "secrets.json", "id_rsa", "id_ed25519", "id_ecdsa"}
            or p.endswith((".key", ".pem", ".pfx", ".p12", ".ppk")) for p in parts):
        return "sensitive"
    return "ordinary"


def file_target(root: Path, path: str, *, read_only: bool = False) -> Path:
    target = safe_workspace_path(root, path)
    kind = path_kind(root, target)
    if kind == "internal" or (read_only and kind == "sensitive"):
        raise PermissionError("Permission denied: protected workspace file")
    if target == root.resolve() or target.is_dir():
        raise PermissionError("Permission denied: expected a file")
    if target.is_file() and target.stat().st_nlink > 1:
        raise PermissionError("Permission denied: hard-linked file")
    return target
