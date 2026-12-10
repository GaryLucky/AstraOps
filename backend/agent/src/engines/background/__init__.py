"""Public API for background tasks and shell process management."""

from astraops.engines.background.engine import BackgroundEngine, BackgroundTaskRecord
from astraops.engines.background.process import (
    format_shell_result,
    run_shell_command_sync,
    terminate_process_tree,
)

__all__ = [
    "BackgroundEngine",
    "BackgroundTaskRecord",
    "format_shell_result",
    "run_shell_command_sync",
    "terminate_process_tree",
]
