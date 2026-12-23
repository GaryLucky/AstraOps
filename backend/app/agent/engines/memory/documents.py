"""MemoryRepository strategies: Markdown (.memory/*.md), InMemory, and Null Object."""
from __future__ import annotations

from pathlib import Path
import re
from typing import Any

from langgraph.store.base import BaseStore
from langgraph.store.memory import InMemoryStore
import yaml

from backend.app.agent.engines.memory.protocols import MEMORY_TYPES

_FRONTMATTER_RE = re.compile(
    r"^\ufeff?---[ \t]*\r?\n(.*?\r?\n)---[ \t]*(?:\r?\n|$)(.*)",
    re.DOTALL,
)


def parse_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    match = _FRONTMATTER_RE.match(text)
    if not match:
        return {}, text
    try:
        meta = yaml.safe_load(match.group(1)) or {}
    except yaml.YAMLError:
        return {}, text
    if not isinstance(meta, dict):
        return {}, text
    return meta, match.group(2).lstrip()


def memory_slug(name: str) -> str:
    slug = re.sub(r"[^\w]+", "-", name.lower()).strip("-_")
    return slug or "memory"


class MarkdownMemoryRepository:
    """Durable `.memory/*.md` + `MEMORY.md` repository mirrored to LangGraph `BaseStore`."""

    def __init__(self, workspace: Path) -> None:
        self.workspace = workspace.resolve()
        self._memory_dir = self.workspace / ".memory"
        self._index_path = self._memory_dir / "MEMORY.md"
        self._revision = 0
        self._lg_store = InMemoryStore()
        self._sync_to_lg_store()

    @property
    def memory_dir(self) -> Path:
        return self._memory_dir

    @property
    def index_path(self) -> Path:
        return self._index_path

    @property
    def revision(self) -> int:
        return self._revision

    @property
    def store(self) -> BaseStore:
        """Return a LangGraph-compatible BaseStore synced in-place with `.memory/*.md`."""
        return self._lg_store

    def _safe_memory_path(self, filename: str, *, allow_index: bool = False) -> Path:
        if Path(filename).name != filename:
            raise ValueError(f"Invalid memory filename: {filename}")
        if filename == self._index_path.name and not allow_index:
            raise ValueError("MEMORY.md is an index, not a memory record")
        root = self._memory_dir.resolve()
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
            width=10_000,
        ).strip()
        return f"---\n{metadata}\n---\n\n{body.strip()}\n"

    def list_records(self) -> list[dict[str, str]]:
        records: list[dict[str, str]] = []
        if not self._memory_dir.exists():
            return records
        for path in sorted(self._memory_dir.glob("*.md")):
            if path.name == self._index_path.name:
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
        records = self.list_records()
        active_by_ns: dict[tuple[str, str], set[str]] = {}
        for rec in records:
            ns = ("memories", rec["type"])
            active_by_ns.setdefault(ns, set()).add(rec["filename"])
            self._lg_store.put(ns, rec["filename"], rec)
        for mtype in MEMORY_TYPES:
            ns = ("memories", mtype)
            keep = active_by_ns.get(ns, set())
            for existing in list(self._lg_store.search(ns)):
                if existing.key not in keep:
                    self._lg_store.delete(ns, existing.key)

    def rebuild_index(self) -> None:
        self._memory_dir.mkdir(parents=True, exist_ok=True)
        lines: list[str] = []
        for rec in self.list_records():
            clean_name = " ".join(rec["name"].split())
            first_line = next((ln for ln in rec["body"].splitlines() if ln.strip()), "")
            desc = " ".join((rec["description"] or first_line).split())
            lines.append(f"- [{clean_name}]({rec['filename']}) - {desc}")
        self._safe_memory_path(self._index_path.name, allow_index=True).write_text(
            "\n".join(lines) + ("\n" if lines else ""), encoding="utf-8"
        )
        self._sync_to_lg_store()

    def read_index(self) -> str:
        if not self._index_path.exists():
            return ""
        return self._index_path.read_text(encoding="utf-8").strip()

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
        self._memory_dir.mkdir(parents=True, exist_ok=True)
        path = self._safe_memory_path(f"{memory_slug(name)}.md")
        path.write_text(self.render_document(name, mem_type, description, body), encoding="utf-8")
        self._revision += 1
        self.rebuild_index()
        return path

    def delete_record(self, filename: str) -> bool:
        try:
            path = self._safe_memory_path(filename)
        except ValueError:
            return False
        if not path.is_file():
            return False
        path.unlink(missing_ok=True)
        self._revision += 1
        self.rebuild_index()
        return True

    def replace_records(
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
            self._revision += 1
            self.rebuild_index()
        except Exception:
            for path in self._memory_dir.glob("*.md"):
                if path.name != self._index_path.name:
                    path.unlink(missing_ok=True)
            for fname, content in snapshot.items():
                self._safe_memory_path(fname).write_text(content, encoding="utf-8")
            self.rebuild_index()
            raise

    _replace_records = replace_records


# Backward-compatible internal alias
_MemoryDocuments = MarkdownMemoryRepository


class InMemoryMemoryRepository:
    """Ephemeral memory repository with zero disk writes (for isolated testing or volatile runs)."""

    def __init__(self, workspace: Path | None = None) -> None:
        base = (workspace or Path.cwd()).resolve()
        self._memory_dir = base / ".memory"
        self._index_path = self._memory_dir / "MEMORY.md"
        self._revision = 0
        self._records: dict[str, dict[str, str]] = {}
        self._lg_store = InMemoryStore()

    @property
    def memory_dir(self) -> Path:
        return self._memory_dir

    @property
    def index_path(self) -> Path:
        return self._index_path

    @property
    def revision(self) -> int:
        return self._revision

    @property
    def store(self) -> BaseStore:
        return self._lg_store

    def list_records(self) -> list[dict[str, str]]:
        return [dict(self._records[k]) for k in sorted(self._records)]

    def read_index(self) -> str:
        lines = [
            f"- [{' '.join(r['name'].split())}]({r['filename']}) - {' '.join(r['description'].split())}"
            for r in self.list_records()
        ]
        return "\n".join(lines)

    def read_record(self, filename: str) -> str | None:
        rec = self._records.get(filename)
        if rec is None:
            return None
        return MarkdownMemoryRepository.render_document(
            rec["name"], rec["type"], rec["description"], rec["body"]
        )

    def rebuild_index(self) -> None:
        for mtype in MEMORY_TYPES:
            ns = ("memories", mtype)
            for existing in list(self._lg_store.search(ns)):
                self._lg_store.delete(ns, existing.key)
        for rec in self.list_records():
            self._lg_store.put(("memories", rec["type"]), rec["filename"], rec)

    def write_record(self, name: str, mem_type: str, description: str, body: str) -> Path:
        if not name.strip() or mem_type not in MEMORY_TYPES or not description.strip() or not body.strip():
            raise ValueError("Invalid memory record payload")
        fname = f"{memory_slug(name)}.md"
        self._records[fname] = {
            "filename": fname,
            "name": name.strip(),
            "type": mem_type,
            "description": description.strip(),
            "body": body.strip(),
        }
        self._revision += 1
        self.rebuild_index()
        return self._memory_dir / fname

    def delete_record(self, filename: str) -> bool:
        if filename not in self._records:
            return False
        del self._records[filename]
        self._revision += 1
        self.rebuild_index()
        return True

    def replace_records(
        self, records: list[dict[str, str]], consolidated: list[dict[str, str]]
    ) -> None:
        snapshot = dict(self._records)
        try:
            for r in records:
                self._records.pop(r["filename"], None)
            for rec in consolidated:
                fname = f"{memory_slug(rec['name'])}.md"
                self._records[fname] = {
                    "filename": fname,
                    "name": rec["name"],
                    "type": rec["type"],
                    "description": rec["description"],
                    "body": rec["body"],
                }
            self._revision += 1
            self.rebuild_index()
        except Exception:
            self._records = snapshot
            self.rebuild_index()
            raise


class NullMemoryRepository:
    """Null Object repository when memory is turned off (`memory_mode='off'`)."""

    def __init__(self, workspace: Path | None = None) -> None:
        base = (workspace or Path.cwd()).resolve()
        self._memory_dir = base / ".memory"
        self._index_path = self._memory_dir / "MEMORY.md"
        self._lg_store = InMemoryStore()

    @property
    def memory_dir(self) -> Path:
        return self._memory_dir

    @property
    def index_path(self) -> Path:
        return self._index_path

    @property
    def revision(self) -> int:
        return 0

    @property
    def store(self) -> BaseStore:
        return self._lg_store

    def list_records(self) -> list[dict[str, str]]:
        return []

    def read_index(self) -> str:
        return ""

    def read_record(self, filename: str) -> str | None:
        return None

    def rebuild_index(self) -> None:
        return None

    def write_record(self, name: str, mem_type: str, description: str, body: str) -> Path:
        return self._memory_dir / f"{memory_slug(name)}.md"

    def delete_record(self, filename: str) -> bool:
        return False

    def replace_records(
        self, records: list[dict[str, str]], consolidated: list[dict[str, str]]
    ) -> None:
        return None
