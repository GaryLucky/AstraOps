"""Resolve the server-owned workspace, model and static files."""
import os
from pathlib import Path

from astraops.config import AstraConfig, bundled_skills_dir, checkout_root


def load_runtime_config() -> AstraConfig:
    checkout = checkout_root()
    default_workspace = checkout / "workspace" if checkout is not None else Path.cwd()
    workspace = Path(os.environ.get("ASTRAOPS_WEB_WORKSPACE") or default_workspace)
    env_file = checkout / ".env" if checkout is not None else Path.cwd() / ".env"
    config = AstraConfig.from_env(workspace=workspace, env_file=env_file)
    config.skills_fallback_dir = bundled_skills_dir()
    return config


def frontend_dir() -> Path:
    checkout = checkout_root()
    if checkout is not None:
        return checkout / "frontend"
    return Path(__file__).resolve().parents[1] / "_frontend"
