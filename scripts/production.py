"""Validate run-level video settings and apply the writer's permitted changes."""
from __future__ import annotations

from copy import deepcopy

from dsh_web import DshError


LOCKED_FIELDS = ("视频时长", "清晰度", "是否生成音频", "主播是否穿戴", "语音语言",
                 "主播是否口播", "画幅", "画风", "全片听感")
RATIOS = {"16:9", "4:3", "1:1", "3:4", "9:16", "21:9"}
RESOLUTIONS = {"480p", "720p"}


def video_settings(production: dict) -> dict:
    """Map four of the nine locked business fields to Seedance settings."""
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
    if type(audio) is not bool:
        raise DshError("是否生成音频 must be true or false")
    return {"ratio": ratio, "resolution": resolution, "duration": duration, "generate_audio": audio}


def locked_production(production: dict) -> dict:
    video_settings(production)
    if not isinstance(production.get("主播是否穿戴"), str) or production["主播是否穿戴"] not in {"是", "否", "自动"}:
        raise DshError("主播是否穿戴 must be 是, 否 or 自动")
    if not isinstance(production.get("主播是否口播"), str) or production["主播是否口播"] not in {"是", "否"}:
        raise DshError("主播是否口播 must be 是 or 否")
    if not production["是否生成音频"] and production["主播是否口播"] == "是":
        raise DshError("主播是否口播=是 requires 是否生成音频=true")
    for key in ("语音语言", "画风"):
        if not isinstance(production.get(key), str) or not production[key].strip():
            raise DshError(key + " must be nonempty text")
    if not isinstance(production.get("全片听感"), str) or production["全片听感"] not in {"现场听感", "广告片听感"}:
        raise DshError("全片听感 must be 现场听感 or 广告片听感")
    return {key: production[key] for key in LOCKED_FIELDS}


def effective_production(original: dict, changes: dict) -> dict:
    """Apply changes only to existing fields outside the nine business locks."""
    locked_production(original)
    if not isinstance(changes, dict):
        raise DshError("02 制作参数调整 must be an object")
    effective = deepcopy(original)
    for key, value in changes.items():
        if key in LOCKED_FIELDS:
            raise DshError("02 attempted to change locked production field: " + key)
        if key not in original:
            raise DshError("02 attempted to add an unknown production field: " + key)
        old = original[key]
        if type(value) is not type(old):
            raise DshError("02 production field has the wrong type: " + key)
        if isinstance(value, list) and not all(isinstance(item, str) for item in value):
            raise DshError("02 production list must contain strings: " + key)
        effective[key] = value
    if locked_production(effective) != locked_production(original):
        raise DshError("Locked production fields changed")
    return effective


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
    if not effective["是否生成音频"] and sounds:
        raise DshError("Writer added sounds while 是否生成音频=false")
    if mode == "全静音" and sounds:
        raise DshError("Writer added sounds while 声音模式=全静音")
    if choice == "否" and any(isinstance(item, dict) and item.get("类型") == "独立笑声" for item in sounds):
        raise DshError("Writer added human voice while 主播是否口播=否")
