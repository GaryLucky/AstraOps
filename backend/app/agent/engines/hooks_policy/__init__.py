"""Public API for tool approval and policy checks."""

from backend.app.agent.engines.hooks_policy.engine import (
    DEFAULT_DENY_LIST,
    DESTRUCTIVE_CMD_RE,
    DESTRUCTIVE_SUBSTRINGS,
    SecurityPolicyEngine,
    is_destructive_command,
)

__all__ = [
    "DEFAULT_DENY_LIST",
    "DESTRUCTIVE_CMD_RE",
    "DESTRUCTIVE_SUBSTRINGS",
    "SecurityPolicyEngine",
    "is_destructive_command",
]
