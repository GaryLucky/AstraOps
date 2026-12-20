"""SecurityPolicyEngine: Pure safety policy gates plugged into EventBus interceptors & LangGraph interrupt()."""
from __future__ import annotations

from collections.abc import Callable, Set as AbstractSet
from pathlib import Path
import re
from typing import Any, Literal

from backend.app.agent.engines.bus.events import EventBus, InterceptVerdict
from backend.app.agent.engines.skills import MAX_SKILL_BODY, MAX_SKILL_DESCRIPTION, SKILL_NAME_RE
from backend.app.infra.storage import WorkspaceBoundaryError
from .models import DEFAULT_PERMISSION_MODE, PermissionMode
from .roles import CONFIRM_TOOLS, FILES, READ_ONLY, SKILL_TOOLS, STATE_MUTATING_TOOLS, WRITES, file_target, path_kind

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
        builtin_skill_names: Callable[[], AbstractSet[str]] | None = None,
    ) -> None:
        self.workspace = workspace.resolve()
        self.shell_approval = shell_approval
        self.deny_list = deny_list
        self.builtin_skill_names = builtin_skill_names or (lambda: frozenset())
        self.mcp_policies: dict[str, Literal["allow", "confirm", "deny"]] = {}
        self.confirm_tools: set[str] = set(CONFIRM_TOOLS)
        if event_bus is not None:
            event_bus.register_interceptor("pre_tool_use", self.evaluate_tool_context, priority=10)

    def set_mcp_policy(self, normalized_tool_name: str, policy: Literal["allow", "confirm", "deny"]) -> None:
        self.mcp_policies[normalized_tool_name] = policy

    def require_confirmation(self, *tool_names: str) -> None:
        """Mark named tools as approval-gated so their LLM schemas include `intent`."""
        self.confirm_tools.update(name.lower() for name in tool_names if name)

    def requires_approval_intent(
        self, tool_name: str, *, mode: PermissionMode = DEFAULT_PERMISSION_MODE
    ) -> bool:
        """Return True if calling `tool_name` under `mode` may require human or AI review."""
        if tool_name == "bash":
            return self.shell_approval != "never"
        if tool_name.startswith("mcp__"):
            return self.mcp_policies.get(tool_name, "confirm") == "confirm"
        if tool_name in SKILL_TOOLS:
            return True
        if mode == "read_only" and tool_name in STATE_MUTATING_TOOLS:
            return True
        return tool_name in FILES or tool_name.lower() in self.confirm_tools

    def _gated_action(self, mode: PermissionMode) -> Literal["review", "confirm"]:
        return "review" if mode in {"auto_review", "ai_full"} else "confirm"

    def evaluate_tool_call(
        self,
        tool_name: str,
        tool_args: dict[str, Any],
        *,
        effective_root: Path | None = None,
        role: str = "lead",
        granted: bool = False,
        mode: PermissionMode = DEFAULT_PERMISSION_MODE,
    ) -> InterceptVerdict:
        root = (effective_root or self.workspace).resolve()

        if role == "subagent" and tool_name not in READ_ONLY:
            return InterceptVerdict("deny", "Permission denied: read-only subagent")
        if tool_name == "bash":
            command = tool_args.get("command")
            if not isinstance(command, str) or not command.strip():
                return InterceptVerdict("deny", "Permission denied: shell command must be a non-empty string")
            lowered = command.lower()
            for pattern in self.deny_list:
                if pattern.lower() in lowered:
                    return InterceptVerdict("deny", f"Permission denied: '{pattern.strip()}' is on the deny list")
            if role == "teammate" or self.shell_approval == "always" or (
                self.shell_approval == "destructive_only" and is_destructive_command(command)
            ):
                return InterceptVerdict(
                    self._gated_action(mode),
                    "Shell 可访问主机资源，每次执行都需确认。",
                )

        if tool_name in FILES:
            raw_path = tool_args.get("path")
            if not isinstance(raw_path, str) or not raw_path.strip():
                return InterceptVerdict("deny", "Permission denied: file path must be a non-empty string")
            try:
                target = file_target(root, raw_path, read_only=role == "subagent")
            except WorkspaceBoundaryError:
                return InterceptVerdict("deny", f"Permission denied: path '{raw_path}' is outside the workspace")
            except (OSError, ValueError, RuntimeError):
                return InterceptVerdict("deny", "Permission denied: protected or invalid file")
            if path_kind(root, target) == "sensitive":
                if mode == "ai_full":
                    return InterceptVerdict(
                        "deny",
                        "Permission denied by Auto Review: 全权 AI 审批模式下禁止直接通过文件工具读写敏感文件或 skills/ 目录。\n"
                        "Suggested alternative: 如需管理或读取技能请改用 load_skill / save_skill 工具；"
                        "如需读写配置示例请改用非敏感文件名（如 env.template 或 config.example.json）后重新提交 AI 审批。",
                    )
                return InterceptVerdict("confirm", "敏感文件只允许单次授权。")
            if tool_name in WRITES and mode == "read_only" and not granted:
                return InterceptVerdict("escalate" if role == "teammate" else "confirm", "写入文件需要用户授权。")

        if tool_name in {"delete_skill", "set_skill_enabled"}:
            source = tool_args.get("source")
            name = tool_args.get("name")
            if (role != "lead" or source not in ("builtin", "workspace", "global")
                    or not isinstance(name, str) or not SKILL_NAME_RE.fullmatch(name)):
                return InterceptVerdict("deny", "仅主代理可管理指定层级的技能。")
            if tool_name == "delete_skill":
                if source == "builtin":
                    return InterceptVerdict("deny", "内置技能只允许启停。")
                return InterceptVerdict(
                    "review" if mode == "ai_full" else "confirm",
                    "将删除该技能的整个目录，包括脚本和附件。",
                )
            if type(tool_args.get("enabled")) is not bool:
                return InterceptVerdict("deny", "启用状态必须是布尔值。")
            scope = "所有工作区" if source == "global" else "当前工作区"
            action = "启用" if tool_args["enabled"] else "停用"
            return InterceptVerdict(
                "review" if mode == "ai_full" else "confirm",
                f"将在{scope}{action}技能 {name}。",
            )

        if tool_name == "save_skill":
            if role != "lead":
                return InterceptVerdict("deny", "Permission denied: only the lead agent may save skills")
            scope = tool_args.get("scope", "workspace")
            name = str(tool_args.get("name", "")).strip()
            desc = " ".join(str(tool_args.get("description", "")).split()).strip()
            body = str(tool_args.get("body", "")).strip()
            if scope not in {"workspace", "global"} or not SKILL_NAME_RE.fullmatch(name):
                return InterceptVerdict("deny", "Permission denied: invalid skill name or scope")
            if not desc or len(desc) > MAX_SKILL_DESCRIPTION or not body or len(body.encode("utf-8")) > MAX_SKILL_BODY:
                return InterceptVerdict("deny", "Permission denied: skill description or body out of bounds")
            if name in self.builtin_skill_names():
                return InterceptVerdict(
                    "deny",
                    f"Permission denied: built-in skill '{name}' is reserved and cannot be overwritten",
                )
            if scope == "global":
                return InterceptVerdict(
                    "review" if mode == "ai_full" else "confirm",
                    "写入全局 skill 会影响本机所有 Agent，需要审查确认。",
                )
            if mode == "read_only":
                return InterceptVerdict("confirm", "只读模式下新增工作区 skill 需要用户授权。")
            if mode in {"auto_review", "ai_full"}:
                return InterceptVerdict("review", "新增工作区 skill 交由独立审查 Agent 判断。")
            return InterceptVerdict("allow")

        if tool_name.startswith("mcp__"):
            policy = self.mcp_policies.get(tool_name, "confirm")
            if policy == "deny":
                return InterceptVerdict("deny", f"Permission denied: MCP tool '{tool_name}' is blocked by host policy")
            if policy == "confirm":
                return InterceptVerdict(
                    self._gated_action(mode),
                    f"Approval required for MCP tool: {tool_name}",
                    metadata={"tool": tool_name, "args": tool_args},
                )

        if mode == "read_only" and tool_name in STATE_MUTATING_TOOLS:
            return InterceptVerdict("confirm", f"只读模式下执行 {tool_name} 需要用户授权。")

        if tool_name.lower() in self.confirm_tools:
            return InterceptVerdict(self._gated_action(mode), f"请确认执行 {tool_name}。")
        return InterceptVerdict("allow")

    def evaluate_tool_context(self, context: dict[str, Any]) -> InterceptVerdict:
        raw_mode = context.get("mode")
        mode: PermissionMode = (
            raw_mode
            if raw_mode in {"read_only", "auto", "auto_review", "ai_full"}
            else DEFAULT_PERMISSION_MODE
        )
        return self.evaluate_tool_call(
            tool_name=str(context.get("name", "")),
            tool_args=dict(context.get("args", {}) or {}),
            effective_root=context.get("cwd"),
            role=context.get("role", "lead"),
            granted=bool(context.get("granted")),
            mode=mode,
        )
