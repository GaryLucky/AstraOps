"""Settings specific to the local Web service."""
import os
from pathlib import Path

from backend.app.agent.config import AstraConfig

from .paths import bundled_skills_dir, checkout_root, default_env_file

WEB_ALLOWED_HOSTS = ("localhost", "127.0.0.1")
WEB_LOCAL_PEERS = frozenset({"127.0.0.1", "::1"})


def load_runtime_config() -> AstraConfig:
    checkout = checkout_root()
    default_workspace = checkout / "workspace" if checkout is not None else Path.cwd()
    workspace = Path(os.environ.get("ASTRAOPS_WEB_WORKSPACE") or default_workspace)
    config = AstraConfig.from_env(workspace=workspace, env_file=default_env_file())
    config.skills_fallback_dir = bundled_skills_dir()
    return config
