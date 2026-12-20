"""LangChain BaseChatModel implementations: Anthropic SDK bridge + deterministic test double."""
from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
import json
from typing import Any

from langchain_core.callbacks import CallbackManagerForLLMRun
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import (
    AIMessage,
    AIMessageChunk,
    BaseMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from langchain_core.runnables import Runnable, RunnableLambda
from langchain_core.tools import BaseTool
from langchain_core.utils.function_calling import convert_to_openai_tool
from pydantic import BaseModel, Field, PrivateAttr

from backend.app.infra.text import extract_json_object, extract_message_text


def _tool_to_anthropic_schema(tool: dict[str, Any] | type[BaseModel] | Callable[..., Any] | BaseTool) -> dict[str, Any]:
    oai = convert_to_openai_tool(tool)
    fn = oai.get("function", oai)
    return {
        "name": fn["name"],
        "description": fn.get("description", ""),
        "input_schema": fn.get("parameters", {"type": "object", "properties": {}}),
    }


def _messages_to_anthropic(messages: list[BaseMessage]) -> tuple[str, list[dict[str, Any]]]:
    system_parts: list[str] = []
    converted: list[dict[str, Any]] = []
    for msg in messages:
        if isinstance(msg, SystemMessage):
            text = extract_message_text(msg)
            if text:
                system_parts.append(text)
        elif isinstance(msg, HumanMessage):
            converted.append({"role": "user", "content": extract_message_text(msg) or "."})
        elif isinstance(msg, AIMessage):
            blocks: list[dict[str, Any]] = []
            text = extract_message_text(msg)
            if text:
                blocks.append({"type": "text", "text": text})
            for tc in msg.tool_calls or []:
                blocks.append(
                    {
                        "type": "tool_use",
                        "id": tc["id"],
                        "name": tc["name"],
                        "input": tc.get("args", {}),
                    }
                )
            converted.append({"role": "assistant", "content": blocks or [{"type": "text", "text": ""}]})
        elif isinstance(msg, ToolMessage):
            block = {
                "type": "tool_result",
                "tool_use_id": msg.tool_call_id,
                "content": extract_message_text(msg),
            }
            if converted and converted[-1]["role"] == "user" and isinstance(converted[-1]["content"], list):
                converted[-1]["content"].append(block)
            else:
                converted.append({"role": "user", "content": [block]})
        else:
            converted.append({"role": "user", "content": extract_message_text(msg)})
    return "\n\n".join(system_parts), converted


class AnthropicMessagesChatModel(BaseChatModel):
    """LangChain BaseChatModel wrapper over the official `anthropic` SDK."""

    model_name: str
    api_key: str | None = Field(default=None, repr=False, exclude=True)
    auth_mode: str = "api_key"
    base_url: str | None = None
    max_tokens: int = 8000
    bound_tools: list[dict[str, Any]] = Field(default_factory=list)
    _client: Any = PrivateAttr(default=None)

    def model_post_init(self, __context: Any) -> None:
        from anthropic import Anthropic, Omit

        kwargs: dict[str, Any] = {}
        if self.api_key and self.auth_mode == "bearer":
            kwargs["auth_token"] = self.api_key
            kwargs["default_headers"] = {"X-Api-Key": Omit()}
        elif self.api_key:
            kwargs["api_key"] = self.api_key
            kwargs["default_headers"] = {"X-Api-Key": self.api_key, "Authorization": Omit()}
        if self.base_url:
            kwargs["base_url"] = self.base_url
        self._client = Anthropic(**kwargs)

    @property
    def _llm_type(self) -> str:
        return "anthropic-messages-bridge"

    def bind_tools(
        self,
        tools: Sequence[dict[str, Any] | type[BaseModel] | Callable[..., Any] | BaseTool],
        **kwargs: Any,
    ) -> Runnable[Any, AIMessage]:
        schemas = [_tool_to_anthropic_schema(t) for t in tools]
        return self.model_copy(update={"bound_tools": schemas})

    def with_structured_output(
        self,
        schema: dict[str, Any] | type[BaseModel],
        **kwargs: Any,
    ) -> Runnable[Any, Any]:
        is_pydantic = isinstance(schema, type) and issubclass(schema, BaseModel)
        json_schema = schema.model_json_schema() if is_pydantic else dict(schema)  # type: ignore[arg-type]

        def _invoke_structured(prompt_input: Any) -> Any:
            if isinstance(prompt_input, list):
                msgs = list(prompt_input)
            elif isinstance(prompt_input, str):
                msgs = [HumanMessage(content=prompt_input)]
            else:
                msgs = prompt_input.to_messages()
            instruction = (
                "\n\nReturn ONLY a single valid JSON object matching this JSON schema:\n"
                + json.dumps(json_schema, ensure_ascii=False)
            )
            msgs = [*msgs, HumanMessage(content=instruction)]
            ai_msg = self.invoke(msgs)
            raw = extract_json_object(extract_message_text(ai_msg))
            return schema.model_validate(raw) if is_pydantic else raw  # type: ignore[union-attr]

        return RunnableLambda(_invoke_structured)

    def _request(self, messages: list[BaseMessage], stop: list[str] | None, **kwargs: Any) -> dict[str, Any]:
        system, api_messages = _messages_to_anthropic(messages)
        req: dict[str, Any] = {
            "model": self.model_name,
            "messages": api_messages,
            "max_tokens": kwargs.get("max_tokens", self.max_tokens),
        }
        if system:
            req["system"] = system
        if self.bound_tools:
            req["tools"] = self.bound_tools
        if stop:
            req["stop_sequences"] = stop

        return req

    @staticmethod
    def _message(resp: Any) -> AIMessage:
        text_parts: list[str] = []
        tool_calls: list[dict[str, Any]] = []
        for block in getattr(resp, "content", []):
            btype = getattr(block, "type", None)
            if btype == "text":
                text_parts.append(str(getattr(block, "text", "")))
            elif btype == "tool_use":
                tool_calls.append(
                    {
                        "id": str(getattr(block, "id")),
                        "name": str(getattr(block, "name")),
                        "args": dict(getattr(block, "input", {}) or {}),
                        "type": "tool_call",
                    }
                )
        usage = getattr(resp, "usage", None)
        in_tok = int(getattr(usage, "input_tokens", 0) or 0)
        out_tok = int(getattr(usage, "output_tokens", 0) or 0)
        return AIMessage(
            content="\n".join(text_parts),
            tool_calls=tool_calls,
            usage_metadata={
                "input_tokens": in_tok,
                "output_tokens": out_tok,
                "total_tokens": in_tok + out_tok,
            },
            response_metadata={"stop_reason": getattr(resp, "stop_reason", "end_turn")},
        )

    def _generate(
        self, messages: list[BaseMessage], stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None, **kwargs: Any,
    ) -> ChatResult:
        response = self._client.messages.create(**self._request(messages, stop, **kwargs))
        return ChatResult(generations=[ChatGeneration(message=self._message(response))])

    def _stream(
        self, messages: list[BaseMessage], stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None, **kwargs: Any,
    ) -> Iterator[ChatGenerationChunk]:
        with self._client.messages.stream(**self._request(messages, stop, **kwargs)) as stream:
            for delta in stream.text_stream:
                yield ChatGenerationChunk(message=AIMessageChunk(content=delta))
            # The SDK assembles partial tool JSON. Emit it once, after all text deltas.
            final = self._message(stream.get_final_message())
            yield ChatGenerationChunk(message=AIMessageChunk(
                content="", tool_calls=final.tool_calls, usage_metadata=final.usage_metadata,
                response_metadata=final.response_metadata,
            ))


class ScriptedChatModel(BaseChatModel):
    """Deterministic offline BaseChatModel for unit/integration tests and demos.

    Supports scripted AIMessage sequences, dynamic handler callables, `bind_tools`,
    and `with_structured_output` (validating against Pydantic or dict JSON schemas).
    """

    model_name: str = "scripted-test-model"
    bound_tools: list[dict[str, Any]] = Field(default_factory=list)
    _responses: list[AIMessage | BaseException | Callable[[list[BaseMessage]], AIMessage]] = PrivateAttr(
        default_factory=list
    )
    _calls: list[list[BaseMessage]] = PrivateAttr(default_factory=list)

    def __init__(
        self,
        responses: Sequence[AIMessage | BaseException | Callable[[list[BaseMessage]], AIMessage]] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self._responses = list(responses or [])
        self._calls = []

    @property
    def calls(self) -> list[list[BaseMessage]]:
        return self._calls

    def enqueue(self, *items: AIMessage | BaseException | Callable[[list[BaseMessage]], AIMessage]) -> None:
        self._responses.extend(items)

    @property
    def _llm_type(self) -> str:
        return "scripted-chat-model"

    def bind_tools(
        self,
        tools: Sequence[dict[str, Any] | type[BaseModel] | Callable[..., Any] | BaseTool],
        **kwargs: Any,
    ) -> Runnable[Any, AIMessage]:
        clone = ScriptedChatModel(model_name=self.model_name)
        clone._responses = self._responses
        clone._calls = self._calls
        clone.bound_tools = [_tool_to_anthropic_schema(t) for t in tools]
        return clone

    def with_structured_output(
        self,
        schema: dict[str, Any] | type[BaseModel],
        **kwargs: Any,
    ) -> Runnable[Any, Any]:
        is_pydantic = isinstance(schema, type) and issubclass(schema, BaseModel)

        def _run_sync(prompt_input: Any) -> Any:
            msgs = (
                list(prompt_input)
                if isinstance(prompt_input, list)
                else ([HumanMessage(content=prompt_input)] if isinstance(prompt_input, str) else prompt_input.to_messages())
            )
            ai_msg = self.invoke(msgs)
            raw = extract_json_object(extract_message_text(ai_msg))
            return schema.model_validate(raw) if is_pydantic else raw  # type: ignore[union-attr]

        async def _run_async(prompt_input: Any) -> Any:
            return _run_sync(prompt_input)

        return RunnableLambda(_run_sync, afunc=_run_async)

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        self._calls.append(list(messages))
        if not self._responses:
            ai = AIMessage(
                content="[scripted default response]",
                usage_metadata={"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
            )
            return ChatResult(generations=[ChatGeneration(message=ai)])
        nxt = self._responses.pop(0)
        if isinstance(nxt, BaseException):
            raise nxt
        if callable(nxt):
            ai = nxt(messages)
        else:
            ai = nxt
        if not ai.usage_metadata:
            ai.usage_metadata = {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}
        return ChatResult(generations=[ChatGeneration(message=ai)])
