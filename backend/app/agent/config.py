"""Typed settings for an AstraOps runtime instance."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from backend.app.agent.engines.hooks_policy.models import (
    DEFAULT_PERMISSION_MODE,
    PermissionMode,
    normalize_permission_mode,
)
from backend.app.core.environment import infer_provider, load_config_environment, provider_credentials
from backend.app.core.paths import default_global_skills_dir


class AstraConfig(BaseModel):
    """Explicit runtime configuration for an AstraOps workspace instance."""

    workspace: Path = Field(default_factory=Path.cwd)
    model_id: str = "claude-3-5-sonnet-latest"
    evaluator_model_id: str | None = None
    reviewer_model_id: str | None = None
    fallback_model_id: str | None = None
    default_permission_mode: PermissionMode = DEFAULT_PERMISSION_MODE
    provider: str | None = None
    api_key: str | None = Field(default=None, repr=False)
    auth_mode: Literal["api_key", "bearer"] = "api_key"
    base_url: str | None = None

    max_turns: int = 40
    default_max_tokens: int = 8000
    escalated_max_tokens: int = 16000
    max_retries: int = 3

    context_limit: int = 50000
    persist_threshold: int = 30000
    keep_recent_tool_results: int = 3
    memory_mode: Literal["hybrid", "keyword", "off"] = "hybrid"
    compaction_mode: Literal["full", "fast_no_llm", "off"] = "full"

    goal_block_cap: int = 8
    workflow_concurrency: int = 8
    workflow_agent_cap: int = 1000

    skills_fallback_dir: Path | None = None
    global_skills_dir: Path | None = None
    mcp_config_path: Path | None = None

    def resolved_workspace(self) -> Path:
        ws = self.workspace.resolve()
        ws.mkdir(parents=True, exist_ok=True)
        return ws

    @classmethod
    def from_env(
        cls,
        *,
        workspace: Path | None = None,
        env_file: Path | None = None,
        max_turns: int = 40,
    ) -> AstraConfig:
        load_config_environment(env_file)

        provider = (os.getenv("LLM_PROVIDER") or "").strip().lower() or None
        model_id = (os.getenv("MODEL_ID") or "").strip() or "deepseek-chat"

        inferred_provider = "anthropic" if provider == "claude" else provider or infer_provider(model_id)
        api_key, base_url, auth_mode = provider_credentials(inferred_provider)
        if inferred_provider == "deepseek" and not api_key:
            api_key = os.getenv("OPENAI_API_KEY")

        raw_mode = (os.getenv("DEFAULT_PERMISSION_MODE") or "").strip()
        try:
            perm_mode = normalize_permission_mode(raw_mode) if raw_mode else DEFAULT_PERMISSION_MODE
        except ValueError:
            perm_mode = DEFAULT_PERMISSION_MODE

        raw_global_skills = (os.getenv("ASTRAOPS_GLOBAL_SKILLS_DIR") or "").strip()
        global_skills = (
            Path(raw_global_skills).expanduser().resolve()
            if raw_global_skills
            else default_global_skills_dir()
        )

        raw_mem_mode = (os.getenv("ASTRAOPS_MEMORY_MODE") or "").strip().lower()
        mem_mode: Literal["hybrid", "keyword", "off"] = (
            raw_mem_mode if raw_mem_mode in {"hybrid", "keyword", "off"} else "hybrid"  # type: ignore[assignment]
        )
        raw_comp_mode = (os.getenv("ASTRAOPS_COMPACTION_MODE") or "").strip().lower()
        comp_mode: Literal["full", "fast_no_llm", "off"] = (
            raw_comp_mode if raw_comp_mode in {"full", "fast_no_llm", "off"} else "full"  # type: ignore[assignment]
        )

        return cls(
            workspace=(workspace or Path.cwd()).resolve(),
            model_id=model_id,
            evaluator_model_id=os.getenv("GOAL_EVALUATOR_MODEL_ID") or None,
            reviewer_model_id=os.getenv("PERMISSION_REVIEW_MODEL_ID") or None,
            fallback_model_id=os.getenv("FALLBACK_MODEL_ID") or None,
            default_permission_mode=perm_mode,
            provider=inferred_provider,
            auth_mode=auth_mode,
            api_key=api_key,
            base_url=base_url,
            max_turns=max_turns,
            memory_mode=mem_mode,
            compaction_mode=comp_mode,
            global_skills_dir=global_skills,
        )
