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

# Direct runs cannot follow links, so ship the method plus one calibration
# example and skip the index and provenance table: both only make sense with a
# reader that can open the files they point at.
WRITER_CORE_FILES = (
    "SKILL.md",
    "references/overseas-ecommerce/general-product-demonstration.md",
    "references/overseas-ecommerce/knowledge/stories/table-color-choice/profile.md",
)

# The director PE requires SKILL.md, the methods and one full example before a
# first draft. DSH opens them on demand; a direct call has to carry them.
DIRECTOR_LEAN_FILES = (
    "SKILL.md",
    "references/overseas-ecommerce/director-methods.md",
    "references/overseas-ecommerce/director-examples.md",
)

DIRECTOR_FULL_FILES = DIRECTOR_LEAN_FILES + (
    "references/overseas-ecommerce/director-handbook.md",
)


def _read_optional(path: Path) -> str | None:
    if path.is_file():
        return path.read_text(encoding="utf-8").strip()
    return None


def _section(title: str, body: str) -> str:
    return f"### {title}\n\n{body}\n"


def load_stage_skills(
    root: Path,
    stage: str,
    selection: dict,
    *,
    include_host: bool = True,
    lean: bool = True,
) -> str:
    """Return concatenated skill reference text for step2 (writer) or step4 (director).

    Per step4_导演.md & overseas-ecommerce-director/SKILL.md:
    - step2 loads selected host/outfit/location profiles + writer core handbooks.
    - step4 MUST NOT re-load host/location profiles (it uses what step2 already established),
      and in Lean mode loads only overseas-ecommerce-director/SKILL.md so heavy cinematography
      handbooks do not bloat the director script or override the lean 2-key output contract.
    """
    skills_root = Path(root) / ".agents" / "skills"
    sections: list[str] = []

    host_id = str(selection.get("主播") or "Z001").strip()
    outfit_id = str(selection.get("穿搭") or "C002").strip()
    loc_id = str(selection.get("场地") or "P001").strip()

    if stage == "step2":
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

        w_root = skills_root / "overseas-ecommerce-writer"
        for rel in WRITER_CORE_FILES:
            body = _read_optional(w_root / rel)
            if body:
                sections.append(_section(f"编剧 Skill：{rel}", body))
    elif stage == "step4":
        d_root = skills_root / "overseas-ecommerce-director"
        files = DIRECTOR_LEAN_FILES if lean else DIRECTOR_FULL_FILES
        for rel in files:
            body = _read_optional(d_root / rel)
            if body:
                sections.append(_section(f"导演 Skill：{rel}", body))

    if not sections:
        return ""
    if stage == "step4":
        header = (
            "## 已预加载的导演 Skill 正文\n\n"
            "以下为本次导演阶段所需的 `overseas-ecommerce-director` 入口、导演方法与完整分镜示例。"
            "人物身份、完整造型与场地均以输入 JSON 中的 `编剧稿` 为准，请严格按照系统指令第五节输出"
            "仅含 `详细分镜剧本`（Markdown 字符串）与 `创作资产补充建议`（数组）两键的 JSON。\n\n"
            "本次只提供以下材料，无法再读取任何其他文件或链接；"
            "材料未覆盖的部分按已有方法与任务条件独立创作，不要声称读过未提供的文件。\n\n"
        )
    else:
        header = (
            "## 已预加载的 Skill 与档案正文\n\n"
            "以下为本次任务已选主播、基础穿搭、拍摄场地及对应创作方法论的正文，"
            "请直接依据以下正文执行创作。\n\n"
            "本次只提供以下材料，无法再读取任何其他文件或链接；"
            "材料未覆盖的部分按已有方法与任务条件独立创作，不要声称读过未提供的文件。\n\n"
        )
    return header + "\n---\n\n".join(sections)
