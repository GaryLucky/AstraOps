"""Skill list snapshots for users and the lead agent."""
from dataclasses import dataclass

from .engine import SkillEngine, SkillSource


@dataclass(frozen=True)
class SkillSummary:
    name: str
    description: str
    source: SkillSource
    enabled: bool
    effective: bool
    shadowed_by: SkillSource | None


def skill_summaries(engine: SkillEngine) -> list[SkillSummary]:
    return [
        SkillSummary(s.name, s.description, s.source, s.enabled, s.effective, s.shadowed_by)
        for s in engine.list_all()
    ]


def skill_heading(items: list[SkillSummary]) -> str:
    return f"技能列表 · {sum(item.effective for item in items)} / {len(items)} 生效" if items else "暂无技能"


def format_skills(items: list[SkillSummary]) -> str:
    lines = [skill_heading(items)]
    for item in items:
        status = "生效中" if item.enabled else "已停用"
        if item.enabled and item.shadowed_by:
            status = f"被 {item.shadowed_by} 覆盖"
        lines.append(f"- {item.name} · {item.source} · {status}  {item.description}")
    return "\n".join(lines)
