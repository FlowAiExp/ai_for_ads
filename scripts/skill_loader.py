"""Direct local loader for .agents/skills/ reference profiles and handbooks.

Replaces DSH's runtime `skill`/`read` tool calls by injecting the exact selected
host, outfit, location, and writer/director reference documents directly into
the Gemini stage prompt (as explicitly permitted by step2/step4 PE rules).
"""
from __future__ import annotations

from pathlib import Path
import re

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
      and in legacy Lean mode loads the entry, methods and example. Full mode adds the handbook.
    v20261208 has a separate, smaller context policy in load_v1208_skills.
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


def _required_text(path: Path) -> str:
    body = _read_optional(path)
    if not body:
        raise ValueError("直连上下文缺少正文：" + str(path))
    return body


def _extract_sections(body: str, headings: tuple[str, ...], source: Path) -> str:
    """Copy complete Markdown sections, keeping subordinate headings intact."""
    lines = body.splitlines()
    blocks = []
    for heading in headings:
        try:
            start = lines.index(heading)
        except ValueError:
            raise ValueError(f"直连上下文缺少章节 {heading}：{source}") from None
        level = len(heading) - len(heading.lstrip("#"))
        end = len(lines)
        for i in range(start + 1, len(lines)):
            match = re.match(r"^(#{1,6}) ", lines[i])
            if match and len(match[1]) <= level:
                end = i
                break
        block = "\n".join(lines[start:end]).strip()
        if not any(line.strip() and not line.startswith("#") for line in lines[start + 1:end]):
            raise ValueError(f"直连上下文章节为空 {heading}：{source}")
        blocks.append(block)
    return "\n\n".join(blocks)


def load_v1208_skills(root: Path, stage: str, selection: dict) -> str:
    """v1208: selected descriptions and short methods; no director skill.

    Direct models have no file tools. Supply method sections to choose from,
    rather than pretending to perform model-driven retrieval or shipping cases.
    Required selected profiles fail explicitly instead of disappearing silently.
    """
    if stage != "step2":
        return ""
    skills_root = Path(root) / ".agents" / "skills"
    host_id = str(selection.get("主播") or "Z001").strip()
    outfit_id = str(selection.get("穿搭") or "C002").strip()
    loc_id = str(selection.get("场地") or "P001").strip()
    host_rel = HOST_PROFILES.get(host_id)
    outfit_rel = OUTFIT_PROFILES.get((host_id, outfit_id))
    loc_rel = LOCATION_PROFILES.get(loc_id)
    if not host_rel or not outfit_rel or not loc_rel:
        raise ValueError(f"直连上下文没有所选档案映射：{host_id}/{outfit_id}/{loc_id}")

    host_path = skills_root / "ecommerce-hosts" / host_rel
    host_body = _required_text(host_path)
    host = _extract_sections(host_body, (
        "### 1. 人物身份与气质", "### 3. 头发与皮肤", "### 4. 身形与体态",
    ), host_path)
    voice = next((line for line in host_body.splitlines() if line.startswith("- 语音语言、")), "")
    if not voice:
        raise ValueError("直连上下文缺少主播声音边界：" + str(host_path))
    outfit_path = skills_root / "ecommerce-hosts" / outfit_rel
    outfit = _extract_sections(_required_text(outfit_path), ("## 一、完整基础穿搭描述",), outfit_path)
    loc_path = skills_root / "ecommerce-locations" / loc_rel
    loc_headings = {
        "P001": ("## 一、用户提供的场地资料", "## 二、视频使用规则与解释边界"),
        "P002": ("## 一、基于参考图片的场地描述", "## 二、匹配参考与视频使用规则"),
    }
    location = _extract_sections(_required_text(loc_path), loc_headings[loc_id], loc_path)
    sections = [
        _section(f"主播档案（{host_id}）｜身份、外形与声音边界", host + "\n\n" + voice),
        _section(f"主播基础穿搭档案（{host_id}/{outfit_id}）｜整套描述", outfit),
        _section(f"拍摄场地档案（{loc_id}）｜场地描述与使用边界", location),
    ]
    patterns = skills_root / "overseas-ecommerce-writer" / "references/overseas-ecommerce/knowledge/patterns"
    methods = (
        ("goal-to-choice", ("## 要解决什么问题", "## 什么时候用", "## 怎样构思")),
        ("process-to-result", ("## 要解决什么问题", "## 什么时候用", "## 怎样选择步骤")),
        ("information-sharing", ("## 要解决什么问题", "## 怎样分配信息", "## 同时说明，不只是机械去重")),
    )
    for name, headings in methods:
        path = patterns / name / "profile.md"
        body = _read_optional(path)
        if not body:
            continue
        sections.append(_section(f"可选编剧方法摘录｜{name}",
                                 _extract_sections(body, headings, path)))
    return (
        "## 已预加载的档案描述与可选方法\n\n"
        "以下正文来自本次所选档案；没有提供图片或音频，不声称已看图、试听。"
        "方法摘录按任务需要使用，不是必套剧情或动作详细程度的模板。"
        "本次直连没有文件工具，不再检索、猜路径或打开链接；未提供的资料不声称读过。"
        "输出字段和简洁要求以系统 PE 为准。\n\n"
    ) + "\n---\n\n".join(sections)
