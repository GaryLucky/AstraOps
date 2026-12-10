"""Shared dotenv loading for the CLI and Web runtime."""
from pathlib import Path

from dotenv import load_dotenv

from .paths import default_env_file


def load_config_environment(env_file: Path | None) -> None:
    default = default_env_file()
    if default.is_file():
        load_dotenv(default, override=False)
    if env_file is not None and env_file.is_file():
        load_dotenv(env_file, override=True)
