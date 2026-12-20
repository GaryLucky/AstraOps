"""SkillEngine: Three-tier (builtin / workspace / global) Markdown+Frontmatter skill registry."""
from __future__ import annotations

from dataclasses import dataclass
from functools import wraps
from threading import RLock
import os
from pathlib import Path
import re
import shutil
import sys
from typing import Literal
from uuid import uuid4
import yaml

from backend.app.agent.engines.bus.events import EventBus
from backend.app.core.paths import bundled_skills_dir

SkillSource = Literal["builtin", "workspace", "global"]
SKILL_SOURCES: tuple[SkillSource, ...] = ("builtin", "workspace", "global")
SKILL_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
MAX_SKILL_DESCRIPTION = 500
MAX_SKILL_BODY = 64_000

_FRONTMATTER_RE = re.compile(
    r"^\ufeff?---[ \t]*\r?\n(.*?\r?\n)---[ \t]*(?:\r?\n|$)(.*)",
    re.DOTALL,
)


def _parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    match = _FRONTMATTER_RE.match(text)
    if not match:
        return {}, text
    try:
        meta = yaml.safe_load(match.group(1)) or {}
    except yaml.YAMLError:
        return {}, text
    if not isinstance(meta, dict):
        return {}, text
    return {str(k): str(v) for k, v in meta.items() if v is not None}, match.group(2).lstrip()


def _render_skill_markdown(name: str, description: str, body: str) -> str:
    header = yaml.safe_dump(
        {"name": name, "description": description},
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
        width=10_000,
    ).strip()
    return f"---\n{header}\n---\n\n{body.strip()}\n"


def validate_skill_name(name: str) -> str:
    clean = (name or "").strip()
    if not SKILL_NAME_RE.fullmatch(clean):
        raise ValueError("Skill 名称仅允许小写字母、数字和连字符（1–64 个字符，且以字母或数字开头）。")
    return clean


def validate_skill_payload(name: str, description: str, body: str) -> tuple[str, str, str]:
    clean_name = validate_skill_name(name)
    clean_desc = " ".join((description or "").split()).strip()
    if not clean_desc:
        raise ValueError("Skill 描述不能为空。")
    if len(clean_desc) > MAX_SKILL_DESCRIPTION:
        raise ValueError(f"Skill 描述不能超过 {MAX_SKILL_DESCRIPTION} 个字符。")
    clean_body = (body or "").strip()
    if not clean_body:
        raise ValueError("Skill 正文不能为空。")
    if len(clean_body.encode("utf-8")) > MAX_SKILL_BODY:
        raise ValueError(f"Skill 正文不能超过 {MAX_SKILL_BODY} 个字符。")
    return clean_name, clean_desc, clean_body


@dataclass(frozen=True)
class SkillRecord:
    name: str
    description: str
    path: Path
    body: str
    source: SkillSource = "workspace"


@dataclass(frozen=True)
class SkillListing:
    name: str
    description: str
    source: SkillSource
    path: Path
    editable: bool
    effective: bool
    shadowed_by: SkillSource | None = None
    enabled: bool = True


def synchronized(method):
    @wraps(method)
    def locked(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)
    return locked


class SkillEngine:
    """Merge enabled skills by priority, reserving built-in names even when disabled."""

    def __init__(
        self,
        workspace: Path,
        *,
        fallback_dir: Path | None = None,
        global_dir: Path | None = None,
        event_bus: EventBus | None = None,
    ) -> None:
        self._lock = RLock()
        self.workspace = workspace.resolve()
        self.builtin_dir = fallback_dir.resolve() if fallback_dir else None
        self.fallback_dir = self.builtin_dir
        self.global_dir = global_dir.resolve() if global_dir else None
        self.event_bus = event_bus
        self._skills: dict[str, SkillRecord] = {}
        self._by_source: dict[tuple[SkillSource, str], SkillRecord] = {}
        self._listings: list[SkillListing] = []
        self._builtin_names: set[str] = set()
        self._last_signature: tuple[tuple[str, str, int, int], ...] | None = None
        self.scan()

    def roots(self) -> dict[SkillSource, Path | None]:
        return {
            "builtin": self.builtin_dir,
            "workspace": self.workspace / "skills",
            "global": self.global_dir,
        }

    def active_skills_dir(self) -> Path:
        """Retained for legacy callers; returns workspace skills dir if present else builtin dir."""
        ws_skills = self.workspace / "skills"
        if ws_skills.is_dir():
            return ws_skills
        if self.builtin_dir and self.builtin_dir.is_dir():
            return self.builtin_dir
        return ws_skills

    def _files(self, root: Path):
        resolved_root = root.resolve()
        for path in sorted(root.glob("*/SKILL.md")):
            try:
                if (path.parent.is_symlink() or path.is_symlink()
                        or not path.resolve().is_relative_to(resolved_root)):
                    continue
                if SKILL_NAME_RE.fullmatch(path.parent.name):
                    yield path
            except (OSError, RuntimeError):
                continue

    def _disabled_marker(self, source: SkillSource, skill_md: Path) -> Path:
        if source == "builtin":
            return self.workspace / ".agent" / "disabled-skills" / f"{skill_md.parent.name}.disabled"
        return skill_md.parent / ".astraops-disabled"

    def _compute_signature(self) -> tuple[tuple[str, str, int, int], ...]:
        entries: list[tuple[str, str, int, int]] = []
        for source, root in self.roots().items():
            if root is None or not root.is_dir():
                continue
            for skill_md in self._files(root):
                try:
                    st = skill_md.stat()
                except OSError:
                    continue
                entries.append((source, str(skill_md), st.st_mtime_ns, st.st_size))
                marker = self._disabled_marker(source, skill_md)
                if marker.exists():
                    entries.append((source, str(marker), 0, 0))
        return tuple(entries)

    def _ensure_fresh(self) -> None:
        if self._compute_signature() != self._last_signature:
            self.scan()

    @staticmethod
    def _read_skill_file(skill_md: Path, source: SkillSource) -> SkillRecord:
        raw = skill_md.read_text(encoding="utf-8", errors="replace")
        meta, body = _parse_frontmatter(raw)
        name = meta.get("name", "").strip() or skill_md.parent.name
        desc = meta.get("description", "").strip() or "No description provided."
        return SkillRecord(
            name=name,
            description=" ".join(desc.split()),
            path=skill_md,
            body=body.strip(),
            source=source,
        )

    @synchronized
    def scan(self) -> dict[str, SkillRecord]:
        signature = self._compute_signature()
        self._skills.clear()
        self._by_source.clear()
        self._listings.clear()
        self._builtin_names.clear()

        roots = self.roots()
        for source in SKILL_SOURCES:
            root = roots[source]
            if root is None or not root.is_dir():
                continue
            editable = source != "builtin"
            for skill_md in self._files(root):
                try:
                    rec = self._read_skill_file(skill_md, source)
                    if rec.name != skill_md.parent.name:
                        continue
                except OSError:
                    continue
                self._by_source[(source, rec.name)] = rec
                if source == "builtin":
                    self._builtin_names.add(rec.name)
                enabled = not self._disabled_marker(source, skill_md).exists()
                winner = self._skills.get(rec.name)
                shadowed_by = winner.source if winner else None
                if source != "builtin" and rec.name in self._builtin_names:
                    shadowed_by = "builtin"
                effective = enabled and shadowed_by is None
                if effective:
                    self._skills[rec.name] = rec
                self._listings.append(SkillListing(
                    name=rec.name, description=rec.description, source=source, path=rec.path,
                    editable=editable, enabled=enabled, effective=effective, shadowed_by=shadowed_by,
                ))

        self._last_signature = signature
        return dict(self._skills)

    @synchronized
    def builtin_names(self) -> frozenset[str]:
        self._ensure_fresh()
        return frozenset(self._builtin_names)

    @synchronized
    def list_all(self) -> list[SkillListing]:
        self._ensure_fresh()
        return list(self._listings)

    @synchronized
    def get_listing(self, source: SkillSource, name: str) -> SkillListing | None:
        self._ensure_fresh()
        return next((item for item in self._listings if item.source == source and item.name == name), None)

    @synchronized
    def get_record(self, source: SkillSource, name: str) -> SkillRecord | None:
        self._ensure_fresh()
        return self._by_source.get((source, name))

    @synchronized
    def read_raw(self, source: SkillSource, name: str) -> str:
        rec = self.get_record(source, name)
        if rec is None or not rec.path.is_file():
            raise FileNotFoundError(f"找不到 {source} skill '{name}'。")
        return rec.path.read_text(encoding="utf-8", errors="replace")

    @synchronized
    def format_catalog(self) -> str:
        self._ensure_fresh()
        if not self._skills:
            return "(no skills available)"
        return "\n".join(f"- {s.name} [{s.source}]: {s.description}" for s in self._skills.values())

    @synchronized
    def load_skill(self, name: str) -> str:
        self._ensure_fresh()
        name = (name or "").strip()
        rec = self._skills.get(name)
        if rec is None:
            if any(item.name == name and not item.enabled for item in self._listings):
                return f"Error: Skill '{name}' is disabled."
            available = ", ".join(self._skills) or "none"
            return f"Error: Unknown skill '{name}'. Available skills: {available}"
        body = rec.body.replace("{{astra_python}}", sys.executable)
        bundled = bundled_skills_dir()
        if bundled:
            body = body.replace("{{builtin_skills}}", str(bundled))
        return f"<skill name=\"{rec.name}\" source=\"{rec.source}\">\n{body}\n</skill>"

    @synchronized
    def set_enabled(self, source: SkillSource, name: str, enabled: bool, *, actor: str = "user") -> SkillListing:
        name = validate_skill_name(name)
        item = self.get_listing(source, name)
        if item is None:
            raise FileNotFoundError(f"找不到 {source} skill '{name}'。")
        if item.enabled == enabled:
            return item
        marker = self._disabled_marker(source, item.path)
        if source == "builtin":
            if not marker.parent.resolve().is_relative_to(self.workspace):
                raise ValueError("非法的内置技能状态目录。")
            marker.parent.mkdir(parents=True, exist_ok=True)
        else:
            self._writable_root(source)
        if marker.is_symlink():
            raise ValueError("Skill 状态文件不能是符号链接。")
        if enabled:
            marker.unlink(missing_ok=True)
        else:
            marker.touch()
        self.scan()
        updated = self.get_listing(source, name)
        if updated is None:
            raise FileNotFoundError(f"找不到 {source} skill '{name}'。")
        if self.event_bus is not None:
            self.event_bus.publish(
                "skills.changed",
                {"source": source, "name": name, "action": "enabled" if enabled else "disabled", "actor": actor},
                source="skills",
            )
        return updated

    def _writable_root(self, source: str) -> tuple[Literal["workspace", "global"], Path]:
        if source == "builtin":
            raise ValueError("内置 skill 为只读，不可新建、修改或删除。")
        if source not in {"workspace", "global"}:
            raise ValueError(f"不支持的 skill 层级：{source}")
        typed_source: Literal["workspace", "global"] = "workspace" if source == "workspace" else "global"
        root = self.roots()[typed_source]
        if root is None:
            raise ValueError(f"未配置 {typed_source} skill 目录。")
        root = root.resolve()
        if self.builtin_dir and (root.is_relative_to(self.builtin_dir) or self.builtin_dir.is_relative_to(root)):
            raise ValueError("可编辑目录不能与内置目录重叠。")
        return typed_source, root

    @synchronized
    def save(
        self,
        source: str,
        name: str,
        description: str,
        body: str,
        *,
        overwrite: bool = True,
        actor: str = "user",
    ) -> SkillRecord:
        typed_source, root = self._writable_root(source)
        clean_name, clean_desc, clean_body = validate_skill_payload(name, description, body)
        self._ensure_fresh()
        if clean_name in self._builtin_names:
            raise ValueError(f"内置 skill '{clean_name}' 名称受保留保护，不可覆盖。")

        unresolved = root / clean_name
        if unresolved.is_symlink() or (unresolved / "SKILL.md").is_symlink():
            raise ValueError("Skill 路径不能是符号链接。")
        target_dir = unresolved.resolve()
        if target_dir == root or not target_dir.is_relative_to(root):
            raise ValueError("非法的 skill 目录路径。")
        skill_md = target_dir / "SKILL.md"
        existed = skill_md.is_file()
        if existed and not overwrite:
            raise FileExistsError(f"{typed_source} 层级已存在同名 skill '{clean_name}'。")

        target_dir.mkdir(parents=True, exist_ok=True)
        rendered = _render_skill_markdown(clean_name, clean_desc, clean_body)
        tmp_path = target_dir / f".SKILL.{uuid4().hex}.tmp"
        try:
            tmp_path.write_text(rendered, encoding="utf-8")
            os.replace(tmp_path, skill_md)
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass

        self.scan()
        saved = self._by_source.get((typed_source, clean_name)) or SkillRecord(
            name=clean_name,
            description=clean_desc,
            path=skill_md,
            body=clean_body,
            source=typed_source,
        )
        if self.event_bus is not None:
            self.event_bus.publish(
                "skills.changed",
                {
                    "source": typed_source,
                    "name": clean_name,
                    "action": "updated" if existed else "created",
                    "actor": actor,
                },
                source="skills",
            )
        return saved

    @synchronized
    def delete(self, source: str, name: str, *, actor: str = "user") -> bool:
        typed_source, root = self._writable_root(source)
        clean_name = validate_skill_name(name)
        unresolved = root / clean_name
        if unresolved.is_symlink() or (unresolved / "SKILL.md").is_symlink():
            raise ValueError("Skill 路径不能是符号链接。")
        target_dir = unresolved.resolve()
        if target_dir == root or not target_dir.is_relative_to(root):
            raise ValueError("非法的 skill 目录路径。")
        skill_md = target_dir / "SKILL.md"
        if not skill_md.is_file() or self.get_record(typed_source, clean_name) is None:
            return False
        shutil.rmtree(target_dir)
        self.scan()
        if self.event_bus is not None:
            self.event_bus.publish(
                "skills.changed",
                {"source": typed_source, "name": clean_name, "action": "deleted", "actor": actor},
                source="skills",
            )
        return True

    @synchronized
    def copy_skill(
        self,
        name: str,
        *,
        from_source: SkillSource,
        to_source: str,
        overwrite: bool = False,
        actor: str = "user",
    ) -> SkillRecord:
        clean_name = validate_skill_name(name)
        rec = self.get_record(from_source, clean_name)
        if rec is None:
            raise FileNotFoundError(f"找不到 {from_source} skill '{clean_name}'。")
        return self.save(
            to_source,
            rec.name,
            rec.description,
            rec.body,
            overwrite=overwrite,
            actor=actor,
        )
