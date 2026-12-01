"""Validate run-level video settings and apply the writer's permitted changes."""
from __future__ import annotations

from copy import deepcopy

from dsh_web import DshError


LOCKED_FIELDS = ("视频时长", "清晰度", "是否生成音频", "主播是否出镜", "主播是否穿戴", "语音语言",
                 "主播是否口播", "画幅", "画风", "全片听感")
RATIOS = {"16:9", "4:3", "1:1", "3:4", "9:16", "21:9"}
RESOLUTIONS = {"480p", "720p"}

# Literal defaults and enums from the shared step2/step4 production table. This
# module deliberately does not read prompts or skills at runtime.
DEFAULTS = {
    "视频用途": "TikTok商品广告", "主播是否出镜": "自动", "出镜范围": "自动",
    "声画方式": "自动", "口播量": "高密度", "口播文本": "", "台词逐字锁定": "否",
    "声音模式": "正常", "整体光影氛围": "阳光明媚、明亮通透", "剪辑方式": "多镜自主",
    "互动强度": "剧烈", "是否加字幕": "否", "字幕形式": "简短卖点", "字幕语言": "自动",
    "是否加音乐": "否", "是否加环境底声": "否", "是否加动作音": "否", "是否加独立笑声": "否",
    "说明语言": "中文", "商品展示版本": [], "行动引导": "自动", "拍摄与声音限制": [],
}
ENUMS = {
    "视频用途": {"TikTok商品广告", "商品详情页宣传"},
    "主播是否出镜": {"是", "否", "自动"}, "出镜范围": {"自动", "露脸", "半身", "全身", "仅手部", "局部身体"},
    "声画方式": {"自动", "出镜同步", "同主播画外"}, "口播量": {"高密度", "适中", "少量"},
    "台词逐字锁定": {"是", "否"}, "声音模式": {"正常", "无语音", "全静音"},
    "剪辑方式": {"多镜自主", "一镜到底", "指定形式"}, "互动强度": {"剧烈", "适中", "轻柔", "无接触"},
    "字幕形式": {"简短卖点", "逐字口播", "指定形式"}, "行动引导": {"自动", "不加", "指定内容"},
    **{key: {"是", "否"} for key in ("是否加字幕", "是否加音乐", "是否加环境底声", "是否加动作音", "是否加独立笑声")},
}


def selection_of(original: dict) -> dict:
    """Identity used by step2-step_final: input value, else the fixed default."""
    production = original.get("制作参数", {}) if isinstance(original, dict) else {}

    def pick(value, default):
        return value.strip() if isinstance(value, str) and value.strip() else default

    return {
        "主播": pick(original.get("客户指定主播"), "Z001"),
        "穿搭": pick(original.get("客户指定主播基础穿搭"), "C002"),
        "场地": pick(original.get("场地名字"), "P002"),
        "出镜": pick(production.get("主播是否出镜"), "自动"),
    }


def normalize_production(original: dict) -> dict:
    """Return a complete validated copy without changing the source snapshot.

    Sound-mode dependencies are checked against the adopted writer settings,
    not here: an explicit customer request can still change that unlocked mode.
    """
    locked_production(original)
    unknown = set(original) - set(LOCKED_FIELDS) - set(DEFAULTS)
    if unknown:
        raise DshError("Unknown production field: " + ", ".join(sorted(unknown)))
    result = deepcopy(DEFAULTS)
    result.update(deepcopy(original))
    for key, default in DEFAULTS.items():
        value = result[key]
        if isinstance(default, list):
            if not isinstance(value, list) or any(not isinstance(item, str) or not item.strip() for item in value):
                raise DshError(key + " must be a string list")
        elif not isinstance(value, str) or (key != "口播文本" and not value.strip()):
            raise DshError(key + " must be " + ("text" if key == "口播文本" else "nonempty text"))
        if key in ENUMS and value not in ENUMS[key]:
            raise DshError("Invalid production enum: " + key)
    return result


def video_settings(production: dict) -> dict:
    """Map four of the ten locked business fields to Seedance settings."""
    if not isinstance(production, dict):
        raise DshError("制作参数 must be an object")
    duration = production.get("视频时长")
    ratio = production.get("画幅")
    resolution = production.get("清晰度")
    audio = production.get("是否生成音频")
    if type(duration) is not int or not 4 <= duration <= 15:
        raise DshError("视频时长 must be an integer from 4 to 15 seconds for Seedance Fast")
    if not isinstance(ratio, str) or ratio not in RATIOS:
        raise DshError("画幅 is not supported by Seedance Fast")
    if not isinstance(resolution, str) or resolution not in RESOLUTIONS:
        raise DshError("清晰度 must be 480p or 720p for Seedance Fast")
    if not isinstance(audio, str) or audio not in {"是", "否"}:
        raise DshError("是否生成音频 must be 是 or 否")
    return {"ratio": ratio, "resolution": resolution, "duration": duration, "generate_audio": audio == "是"}


def locked_production(production: dict) -> dict:
    video_settings(production)
    production = dict(production)
    production.setdefault("主播是否出镜", DEFAULTS["主播是否出镜"])
    if production["主播是否出镜"] not in {"是", "否", "自动"}:
        raise DshError("主播是否出镜 must be 是, 否 or 自动")
    if not isinstance(production.get("主播是否穿戴"), str) or production["主播是否穿戴"] not in {"是", "否", "自动"}:
        raise DshError("主播是否穿戴 must be 是, 否 or 自动")
    if not isinstance(production.get("主播是否口播"), str) or production["主播是否口播"] not in {"是", "否"}:
        raise DshError("主播是否口播 must be 是 or 否")
    if production["是否生成音频"] == "否" and production["主播是否口播"] == "是":
        raise DshError("主播是否口播=是 requires 是否生成音频=是")
    for key in ("语音语言", "画风"):
        if not isinstance(production.get(key), str) or not production[key].strip():
            raise DshError(key + " must be nonempty text")
    if not isinstance(production.get("全片听感"), str) or production["全片听感"] not in {"现场听感", "广告片听感"}:
        raise DshError("全片听感 must be 现场听感 or 广告片听感")
    return {key: production[key] for key in LOCKED_FIELDS}


def effective_production(original: dict, changes: dict) -> dict:
    """Apply legal unlocked changes to the complete normalized configuration."""
    effective = normalize_production(original)
    if not isinstance(changes, dict):
        raise DshError("step2 制作参数调整 must be an object")
    for key, value in changes.items():
        if key in LOCKED_FIELDS:
            raise DshError("step2 attempted to change locked production field: " + key)
        if key not in DEFAULTS:
            raise DshError("step2 attempted to add an unknown production field: " + key)
        effective[key] = deepcopy(value)
    return normalize_production(effective)


def validate_writer_speech(effective: dict, writer: dict) -> None:
    """Check that the writer's sound plan follows the effective settings."""
    spoken = bool(writer["口播字幕与配时"]["口播全文"].strip())
    choice = effective["主播是否口播"]
    mode = effective.get("声音模式", "正常")
    sounds = writer["口播字幕与配时"].get("其他声音", [])
    if not isinstance(mode, str) or mode not in {"正常", "无语音", "全静音"}:
        raise DshError("声音模式 must be 正常, 无语音 or 全静音")
    if not isinstance(sounds, list) or any(not isinstance(item, dict) for item in sounds):
        raise DshError("Writer 其他声音 must be a list of objects")
    if choice == "是" and mode in {"无语音", "全静音"}:
        raise DshError("主播是否口播=是 conflicts with 声音模式=" + mode)
    if choice == "是" and not spoken:
        raise DshError("Writer omitted speech required by 主播是否口播=是")
    if choice == "否" and spoken:
        raise DshError("Writer added speech while 主播是否口播=否")
    if effective["是否生成音频"] == "否" and sounds:
        raise DshError("Writer added sounds while 是否生成音频=否")
    if mode == "全静音" and sounds:
        raise DshError("Writer added sounds while 声音模式=全静音")
    if choice == "否" and any(isinstance(item, dict) and item.get("类型") == "独立笑声" for item in sounds):
        raise DshError("Writer added human voice while 主播是否口播=否")
