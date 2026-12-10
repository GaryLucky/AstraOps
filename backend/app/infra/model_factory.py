"""Create LangChain chat models using the configured provider."""
from __future__ import annotations

from langchain.chat_models import init_chat_model
from langchain_core.language_models.chat_models import BaseChatModel

from backend.app.infra.llm import AnthropicMessagesChatModel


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
