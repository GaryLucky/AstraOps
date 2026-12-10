"""SkillEngine: Two-stage Markdown+Frontmatter skill discovery and on-demand loading."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import yaml


def _parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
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
    return {str(k): str(v) for k, v in meta.items()}, parts[2].lstrip()


@dataclass(frozen=True)
class SkillRecord:
    name: str
    description: str
    path: Path
    body: str


class SkillEngine:
    """Scans `skills/*/SKILL.md` without framework coupling."""

    def __init__(self, workspace: Path, *, fallback_dir: Path | None = None) -> None:
        self.workspace = workspace.resolve()
        self.fallback_dir = fallback_dir.resolve() if fallback_dir else None
        self._skills: dict[str, SkillRecord] = {}
        self.scan()

    def active_skills_dir(self) -> Path:
        ws_skills = self.workspace / "skills"
        if ws_skills.is_dir():
            return ws_skills
        if self.fallback_dir and self.fallback_dir.is_dir():
            return self.fallback_dir
        return ws_skills

    def scan(self) -> dict[str, SkillRecord]:
        self._skills.clear()
        root = self.active_skills_dir()
        if not root.is_dir():
            return {}
        for skill_md in sorted(root.glob("*/SKILL.md")):
            raw = skill_md.read_text(encoding="utf-8", errors="replace")
            meta, body = _parse_frontmatter(raw)
            name = meta.get("name", "").strip() or skill_md.parent.name
            desc = meta.get("description", "").strip() or "No description provided."
            self._skills[name] = SkillRecord(
                name=name,
                description=" ".join(desc.split()),
                path=skill_md,
                body=body.strip(),
            )
        return dict(self._skills)

    def format_catalog(self) -> str:
        if not self._skills:
            return "(no skills installed)"
        return "\n".join(f"- {s.name}: {s.description}" for s in self._skills.values())

    def load_skill(self, name: str) -> str:
        rec = self._skills.get(name)
        if rec is None:
            available = ", ".join(self._skills) or "none"
            return f"Error: Unknown skill '{name}'. Available skills: {available}"
        return f"<skill name=\"{rec.name}\">\n{rec.body}\n</skill>"
