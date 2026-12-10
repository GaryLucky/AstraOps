"""LangChain @tool wrappers for sandboxed filesystem, shell, TODO, and compaction operations."""
from __future__ import annotations

import glob as glob_mod
from pathlib import Path
from typing import Any, Callable

from langchain_core.tools import BaseTool, tool

from backend.app.agent.engines.background import BackgroundEngine
from backend.app.infra.storage import safe_workspace_path


def build_filesystem_tools(
    *,
    resolve_cwd: Callable[[], Path],
    background_engine: BackgroundEngine,
    thread_id_getter: Callable[[], str] | None = None,
    on_todos_updated: Callable[[list[dict[str, str]]], None] | None = None,
    include_write_tools: bool = True,
    include_todo_and_compact: bool = True,
) -> list[BaseTool]:
    """Create workspace-sandboxed LangChain tools bound to a dynamic cwd resolver."""

    @tool
    def read_file(path: str, offset: int = 1, limit: int = 300) -> str:
        """Read UTF-8 file lines inside the workspace."""
        target = safe_workspace_path(resolve_cwd(), path)
        if not target.is_file():
            return f"Error: File not found: {path}"
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
        start = max(1, offset) - 1
        end = start + max(1, min(limit, 1000))
        subset = lines[start:end]
        if end < len(lines):
            subset.append(f"... ({len(lines) - end} more lines)")
        return "\n".join(subset)

    @tool
    def glob_files(pattern: str) -> str:
        """Find files matching a glob pattern inside the workspace (** matches recursively)."""
        root = resolve_cwd().resolve()
        matches = sorted(
            {
                m
                for m in glob_mod.glob(pattern, root_dir=str(root), recursive=True)
                if (root / m).resolve().is_relative_to(root)
            }
        )
        shown = matches[:200]
        if len(matches) > 200:
            shown.append("... (more matches omitted; narrow pattern)")
        return "\n".join(shown) if shown else "(no matches)"

    # Expose under standard name `glob` as well for compatibility
    glob_files.name = "glob"

    @tool
    def bash(command: str, run_in_background: bool = False) -> str:
        """Run a shell command in the current workspace or assigned worktree."""
        cwd = resolve_cwd()
        if run_in_background:
            tid = thread_id_getter() if thread_id_getter else None
            rec = background_engine.start_background(command, cwd=cwd, thread_id=tid)
            return f"[Background task {rec.id} started] Result will arrive as a task_notification."
        return background_engine.run_foreground(command, cwd=cwd)

    tools: list[BaseTool] = [read_file, glob_files, bash]

    if include_write_tools:

        @tool
        def write_file(path: str, content: str) -> str:
            """Write UTF-8 content to a file inside the workspace."""
            root = resolve_cwd()
            target = safe_workspace_path(root, path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            return f"Wrote {len(content)} chars to {target.relative_to(root.resolve())}"

        @tool
        def edit_file(path: str, old_text: str, new_text: str) -> str:
            """Replace exact old_text with new_text once inside a workspace file."""
            root = resolve_cwd()
            target = safe_workspace_path(root, path)
            if not target.is_file():
                return f"Error: File not found: {path}"
            body = target.read_text(encoding="utf-8")
            count = body.count(old_text)
            if count == 0:
                return f"Error: old_text not found in {path}"
            if count > 1:
                return f"Error: Expected 1 match of old_text in {path}, found {count}"
            target.write_text(body.replace(old_text, new_text, 1), encoding="utf-8")
            return f"Edited {target.relative_to(root.resolve())}"

        tools.extend([write_file, edit_file])

    if include_todo_and_compact:

        @tool(response_format="content_and_artifact")
        def todo_write(todos: list[dict[str, Any]]) -> tuple[str, list[dict[str, str]]]:
            """Replace the execution checklist. Use content and pending, in_progress, or completed status."""
            normalized: list[dict[str, str]] = []
            for item in todos:
                if isinstance(item, dict) and item.get("content"):
                    status = str(item.get("status", "pending"))
                    if status not in {"pending", "in_progress", "completed"}:
                        status = "pending"
                    content = str(item["content"]).strip()
                    if content:
                        normalized.append({"content": content, "status": status})
            if on_todos_updated:
                on_todos_updated(normalized)
            summary = ", ".join(f"[{t['status']}] {t['content']}" for t in normalized) or "(empty)"
            return f"Updated {len(normalized)} todo(s): {summary}", normalized

        @tool
        def compact() -> str:
            """Request immediate conversation history compaction after this turn completes."""
            return "[Compaction requested. Completed turn will be summarized.]"

        tools.extend([todo_write, compact])

    return tools
