"""Direct local loader for .agents/skills/ reference profiles and handbooks.

Replaces DSH's runtime `skill`/`read` tool calls by injecting the exact selected
host, outfit, location, and writer/director reference documents directly into
the Gemini stage prompt (as explicitly permitted by step2/step4 PE rules).
"""
from __future__ import annotations

from pathlib import Path

HOST_PROFILES = {
    "Z001": "references/lulu/profile.md",
}

OUTFIT_PROFILES = {
    ("Z001", "C001"): "references/lulu/outfits/c001/profile.md",
    ("Z001", "C002"): "references/lulu/outfits/c002/profile.md",
    ("Z001", "C003"): "references/lulu/outfits/c003/profile.md",
}

LOCATION_PROFILES = {
    "P001": "references/home/wood-courtyard-living-room/profile.md",
    "P002": "references/outdoor/lakeside-wooden-dock/profile.md",
}

WRITER_CORE_FILES = (
    "SKILL.md",
    "references/overseas-ecommerce/general-product-demonstration.md",
    "references/overseas-ecommerce/knowledge/index.md",
    "references/overseas-ecommerce/methodology-sources.md",
)

DIRECTOR_CORE_FILES = (
    "SKILL.md",
    "references/overseas-ecommerce/director-handbook.md",
    "references/overseas-ecommerce/director-methods.md",
    "references/overseas-ecommerce/knowledge/index.md",
)


def _read_optional(path: Path) -> str | None:
    if path.is_file():
        return path.read_text(encoding="utf-8").strip()
    return None


def _section(title: str, body: str) -> str:
    return f"### {title}\n\n{body}\n"


def load_stage_skills(root: Path, stage: str, selection: dict, *, include_host: bool = True) -> str:
    """Return concatenated skill reference text for step2 (writer) or step4 (director)."""
    skills_root = Path(root) / ".agents" / "skills"
    sections: list[str] = []

    host_id = str(selection.get("主播") or "Z001").strip()
    outfit_id = str(selection.get("穿搭") or "C002").strip()
    loc_id = str(selection.get("场地") or "P001").strip()

    if include_host:
        host_rel = HOST_PROFILES.get(host_id)
        if host_rel:
            body = _read_optional(skills_root / "ecommerce-hosts" / host_rel)
            if body:
                sections.append(_section(f"主播档案（{host_id}）", body))
        outfit_rel = OUTFIT_PROFILES.get((host_id, outfit_id))
        if outfit_rel:
            body = _read_optional(skills_root / "ecommerce-hosts" / outfit_rel)
            if body:
                sections.append(_section(f"主播基础穿搭档案（{host_id}/{outfit_id}）", body))

        loc_rel = LOCATION_PROFILES.get(loc_id)
        if loc_rel:
            body = _read_optional(skills_root / "ecommerce-locations" / loc_rel)
            if body:
                sections.append(_section(f"拍摄场地档案（{loc_id}）", body))

    if stage == "step2":
        w_root = skills_root / "overseas-ecommerce-writer"
        for rel in WRITER_CORE_FILES:
            body = _read_optional(w_root / rel)
            if body:
                sections.append(_section(f"编剧 Skill：{rel}", body))
    elif stage == "step4":
        d_root = skills_root / "overseas-ecommerce-director"
        for rel in DIRECTOR_CORE_FILES:
            body = _read_optional(d_root / rel)
            if body:
                sections.append(_section(f"导演 Skill：{rel}", body))

    if not sections:
        return ""
    header = (
        "## 已预加载的 Skill 与档案正文\n\n"
        "以下为本次任务已选主播、基础穿搭、拍摄场地及对应创作方法论的完整档案正文，"
        "请直接依据以下正文执行创作，无需再调用外部工具读取文件。\n\n"
    )
    return header + "\n---\n\n".join(sections)
