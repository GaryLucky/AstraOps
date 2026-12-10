"""JSON-RPC client for MCP servers connected over stdio."""
from __future__ import annotations

import json
from pathlib import Path
import queue
import subprocess
import threading
import time
from typing import Any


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
