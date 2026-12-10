"""MCP connection management and LangChain tool registration."""
from __future__ import annotations

from collections.abc import Callable
import json
from pathlib import Path
import re
from typing import Any, Literal

from langchain_core.tools import BaseTool, StructuredTool
from pydantic import BaseModel, Field, create_model

from astraops.engines.bus.events import EventBus
from astraops.engines.hooks_policy import SecurityPolicyEngine
from astraops.engines.mcp.stdio import StdioMCPClient

_DISALLOWED_CHARS = re.compile(r"[^a-zA-Z0-9_-]")


def normalize_mcp_name(name: str) -> str:
    normalized = _DISALLOWED_CHARS.sub("_", name)
    if not normalized:
        raise ValueError("MCP identifier cannot normalize to an empty string")
    return normalized


def _json_schema_to_pydantic(model_name: str, schema: dict[str, Any]) -> type[BaseModel]:
    props = schema.get("properties", {}) if isinstance(schema, dict) else {}
    required = set(schema.get("required", [])) if isinstance(schema, dict) else set()
    fields: dict[str, Any] = {}
    type_map: dict[str, Any] = {
        "string": str,
        "integer": int,
        "number": float,
        "boolean": bool,
        "array": list,
        "object": dict,
    }
    for prop_name, spec in props.items():
        if not isinstance(spec, dict) or not prop_name.isidentifier():
            continue
        py_t = type_map.get(str(spec.get("type", "string")), Any)
        desc = str(spec.get("description", ""))
        if prop_name in required:
            fields[prop_name] = (py_t, Field(..., description=desc))
        else:
            fields[prop_name] = (py_t | None, Field(default=None, description=desc))
    return create_model(model_name, **fields)


class InMemoryMCPServer:
    """In-process MCP server stand-in useful for tests and local plugins."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.tools: list[dict[str, Any]] = []
        self._handlers: dict[str, Callable[..., Any]] = {}

    def register(
        self,
        tool_defs: list[dict[str, Any]],
        handlers: dict[str, Callable[..., Any]],
        *,
        allow_tools: list[str] | None = None,
    ) -> None:
        self.tools = list(tool_defs)
        self._handlers = dict(handlers)
        self.allow_tools = set(allow_tools or [])

    def call_tool(self, tool_name: str, arguments: dict[str, Any]) -> str:
        fn = self._handlers.get(tool_name)
        if fn is None:
            return f"MCP error: unknown tool '{tool_name}'"
        clean_args = {k: v for k, v in arguments.items() if v is not None}
        return str(fn(**clean_args))

    def close(self) -> None:
        pass


class MCPEngine:
    """Manages host-configured MCP connections and exposes LangChain BaseTools with policy gates."""

    def __init__(
        self,
        workspace: Path,
        policy_engine: SecurityPolicyEngine,
        *,
        config_path: Path | None = None,
        event_bus: EventBus | None = None,
    ) -> None:
        self.workspace = workspace.resolve()
        self.policy_engine = policy_engine
        self.config_path = config_path or (self.workspace / "mcp.json")
        self.event_bus = event_bus
        self._clients: dict[str, StdioMCPClient | InMemoryMCPServer] = {}
        self._server_allow_lists: dict[str, set[str]] = {}
        self._in_memory_factories: dict[str, Callable[[], InMemoryMCPServer]] = {}

    def register_in_memory_server(
        self,
        name: str,
        factory: Callable[[], InMemoryMCPServer],
        *,
        allow_tools: list[str] | None = None,
    ) -> None:
        self._in_memory_factories[name] = factory
        self._server_allow_lists[name] = set(allow_tools or [])

    def configured_servers(self) -> dict[str, dict[str, Any]]:
        if self.config_path.exists():
            data = json.loads(self.config_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("servers"), dict):
                return dict(data["servers"])
        return {}

    def available_server_names(self) -> list[str]:
        names = set(self.configured_servers().keys()) | set(self._in_memory_factories.keys())
        return sorted(names)

    def connect(self, name: str, existing_tool_names: set[str] | None = None) -> str:
        if name in self._clients:
            return f"Already connected: {name}"

        servers = self.configured_servers()
        if name in servers:
            cfg = servers[name]
            client: StdioMCPClient | InMemoryMCPServer = StdioMCPClient(name, cfg, self.workspace)
            client.connect()
            allow_set = set(cfg.get("allow_tools", []))
        elif name in self._in_memory_factories:
            client = self._in_memory_factories[name]()
            allow_set = self._server_allow_lists.get(name, set())
        else:
            avail = ", ".join(self.available_server_names()) or "none"
            return f"MCP server '{name}' is not configured. Available: {avail}"

        self._clients[name] = client
        self._server_allow_lists[name] = allow_set
        try:
            self.get_langchain_tools(reserved_names=existing_tool_names)
        except Exception:
            self._clients.pop(name, None)
            client.close()
            raise

        if self.event_bus:
            self.event_bus.publish(
                "mcp.connected",
                {"server": name, "tools": [t["name"] for t in client.tools]},
                source="mcp",
            )
        return f"Connected MCP server '{name}' ({len(client.tools)} tools)"

    def get_langchain_tools(self, *, reserved_names: set[str] | None = None) -> list[BaseTool]:
        seen = set(reserved_names or set())
        tools: list[BaseTool] = []
        for server_name, client in self._clients.items():
            safe_srv = normalize_mcp_name(server_name)
            allow_set = self._server_allow_lists.get(server_name, set())
            for tdef in client.tools:
                raw_name = str(tdef["name"])
                safe_tool = normalize_mcp_name(raw_name)
                prefixed = f"mcp__{safe_srv}__{safe_tool}"
                if len(prefixed) > 64:
                    raise ValueError(f"Normalized MCP tool name exceeds 64 chars: {prefixed}")
                if prefixed in seen:
                    raise ValueError(f"MCP tool name collision after normalization: {prefixed}")
                seen.add(prefixed)

                policy: Literal["allow", "confirm"] = "allow" if raw_name in allow_set else "confirm"
                self.policy_engine.set_mcp_policy(prefixed, policy)

                input_schema = tdef.get("inputSchema", {"type": "object", "properties": {}})
                args_model = _json_schema_to_pydantic(f"Args_{prefixed}", input_schema)

                def _make_runner(c: StdioMCPClient | InMemoryMCPServer, rname: str) -> Callable[..., str]:
                    def _invoke(**kwargs: Any) -> str:
                        return c.call_tool(rname, kwargs)

                    return _invoke

                tools.append(
                    StructuredTool.from_function(
                        func=_make_runner(client, raw_name),
                        name=prefixed,
                        description=str(tdef.get("description", f"MCP tool {server_name}/{raw_name}")),
                        args_schema=args_model,
                    )
                )
        return tools

    def connected_servers(self) -> list[str]:
        return list(self._clients.keys())

    def close_all(self) -> None:
        for client in self._clients.values():
            client.close()
        self._clients.clear()
