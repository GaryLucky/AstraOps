"""Workspace-specific Web model profiles. Stored keys are bound to their protocol and endpoint."""
from __future__ import annotations

from contextlib import suppress
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from backend.app.agent.config import AstraConfig
from backend.app.core.environment import infer_provider, provider_credentials
from backend.app.infra.model_factory import connection_base_url
from backend.app.infra.storage import atomic_write_json, read_json_or_default

Provider = Literal["anthropic", "openai", "deepseek"]
DEFAULT_BASES = {
    "anthropic": "https://api.anthropic.com",
    "openai": "https://api.openai.com/v1",
    "deepseek": "https://api.deepseek.com",
}


class ModelConnection(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    provider: Provider
    model_id: str = Field(min_length=1, max_length=256)
    base_url: str = Field(default="", max_length=2048)
    api_key: str = Field(default="", max_length=8192, repr=False)
    auth_mode: Literal["api_key", "bearer"] = "api_key"

    @field_validator("model_id", "api_key")
    @classmethod
    def single_line(cls, value: str) -> str:
        if not value.isprintable():
            raise ValueError("Invalid model or API key")
        return value

    @model_validator(mode="after")
    def normalize(self) -> ModelConnection:
        if self.provider != "anthropic" and self.auth_mode != "api_key":
            raise ValueError("Bearer option applies to Anthropic only")
        url = self.base_url or DEFAULT_BASES[self.provider]
        parts = urlsplit(url)
        if (parts.scheme not in {"http", "https"} or not parts.hostname or parts.port == 0
                or parts.username is not None or parts.query or parts.fragment or "\\" in url
                or any(ch.isspace() for ch in url)):
            raise ValueError("Invalid API base URL")
        self.base_url = connection_base_url(self.provider, url)
        return self


class ModelConnections:
    def __init__(
        self,
        defaults: AstraConfig,
        *,
        include_environment: bool = False,
        global_path: Path | None = None,
        shared_seed: dict | None = None,
    ):
        self.defaults = defaults
        self.path = defaults.workspace / ".agent" / "model-connections.json"
        self.global_path = global_path
        self._has_seed = False
        provider = defaults.provider or infer_provider(defaults.model_id)
        if provider == "claude":
            provider = "anthropic"
        self.default_provider = provider
        self.env_keys: dict[tuple[str, str, str], str] = {}
        self.profiles: dict[str, ModelConnection] = {}
        if provider in DEFAULT_BASES:
            self.profiles[provider] = ModelConnection(
                provider=provider, model_id=defaults.model_id, base_url=defaults.base_url or "",
                auth_mode=defaults.auth_mode,
            )
            item = self.profiles[provider]
            self.env_keys[provider, item.base_url, item.auth_mode] = defaults.api_key or ""
        if include_environment:
            for other in DEFAULT_BASES:
                if other == provider:
                    continue
                key, base, mode = provider_credentials(other)
                if key:
                    try:
                        candidate = ModelConnection(provider=other, model_id="unused", base_url=base or "", auth_mode=mode)
                    except ValueError:
                        continue
                    self.env_keys[other, candidate.base_url, mode] = key
        self.active = provider

        if shared_seed and isinstance(shared_seed.get("profiles"), list):
            self._apply_saved_payload(shared_seed)
            self._has_seed = True

        global_saved = read_json_or_default(self.global_path, None) if self.global_path is not None else None
        if isinstance(global_saved, dict) and isinstance(global_saved.get("profiles"), list):
            self._apply_saved_payload(global_saved)
            self._has_seed = True

        saved = read_json_or_default(self.path, None)
        if isinstance(saved, dict) and isinstance(saved.get("profiles"), list):
            self._apply_saved_payload(saved)
            self._has_seed = True
            if self.global_path is not None and not self.global_path.is_file():
                with suppress(OSError):
                    atomic_write_json(self.global_path, saved)

    def _apply_saved_payload(self, saved: dict) -> None:
        for raw in saved.get("profiles", []):
            try:
                profile = ModelConnection.model_validate(raw)
            except Exception:
                continue
            self.profiles[profile.provider] = profile
        if isinstance(saved.get("active"), str) and saved["active"]:
            self.active = saved["active"]

    def export_payload(self) -> dict | None:
        if not self.profiles:
            return None
        return {
            "active": self.active,
            "profiles": [item.model_dump() for item in self.profiles.values()],
        }

    def key_for(self, profile: ModelConnection) -> str:
        if profile.api_key:
            return profile.api_key
        current = self.profiles.get(profile.provider)
        if current and current.base_url == profile.base_url and current.auth_mode == profile.auth_mode and current.api_key:
            return current.api_key
        return self.env_keys.get((profile.provider, profile.base_url, profile.auth_mode), "")

    def public(self) -> dict:
        return {
            "active": self.active,
            "profiles": [
                {**item.model_dump(exclude={"api_key"}), "has_api_key": bool(self.key_for(item))}
                for item in self.profiles.values()
            ] + [
                dict(provider=provider, base_url=base, model_id="", auth_mode=mode, has_api_key=True)
                for (provider, base, mode), key in self.env_keys.items() if key and provider not in self.profiles
            ],
        }

    def config_for(self, profile: ModelConnection) -> AstraConfig:
        updates = profile.model_dump()
        updates["api_key"] = self.key_for(profile) or None
        if (profile.provider != self.default_provider or profile.model_id != self.defaults.model_id
                or profile.base_url != connection_base_url(profile.provider, self.defaults.base_url or DEFAULT_BASES[profile.provider])):
            # Role-specific model IDs from another deployment need not exist on this one.
            updates.update(evaluator_model_id=None, reviewer_model_id=None, fallback_model_id=None)
        return self.defaults.model_copy(update=updates)

    def startup_config(self) -> AstraConfig:
        has_saved = (
            self._has_seed
            or self.path.is_file()
            or (self.global_path is not None and self.global_path.is_file())
        )
        if self.active not in self.profiles or not has_saved:
            return self.defaults
        return self.config_for(self.profiles[self.active])

    def save(self, profile: ModelConnection) -> None:
        current = self.profiles.get(profile.provider)
        if not profile.api_key and current and current.base_url == profile.base_url and current.auth_mode == profile.auth_mode:
            profile = profile.model_copy(update={"api_key": current.api_key})
        profiles = {**self.profiles, profile.provider: profile}
        payload = {
            "active": profile.provider,
            "profiles": [item.model_dump() for item in profiles.values()],
        }
        atomic_write_json(self.path, payload)
        if self.global_path is not None:
            with suppress(OSError):
                atomic_write_json(self.global_path, payload)
        self.profiles = profiles
        self.active = profile.provider
        self._has_seed = True
