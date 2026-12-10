"""SecurityPolicyEngine: Pure safety policy gates plugged into EventBus interceptors & LangGraph interrupt()."""
from __future__ import annotations

from pathlib import Path
import re
from typing import Any, Literal

from backend.app.agent.engines.bus.events import EventBus, InterceptVerdict
from backend.app.infra.storage import WorkspaceBoundaryError, safe_workspace_path

DEFAULT_DENY_LIST = (
    "rm -rf /",
    "sudo ",
    "shutdown",
    "reboot",
    "mkfs",
    "dd if=",
    "format c:",
)
DESTRUCTIVE_CMD_RE = re.compile(r"(?i)(?:^|[;&|()\n])\s*(?:rm|del|Remove-Item)(?=\s|$|[;&|()])")
DESTRUCTIVE_SUBSTRINGS = ("rm ", "> /etc/", "chmod 777", "git push --force", "git reset --hard")


def is_destructive_command(command: str) -> bool:
    return bool(DESTRUCTIVE_CMD_RE.search(command)) or any(
        kw.lower() in command.lower() for kw in DESTRUCTIVE_SUBSTRINGS
    )


class SecurityPolicyEngine:
    """Evaluates tool calls and produces allow / deny / confirm verdicts.

    Unlike legacy s15, this engine NEVER reads stdin directly; 'confirm' verdicts
    are turned into LangGraph `interrupt()` pauses by the `permission_gate` node!
    """

    def __init__(
        self,
        workspace: Path,
        *,
        event_bus: EventBus | None = None,
        shell_approval: Literal["always", "destructive_only", "never"] = "destructive_only",
        deny_list: tuple[str, ...] = DEFAULT_DENY_LIST,
    ) -> None:
        self.workspace = workspace.resolve()
        self.shell_approval = shell_approval
        self.deny_list = deny_list
        self.mcp_policies: dict[str, Literal["allow", "confirm", "deny"]] = {}
        self.confirm_tools: set[str] = set()
        if event_bus is not None:
            event_bus.register_interceptor("pre_tool_use", self.evaluate_tool_context, priority=10)

    def set_mcp_policy(self, normalized_tool_name: str, policy: Literal["allow", "confirm", "deny"]) -> None:
        self.mcp_policies[normalized_tool_name] = policy

    def require_confirmation(self, *tool_names: str) -> None:
        """Mark named tools as approval-gated so their LLM schemas include `intent`."""
        self.confirm_tools.update(name.lower() for name in tool_names if name)

    def requires_approval_intent(self, tool_name: str) -> bool:
        """Return True if calling `tool_name` may require human confirmation."""
        if tool_name == "bash":
            return self.shell_approval != "never"
        if tool_name.startswith("mcp__"):
            return self.mcp_policies.get(tool_name, "confirm") == "confirm"
        return tool_name.lower() in self.confirm_tools

    def evaluate_tool_call(
        self,
        tool_name: str,
        tool_args: dict[str, Any],
        *,
        effective_root: Path | None = None,
    ) -> InterceptVerdict:
        root = (effective_root or self.workspace).resolve()

        if tool_name == "bash":
            command = tool_args.get("command")
            if not isinstance(command, str) or not command.strip():
                return InterceptVerdict("deny", "Permission denied: shell command must be a non-empty string")
            lowered = command.lower()
            for pattern in self.deny_list:
                if pattern.lower() in lowered:
                    return InterceptVerdict("deny", f"Permission denied: '{pattern.strip()}' is on the deny list")
            if self.shell_approval == "always" or (
                self.shell_approval == "destructive_only" and is_destructive_command(command)
            ):
                return InterceptVerdict(
                    "confirm",
                    f"Approval required for shell command: {command}",
                    metadata={"tool": tool_name, "command": command},
                )

        if tool_name in {"read_file", "write_file", "edit_file"}:
            raw_path = tool_args.get("path")
            if not isinstance(raw_path, str) or not raw_path.strip():
                return InterceptVerdict("deny", "Permission denied: file path must be a non-empty string")
            try:
                safe_workspace_path(root, raw_path)
            except WorkspaceBoundaryError:
                return InterceptVerdict("deny", f"Permission denied: path '{raw_path}' is outside the workspace")

        if tool_name.startswith("mcp__"):
            policy = self.mcp_policies.get(tool_name, "confirm")
            if policy == "deny":
                return InterceptVerdict("deny", f"Permission denied: MCP tool '{tool_name}' is blocked by host policy")
            if policy == "confirm":
                return InterceptVerdict(
                    "confirm",
                    f"Approval required for MCP tool: {tool_name}",
                    metadata={"tool": tool_name, "args": tool_args},
                )

        return InterceptVerdict("allow")

    def evaluate_tool_context(self, context: dict[str, Any]) -> InterceptVerdict:
        return self.evaluate_tool_call(
            tool_name=str(context.get("name", "")),
            tool_args=dict(context.get("args", {}) or {}),
            effective_root=context.get("cwd"),
        )
