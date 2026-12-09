"""MCPEngine: Real JSON-RPC 2.0 stdio MCP client + policy-enforced LangChain StructuredTool factory."""
from __future__ import annotations

from collections.abc import Callable
import json
from pathlib import Path
import queue
import re
import subprocess
import threading
import time
from typing import Any, Literal

from langchain_core.tools import BaseTool, StructuredTool
from pydantic import BaseModel, Field, create_model

from astraops.engines.bus.events import EventBus
from astraops.engines.hooks_policy import SecurityPolicyEngine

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


class StdioMCPClient:
    """Real JSON-RPC 2.0 stdio MCP client with pagination, timeout, and subprocess cleanup."""

    def __init__(self, name: str, config: dict[str, Any], cwd: Path) -> None:
        self.name = name
        self.config = config
        self.cwd = cwd
        self.process: subprocess.Popen[str] | None = None
        self.tools: list[dict[str, Any]] = []
        self._inbox: queue.Queue[Any] = queue.Queue()
        self._lock = threading.Lock()
        self._counter = 0

    def connect(self) -> None:
        command = self.config.get("command")
        args = self.config.get("args", [])
        if not isinstance(command, str) or not isinstance(args, list) or not all(isinstance(a, str) for a in args):
            raise ValueError("MCP server config requires string 'command' and string list 'args'")
        self.process = subprocess.Popen(
            [command, *args],
            cwd=str(self.cwd),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            bufsize=1,
        )

        def _reader() -> None:
            assert self.process is not None and self.process.stdout is not None
            try:
                for line in self.process.stdout:
                    line_s = line.strip()
                    if not line_s:
                        continue
                    try:
                        self._inbox.put(json.loads(line_s))
                    except ValueError:
                        self._inbox.put(RuntimeError("MCP server emitted invalid JSON"))
            finally:
                self._inbox.put(EOFError("MCP server closed stdout"))

        threading.Thread(target=_reader, daemon=True).start()
        try:
            self.request(
                "initialize",
                {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "astraops", "version": "0.1.0"},
                },
            )
            self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})
            cursor: str | None = None
            seen_cursors: set[str] = set()
            for _ in range(100):
                res = self.request("tools/list", {"cursor": cursor} if cursor else {})
                self.tools.extend(res.get("tools", []))
                cursor = res.get("nextCursor")
                if not cursor:
                    break
                if cursor in seen_cursors:
                    raise RuntimeError("MCP tools/list pagination loop detected")
                seen_cursors.add(cursor)
            else:
                raise RuntimeError("MCP tools/list pagination limit exceeded")
            names = [t.get("name") for t in self.tools]
            if len(names) != len(set(names)):
                raise ValueError(f"Duplicate tool names advertised by MCP server '{self.name}'")
        except Exception:
            self.close()
            raise

    def _send(self, payload: dict[str, Any]) -> None:
        if not self.process or not self.process.stdin:
            raise RuntimeError("MCP stdio process is not connected")
        self.process.stdin.write(json.dumps(payload) + "\n")
        self.process.stdin.flush()

    def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self._counter += 1
            req_id = self._counter
            self._send({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
            deadline = time.monotonic() + float(self.config.get("timeout", 30.0))
            while True:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise TimeoutError(f"MCP '{method}' timed out")
                try:
                    msg = self._inbox.get(timeout=rem)
                except queue.Empty as exc:
                    raise TimeoutError(f"MCP '{method}' timed out") from exc
                if isinstance(msg, Exception):
                    raise msg
                if "method" in msg:
                    if "id" in msg:
                        self._send(
                            {
                                "jsonrpc": "2.0",
                                "id": msg["id"],
                                "error": {"code": -32601, "message": "Client method unsupported"},
                            }
                        )
                    continue
                if msg.get("id") != req_id:
                    continue
                if "error" in msg:
                    raise RuntimeError(str(msg["error"]))
                return dict(msg.get("result") or {})

    def call_tool(self, tool_name: str, arguments: dict[str, Any]) -> str:
        clean_args = {k: v for k, v in arguments.items() if v is not None}
        result = self.request("tools/call", {"name": tool_name, "arguments": clean_args})
        return json.dumps(result, ensure_ascii=False)

    def close(self) -> None:
        if self.process is not None:
            if self.process.poll() is None:
                self.process.terminate()
                try:
                    self.process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait()
            for stream in (self.process.stdin, self.process.stdout):
                if stream:
                    try:
                        stream.close()
                    except Exception:
                        pass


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
