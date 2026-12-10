"""Zero-side-effect runtime configuration and multi-provider LangChain model factory."""
from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv
from langchain.chat_models import init_chat_model
from langchain_core.language_models.chat_models import BaseChatModel
from pydantic import BaseModel, Field

from astraops.infra.llm import AnthropicMessagesChatModel


def checkout_root() -> Path | None:
    """Locate repository files for source and editable installations."""
    source = Path(__file__).resolve().parent
    if source.parts[-3:] == ("backend", "agent", "src"):
        return source.parents[2]
    return None


def bundled_skills_dir() -> Path | None:
    """Locate bundled skills in the checkout or in an installed wheel."""
    root = checkout_root()
    if root is not None:
        skills = root / "backend" / "agent" / "skills"
    else:
        skills = Path(__file__).resolve().parent / "_bundled_skills"
    return skills if skills.is_dir() else None


class AstraConfig(BaseModel):
    """Explicit runtime configuration for an AstraOps workspace instance."""

    workspace: Path = Field(default_factory=Path.cwd)
    model_id: str = "claude-3-5-sonnet-latest"
    evaluator_model_id: str | None = None
    fallback_model_id: str | None = None
    provider: str | None = None
    api_key: str | None = None
    base_url: str | None = None

    max_turns: int = 40
    default_max_tokens: int = 8000
    escalated_max_tokens: int = 16000
    max_retries: int = 3

    context_limit: int = 50000
    persist_threshold: int = 30000
    keep_recent_tool_results: int = 3

    goal_block_cap: int = 8
    workflow_concurrency: int = 8
    workflow_agent_cap: int = 1000

    skills_fallback_dir: Path | None = None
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
        root = checkout_root()
        repo_env = root / ".env" if root is not None else None
        if repo_env is not None and repo_env.is_file():
            load_dotenv(repo_env, override=False)
        if env_file and env_file.exists():
            load_dotenv(env_file, override=True)
        else:
            load_dotenv(override=False)

        provider = (os.getenv("LLM_PROVIDER") or "").strip().lower() or None
        model_id = (os.getenv("MODEL_ID") or "").strip() or "deepseek-chat"

        inferred_provider = provider
        if not inferred_provider:
            lower_m = model_id.lower()
            if "deepseek" in lower_m:
                inferred_provider = "deepseek"
            elif lower_m.startswith(("gpt-", "o1-", "o3-", "o4-")):
                inferred_provider = "openai"
            else:
                inferred_provider = "anthropic"

        if inferred_provider == "deepseek":
            api_key = os.getenv("DEEPSEEK_API_KEY") or os.getenv("OPENAI_API_KEY")
            base_url = os.getenv("DEEPSEEK_BASE_URL") or None
        elif inferred_provider == "openai":
            api_key = os.getenv("OPENAI_API_KEY")
            base_url = os.getenv("OPENAI_BASE_URL") or None
        else:
            api_key = os.getenv("ANTHROPIC_API_KEY") or os.getenv("ANTHROPIC_AUTH_TOKEN")
            base_url = os.getenv("ANTHROPIC_BASE_URL") or None

        return cls(
            workspace=(workspace or Path.cwd()).resolve(),
            model_id=model_id,
            evaluator_model_id=os.getenv("GOAL_EVALUATOR_MODEL_ID") or None,
            fallback_model_id=os.getenv("FALLBACK_MODEL_ID") or None,
            provider=inferred_provider,
            api_key=api_key,
            base_url=base_url,
            max_turns=max_turns,
        )


def build_chat_model(
    model_spec: str,
    *,
    provider: str | None = None,
    api_key: str | None = None,
    base_url: str | None = None,
    max_tokens: int = 8000,
) -> BaseChatModel:
    """Create a LangChain BaseChatModel supporting OpenAI, DeepSeek, Anthropic, etc."""
    effective_provider = provider
    effective_model = model_spec
    if ":" in model_spec and not effective_provider:
        effective_provider, effective_model = model_spec.split(":", 1)

    if not effective_provider:
        lower = effective_model.lower()
        if lower.startswith(("gpt-", "o1-", "o3-", "o4-")):
            effective_provider = "openai"
        elif "deepseek" in lower:
            effective_provider = "deepseek"
        else:
            effective_provider = "anthropic"

    if effective_provider == "anthropic":
        try:
            import langchain_anthropic  # noqa: F401

            kwargs: dict[str, object] = {"max_tokens": max_tokens}
            if api_key:
                kwargs["api_key"] = api_key
            if base_url:
                kwargs["base_url"] = base_url
            return init_chat_model(effective_model, model_provider="anthropic", **kwargs)
        except ImportError:
            return AnthropicMessagesChatModel(
                model_name=effective_model,
                api_key=api_key,
                base_url=base_url,
                max_tokens=max_tokens,
            )

    if effective_provider == "deepseek":
        try:
            import langchain_deepseek  # noqa: F401

            ds_kwargs: dict[str, object] = {"max_tokens": max_tokens}
            if api_key:
                ds_kwargs["api_key"] = api_key
            if base_url:
                ds_kwargs["api_base"] = base_url
            return init_chat_model(effective_model, model_provider="deepseek", **ds_kwargs)
        except ImportError:
            oai_kwargs: dict[str, object] = {
                "max_tokens": max_tokens,
                "base_url": base_url or "https://api.deepseek.com",
            }
            if api_key:
                oai_kwargs["api_key"] = api_key
            return init_chat_model(effective_model, model_provider="openai", **oai_kwargs)

    kwargs = {"max_tokens": max_tokens}
    if api_key:
        kwargs["api_key"] = api_key
    if base_url:
        kwargs["base_url"] = base_url
    return init_chat_model(effective_model, model_provider=effective_provider, **kwargs)
