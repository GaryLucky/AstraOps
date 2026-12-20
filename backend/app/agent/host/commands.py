"""Shared command grammar. Web navigation never switches the runtime's CLI session."""
from dataclasses import dataclass
import re

from backend.app.agent.graphs.goal_node import CLEAR_ALIASES, MAX_GOAL_LENGTH
from backend.app.agent.host.sessions import MAX_SESSION_TITLE_LENGTH


@dataclass(frozen=True)
class CommandSpec:
    name: str
    description: str
    usage: str = ""
    aliases: tuple[str, ...] = ()
    cli_only: bool = False


COMMANDS = (
    CommandSpec("goal", "查看目标、设置完成条件或清除目标", "[完成条件 | clear]"),
    CommandSpec("permissions", "查看审批与授权、切换权限模式或撤销授权", "[mode [read_only|auto|auto_review|ai_full] | revoke 授权ID]"),
    CommandSpec("status", "查看会话状态、轮次和用量"),
    CommandSpec("continue", "继续当前目标或上一次请求"),
    CommandSpec("trace", "查看调用记录或切换调用过程显示", "[on | off]"),
    CommandSpec("history", "查看最近的消息，默认 10 条", "[1–100]"),
    CommandSpec("sessions", "列出保存的会话", aliases=("threads",)),
    CommandSpec("skill", "查看技能列表、来源和启用状态"),
    CommandSpec("new", "创建并打开新会话", "[会话 ID]"),
    CommandSpec("use", "打开已有会话", "<会话 ID>", ("resume",)),
    CommandSpec("rename", "重命名当前会话", "<新名称>"),
    CommandSpec("graph", "查看主 Agent 运行图和 Mermaid 源码"),
    CommandSpec("stream", "切换流式文本显示", "<on | off>"),
    CommandSpec("help", "查看命令和用法"),
    CommandSpec("exit", "退出交互终端", cli_only=True),
)
_WEIXIN = CommandSpec("weixin", "绑定个人微信，开启 Agent 对话或接收告警", aliases=("wechat",))
WEB_COMMANDS = tuple(spec for spec in COMMANDS if not spec.cli_only) + (_WEIXIN,)
_BY_NAME = {key: spec for spec in COMMANDS for key in (spec.name, *spec.aliases)}


class CommandError(ValueError):
    """A user-facing command validation error."""


@dataclass(frozen=True)
class Command:
    name: str
    arg: str

    @property
    def clears_goal(self) -> bool:
        return self.name == "goal" and self.arg.lower() in CLEAR_ALIASES

    @property
    def runs_model(self) -> bool:
        return self.name == "continue" or (self.name == "goal" and bool(self.arg) and not self.clears_goal)


def parse_command(prompt: str, *, web: bool = False) -> Command | None:
    text = prompt.strip()
    if web and re.fullmatch(
        r"(?:请)?(?:帮我)?(?:(?:绑定|连接|接入)(?:个人)?微信(?:机器人)?|"
        r"(?:生成|显示|获取)(?:个人)?微信(?:机器人)?(?:绑定)?二维码)[。！!]?", text,
    ):
        return Command("weixin", "")
    if not text.startswith("/"):
        return None
    head, *rest = text.split(maxsplit=1)
    arg = rest[0] if rest else ""
    spec = _BY_NAME.get(head[1:].lower())
    if web and head[1:].lower() in (_WEIXIN.name, *_WEIXIN.aliases):
        spec = _WEIXIN
    if not spec:
        raise CommandError("未知命令，请输入 /help 查看可用命令。")
    if web and spec.cli_only:
        raise CommandError(f"/{spec.name} 仅适用于终端。")
    name = spec.name
    if name == "goal" and len(arg) > MAX_GOAL_LENGTH:
        raise CommandError(f"目标内容不能超过 {MAX_GOAL_LENGTH} 个字符。")
    if name == "rename":
        arg = " ".join(arg.split()).strip()
        if len(arg) > MAX_SESSION_TITLE_LENGTH:
            raise CommandError(f"会话名称不能超过 {MAX_SESSION_TITLE_LENGTH} 个字符。")
    if name == "trace" or name == "stream":
        arg = arg.lower()
    if (not spec.usage and arg
            or name == "permissions" and arg and not re.fullmatch(
                r"revoke [0-9a-f]{32}|mode(?:\s+(?:read_only|readonly|read-only|ro|auto|default|auto_review|autoreview|auto-review|review|ai_full|aifull|ai-full|full_ai|full-ai|ai_autonomous|ai_decide|ai))?",
                arg.strip().lower(),
            )
            or name in {"use", "rename"} and not arg
            or name == "stream" and arg not in {"on", "off"}
            or name == "trace" and arg not in {"", "on", "off"}
            or name == "history" and arg and not re.fullmatch(r"[1-9][0-9]?|100", arg)):
        raise CommandError(f"用法 /{name} {spec.usage}".rstrip())
    if web and name == "new" and arg and not re.fullmatch(r"[\w-]{1,80}", arg):
        raise CommandError("会话 ID 限 1 至 80 个字母、汉字、数字、下划线或连字符。")
    return Command(name, arg)


def continuation_target(state: dict) -> str:
    goal = state.get("goal_active")
    if goal:
        return goal["condition"]
    # Older checkpoints may already contain several generated continuation prefixes.
    return re.sub(r"^(?:Continue the (?:previous request|active goal):\s*)+", "",
                  state.get("active_request", "")).strip()


def help_text() -> str:
    return "\n".join(
        f"/{s.name} {s.usage}  {s.description}" + "".join(f"  /{alias}" for alias in s.aliases)
        for s in COMMANDS
    )
