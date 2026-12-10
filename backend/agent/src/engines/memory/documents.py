"""Markdown memory records, their index, and LangGraph store synchronization."""
from __future__ import annotations

from pathlib import Path
import re
from typing import Any

from langgraph.store.base import BaseStore
from langgraph.store.memory import InMemoryStore
import yaml

MEMORY_TYPES = ("user", "feedback", "project", "reference")


def parse_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    if not text.startswith("---\n"):
        return {}, text
    parts = text.split("---", 2)
    if len(parts) < 3:
        return {}, text
    try:
        meta = yaml.safe_load(parts[1]) or {}
    except yaml.YAMLError:
        return {}, text
    if not isinstance(meta, dict):
        return {}, text
    return meta, parts[2].lstrip()


def memory_slug(name: str) -> str:
    slug = re.sub(r"[^\w]+", "-", name.lower()).strip("-_")
    return slug or "memory"


class _MemoryDocuments:
    """Storage operations shared by the memory engine's read and write flows."""

    def __init__(self, workspace: Path) -> None:
        self.workspace = workspace.resolve()
        self.memory_dir = self.workspace / ".memory"
        self.index_path = self.memory_dir / "MEMORY.md"
        self._lg_store = InMemoryStore()
        self._sync_to_lg_store()

    @property
    def store(self) -> BaseStore:
        """Return a LangGraph-compatible BaseStore synced with `.memory/*.md`."""
        return self._lg_store

    def _safe_memory_path(self, filename: str, *, allow_index: bool = False) -> Path:
        if Path(filename).name != filename:
            raise ValueError(f"Invalid memory filename: {filename}")
        if filename == self.index_path.name and not allow_index:
            raise ValueError("MEMORY.md is an index, not a memory record")
        root = self.memory_dir.resolve()
        if not root.is_relative_to(self.workspace):
            raise ValueError("Memory directory escapes workspace")
        target = (root / filename).resolve()
        if not target.is_relative_to(root):
            raise ValueError(f"Memory path escapes store: {filename}")
        return target

    @staticmethod
    def render_document(name: str, mem_type: str, description: str, body: str) -> str:
        metadata = yaml.safe_dump(
            {"name": name, "description": description, "type": mem_type},
            sort_keys=False,
            allow_unicode=True,
        ).strip()
        return f"---\n{metadata}\n---\n\n{body.strip()}\n"

    def list_records(self) -> list[dict[str, str]]:
        records: list[dict[str, str]] = []
        if not self.memory_dir.exists():
            return records
        for path in sorted(self.memory_dir.glob("*.md")):
            if path.name == self.index_path.name:
                continue
            try:
                safe = self._safe_memory_path(path.name)
            except ValueError:
                continue
            meta, body = parse_frontmatter(safe.read_text(encoding="utf-8"))
            records.append(
                {
                    "filename": safe.name,
                    "name": str(meta.get("name") or safe.stem),
                    "description": str(meta.get("description") or ""),
                    "type": str(meta.get("type") or "project"),
                    "body": body.strip(),
                }
            )
        return records

    def _sync_to_lg_store(self) -> None:
        for rec in self.list_records():
            ns = ("memories", rec["type"])
            self._lg_store.put(ns, rec["filename"], rec)

    def rebuild_index(self) -> None:
        self.memory_dir.mkdir(parents=True, exist_ok=True)
        lines: list[str] = []
        for rec in self.list_records():
            clean_name = " ".join(rec["name"].split())
            first_line = next((ln for ln in rec["body"].splitlines() if ln.strip()), "")
            desc = " ".join((rec["description"] or first_line).split())
            lines.append(f"- [{clean_name}]({rec['filename']}) - {desc}")
        self._safe_memory_path(self.index_path.name, allow_index=True).write_text(
            "\n".join(lines) + ("\n" if lines else ""), encoding="utf-8"
        )
        self._sync_to_lg_store()

    def read_index(self) -> str:
        if not self.index_path.exists():
            return ""
        return self.index_path.read_text(encoding="utf-8").strip()

    def read_record(self, filename: str) -> str | None:
        try:
            path = self._safe_memory_path(filename)
        except ValueError:
            return None
        return path.read_text(encoding="utf-8") if path.is_file() else None

    def write_record(self, name: str, mem_type: str, description: str, body: str) -> Path:
        if not name.strip():
            raise ValueError("Memory name cannot be empty")
        if mem_type not in MEMORY_TYPES:
            raise ValueError(f"Unknown memory type: {mem_type}")
        if not description.strip() or not body.strip():
            raise ValueError("Memory description and body cannot be empty")
        self.memory_dir.mkdir(parents=True, exist_ok=True)
        path = self._safe_memory_path(f"{memory_slug(name)}.md")
        path.write_text(self.render_document(name, mem_type, description, body), encoding="utf-8")
        self.rebuild_index()
        return path

    def _replace_records(
        self, records: list[dict[str, str]], consolidated: list[dict[str, str]]
    ) -> None:
        snapshot = {
            r["filename"]: self._safe_memory_path(r["filename"]).read_text(encoding="utf-8")
            for r in records
        }
        try:
            for r in records:
                self._safe_memory_path(r["filename"]).unlink(missing_ok=True)
            for rec in consolidated:
                path = self._safe_memory_path(f"{memory_slug(rec['name'])}.md")
                path.write_text(
                    self.render_document(rec["name"], rec["type"], rec["description"], rec["body"]),
                    encoding="utf-8",
                )
            self.rebuild_index()
        except Exception:
            for path in self.memory_dir.glob("*.md"):
                if path.name != self.index_path.name:
                    path.unlink(missing_ok=True)
            for fname, content in snapshot.items():
                self._safe_memory_path(fname).write_text(content, encoding="utf-8")
            self.rebuild_index()
            raise
