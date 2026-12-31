"""Loader for TradingAgents-inspired Markdown agent, department, and SKILL.md specs."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml


@dataclass(frozen=True)
class MarkdownSpec:
    name: str
    kind: str  # "agent" | "department" | "skill"
    frontmatter: dict[str, Any] = field(default_factory=dict)
    body: str = ""
    path: Path | None = None

    @property
    def label(self) -> str:
        return str(self.frontmatter.get("label", self.name.replace("_", " ").title()))

    @property
    def description(self) -> str:
        return str(self.frontmatter.get("description", self.frontmatter.get("purpose", "")))

    @property
    def checklist(self) -> list[str]:
        raw = self.frontmatter.get("checklist", [])
        return [str(x) for x in raw] if isinstance(raw, list) else []

    @property
    def skills(self) -> list[str]:
        raw = self.frontmatter.get("skills", [])
        return [str(x) for x in raw] if isinstance(raw, list) else []


def parse_markdown_spec(path: Path, kind: str) -> MarkdownSpec:
    text = path.read_text(encoding="utf-8")
    frontmatter: dict[str, Any] = {}
    body = text.strip()
    if text.startswith("---"):
        parts = text.split("---", 2)
        if len(parts) == 3:
            parsed = yaml.safe_load(parts[1])
            if isinstance(parsed, dict):
                frontmatter = parsed
            body = parts[2].strip()
    name = str(frontmatter.get("name", path.parent.name if path.name == "SKILL.md" else path.stem))
    return MarkdownSpec(name=name, kind=kind, frontmatter=frontmatter, body=body, path=path)


class SpecCatalog:
    def __init__(self, specs_dir: Path) -> None:
        self.specs_dir = Path(specs_dir)
        self.agents: dict[str, MarkdownSpec] = {}
        self.departments: dict[str, MarkdownSpec] = {}
        self.skills: dict[str, MarkdownSpec] = {}
        self.reload()

    def reload(self) -> None:
        self.agents.clear()
        self.departments.clear()
        self.skills.clear()

        for p in sorted((self.specs_dir / "agents").glob("*.md")) if (self.specs_dir / "agents").exists() else []:
            spec = parse_markdown_spec(p, "agent")
            self.agents[spec.name] = spec

        for p in sorted((self.specs_dir / "departments").glob("*.md")) if (self.specs_dir / "departments").exists() else []:
            spec = parse_markdown_spec(p, "department")
            self.departments[spec.name] = spec

        skills_root = self.specs_dir / "skills"
        if skills_root.exists():
            for p in sorted(skills_root.glob("*/SKILL.md")):
                spec = parse_markdown_spec(p, "skill")
                self.skills[spec.name] = spec

    def summary(self) -> dict[str, list[dict[str, Any]]]:
        def _fmt(s: MarkdownSpec) -> dict[str, Any]:
            return {
                "name": s.name,
                "label": s.label,
                "description": s.description,
                "checklist": s.checklist,
                "skills": s.skills,
                "path": str(s.path) if s.path else "",
            }

        return {
            "agents": [_fmt(s) for s in self.agents.values()],
            "departments": [_fmt(s) for s in self.departments.values()],
            "skills": [_fmt(s) for s in self.skills.values()],
        }
