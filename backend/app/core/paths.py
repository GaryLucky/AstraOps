"""Locate resources in a source checkout, editable install or wheel."""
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


def default_global_skills_dir() -> Path:
    return (Path.home() / ".astraops" / "skills").resolve()
