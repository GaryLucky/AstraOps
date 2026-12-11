"""Lightweight isolated Subagent built on LangChain 1.x `create_agent`."""
from __future__ import annotations

from pathlib import Path

from langchain.agents import create_agent
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import HumanMessage
from langchain_core.tools import BaseTool

from backend.app.infra.text import extract_message_text


class SubagentEngine:
    """Runs an isolated one-shot subagent with scoped read-only tools and no shared state."""

    def __init__(
        self,
        model: BaseChatModel,
        tools: list[BaseTool],
        workspace: Path,
        *,
        max_steps: int = 12,
    ) -> None:
        self.model = model
        self.tools = [tool for tool in tools if tool.name in {"read_file", "glob"}]
        self.workspace = workspace.resolve()
        self.max_steps = max_steps

    async def arun(self, prompt: str) -> str:
        agent_graph = create_agent(
            model=self.model,
            tools=self.tools,
            system_prompt=(
                f"You are an isolated subagent inspecting {self.workspace}. "
                "Complete the delegated investigation concisely and return concrete findings."
            ),
        )
        out = await agent_graph.ainvoke(
            {"messages": [HumanMessage(content=prompt)]},
            config={"recursion_limit": self.max_steps * 2 + 2},
        )
        msgs = out.get("messages", [])
        return extract_message_text(msgs[-1]) if msgs else "(subagent returned no output)"
