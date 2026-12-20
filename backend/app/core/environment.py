"""Shared dotenv loading for the CLI and Web runtime."""
import os
from pathlib import Path
from typing import Literal

from dotenv import load_dotenv

from .paths import default_env_file


def infer_provider(model_id: str) -> str:
    name = model_id.lower()
    if "deepseek" in name:
        return "deepseek"
    if name.startswith(("gpt-", "o1", "o3", "o4")):
        return "openai"
    return "anthropic"


def provider_credentials(provider: str) -> tuple[str | None, str | None, Literal["api_key", "bearer"]]:
    prefix = provider.upper() if provider in {"deepseek", "openai"} else "ANTHROPIC"
    base = os.getenv(f"{prefix}_BASE_URL") or None
    key = os.getenv(f"{prefix}_API_KEY")
    if prefix == "ANTHROPIC" and not key and os.getenv("ANTHROPIC_AUTH_TOKEN"):
        return os.getenv("ANTHROPIC_AUTH_TOKEN"), base, "bearer"
    return key, base, "api_key"


def load_config_environment(env_file: Path | None) -> None:
    default = default_env_file()
    if default.is_file():
        load_dotenv(default, override=False)
    if env_file is not None and env_file.is_file():
        load_dotenv(env_file, override=True)
