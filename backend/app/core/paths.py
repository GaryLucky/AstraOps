"""Locate resources in a source checkout, editable install or wheel."""
import os
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent


def checkout_root() -> Path | None:
    root = APP_DIR.parents[1]
    if (root / "pyproject.toml").is_file() and (root / "main.py").is_file():
        return root
    return None


def default_env_file() -> Path:
    root = checkout_root()
    if root is not None and (root / ".env").is_file():
        return root / ".env"
    return Path.cwd() / ".env"


def bundled_skills_dir() -> Path | None:
    skills = APP_DIR / "agent" / "skills"
    return skills if skills.is_dir() else None


def default_astraops_home() -> Path:
    override = (os.environ.get("ASTRAOPS_HOME") or "").strip()
    if override:
        return Path(override).expanduser().resolve()
    return (Path.home() / ".astraops").resolve()


def default_global_skills_dir() -> Path:
    return default_astraops_home() / "skills"


def default_workspaces_file() -> Path:
    return default_astraops_home() / "workspaces.json"


def default_global_connections_file() -> Path:
    return default_astraops_home() / "model-connections.json"
