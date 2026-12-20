"""Create LangChain chat models using the configured provider."""
from __future__ import annotations

from langchain.chat_models import init_chat_model
from langchain_core.language_models.chat_models import BaseChatModel

from backend.app.core.environment import infer_provider
from backend.app.infra.llm import AnthropicMessagesChatModel


def connection_base_url(provider: str, url: str) -> str:
    """Normalize pasted API endpoints to the base expected by each SDK."""
    url = url.strip().rstrip("/")
    if provider in {"anthropic", "claude"}:
        return url.removesuffix("/v1/messages").removesuffix("/v1")
    return url.removesuffix("/chat/completions")


def build_chat_model(
    model_spec: str,
    *,
    provider: str | None = None,
    api_key: str | None = None,
    base_url: str | None = None,
    max_tokens: int = 8000,
    auth_mode: str = "api_key",
) -> BaseChatModel:
    """Create a LangChain BaseChatModel supporting OpenAI, DeepSeek, Anthropic, etc."""
    effective_provider = provider
    effective_model = model_spec
    if ":" in model_spec and not effective_provider:
        effective_provider, effective_model = model_spec.split(":", 1)

    if not effective_provider:
        effective_provider = infer_provider(effective_model)

    if base_url:
        base_url = connection_base_url(effective_provider, base_url)
    if effective_provider in {"anthropic", "claude"}:
        return AnthropicMessagesChatModel(
            model_name=effective_model, api_key=api_key, base_url=base_url,
            max_tokens=max_tokens, auth_mode=auth_mode,
        )

    if effective_provider == "openai":
        from langchain_openai import ChatOpenAI

        return ChatOpenAI(
            model=effective_model, api_key=api_key, base_url=base_url,
            max_tokens=max_tokens, use_responses_api=False,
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
