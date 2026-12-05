"""Small, deterministic handoff contract for the Lean step2/step4 prompt set."""
from __future__ import annotations

import math
import re

from errors import PipelineError as DshError
from matching import used_matching_ids
from production import effective_production


WRITER_KEYS = {"状态", "制作参数调整", "本片设定", "本片展示搭配", "镜头", "创作资产补充建议"}
SETTING_KEYS = {"商品与版本", "人物与造型", "场地与光线", "全片保持", "客户要求落点", "配时预算"}
SHOT_KEYS = {"镜号", "开始秒", "结束秒", "作用", "画面", "口播", "其他声画", "拍摄", "接续"}
SPEECH_KEYS = {"文本", "开始秒", "结束秒", "声画方式"}
SUGGESTION_KEYS = {"补充编号", "类别", "名称", "内容要求", "沿用依据与限制", "关联镜号"}


def fields(value, keys, where):
    if not isinstance(value, dict) or set(value) != keys:
        raise DshError(f"{where} 字段不符合 Lean 契约")


def nonempty(value, where):
    if not isinstance(value, str) or not value.strip():
        raise DshError(f"{where} 必须是非空文本")


def time_number(value, where):
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise DshError(f"{where} 必须是非负秒数")


def interval(row, where, lower=0, upper=None):
    start, end = row["开始秒"], row["结束秒"]
    time_number(start, where + ".开始秒")
    time_number(end, where + ".结束秒")
    if start < lower - 1e-8 or end <= start or (upper is not None and end > upper + 1e-8):
        raise DshError(f"{where} 时间越界或起止颠倒")
    return start, end


def ordered_shots(shots, duration):
    if not isinstance(shots, list) or not shots:
        raise DshError("Lean 镜头不能为空")
    cursor = 0
    for number, shot in enumerate(shots, 1):
        fields(shot, SHOT_KEYS, f"镜头{number}")
        if type(shot["镜号"]) is not int or shot["镜号"] != number:
            raise DshError("Lean 镜号须从 1 连续编号")
        start, cursor_next = interval(shot, f"镜头{number}", upper=duration)
        if not math.isclose(start, cursor, abs_tol=1e-8):
            raise DshError("Lean 镜头时间有空隙或重叠")
        cursor = cursor_next
    if not math.isclose(cursor, duration, abs_tol=1e-8):
        raise DshError("Lean 镜头未覆盖片尾")


def suggestions(rows, shot_count, expanded=False):
    if not isinstance(rows, list) or len(rows) > 2:
        raise DshError("Lean 创作资产补充建议须为最多两项的数组")
    for number, row in enumerate(rows, 1):
        keys = SUGGESTION_KEYS | ({"生图提示词", "可用参考资产"} if expanded else set())
        fields(row, keys, f"创作资产补充建议{number}")
        if row["补充编号"] != f"B{number:02d}" or row["类别"] not in {"道具", "搭配物", "关键组合状态"}:
            raise DshError("Lean 补图编号或类别无效")
        for key in ("名称", "内容要求", "沿用依据与限制"):
            nonempty(row[key], f"创作资产补充建议{number}.{key}")
        references(row["关联镜号"], shot_count, f"创作资产补充建议{number}.关联镜号")
        if expanded:
            nonempty(row["生图提示词"], f"创作资产补充建议{number}.生图提示词")
            if not isinstance(row["可用参考资产"], list):
                raise DshError("可用参考资产须为数组")


def references(numbers, shot_count, where):
    if (not isinstance(numbers, list) or any(type(item) is not int or item < 1 or item > shot_count for item in numbers)
            or len(numbers) != len(set(numbers))):
        raise DshError(f"{where} 须引用现有镜号且不可重复")


def speech_atoms(value):
    return re.findall(r"[A-Za-z0-9]+(?:['’\-][A-Za-z0-9]+)*|[^\sA-Za-z0-9]", value)


def english_words(value):
    return re.findall(r"[A-Za-z0-9]+(?:['’\-][A-Za-z0-9]+)*", value)


def validate_lean_step2(value, production):
    if value.get("状态") == "不正常":
        fields(value, {"状态", "阻断原因"}, "Lean step2 异常稿")
        if not isinstance(value["阻断原因"], list) or not value["阻断原因"]:
            raise DshError("Lean step2 阻断原因不能为空")
        for item in value["阻断原因"]:
            nonempty(item, "阻断原因")
        return "blocked"
    fields(value, WRITER_KEYS, "Lean step2 正常稿")
    if value["状态"] != "正常":
        raise DshError("Lean step2 状态无效")
    effective = effective_production(production, value["制作参数调整"])
    setting = value["本片设定"]
    fields(setting, SETTING_KEYS, "本片设定")
    for key in ("商品与版本", "人物与造型", "场地与光线"):
        nonempty(setting[key], "本片设定." + key)
    if not isinstance(setting["全片保持"], list):
        raise DshError("全片保持须为数组")
    for item in setting["全片保持"]:
        nonempty(item, "全片保持")
    used_matching_ids(value)
    shots = value["镜头"]
    ordered_shots(shots, effective["视频时长"])
    if effective["剪辑方式"] == "一镜到底" and len(shots) != 1:
        raise DshError("一镜到底只能有一镜")
    budget = setting["配时预算"]
    if not isinstance(budget, dict) or set(budget) - {"准备步骤镜号", "客户结果窗口", "完整流程依据"}:
        raise DshError("本片设定.配时预算 字段不符合 Lean 契约")
    if not {"准备步骤镜号", "客户结果窗口"} <= set(budget):
        raise DshError("本片设定.配时预算 缺少镜号或结果窗口")
    basis = budget.get("完整流程依据", "")
    if not isinstance(basis, str):
        raise DshError("完整流程依据须为客户原句或空文本")
    prep = budget["准备步骤镜号"]
    references(prep, len(shots), "本片设定.配时预算.准备步骤镜号")
    prep_seconds = sum(shots[number - 1]["结束秒"] - shots[number - 1]["开始秒"] for number in prep)
    if not basis.strip() and prep_seconds > effective["视频时长"] * 0.25 + 1e-8:
        raise DshError("Lean 准备步骤累计超过片长四分之一")
    windows = budget["客户结果窗口"]
    if not isinstance(windows, list):
        raise DshError("本片设定.配时预算.客户结果窗口须为数组")
    requirements = setting["客户要求落点"]
    if not isinstance(requirements, list):
        raise DshError("客户要求落点须为数组")
    for item in requirements:
        if (not isinstance(item, dict) or not {"要求", "镜号"} <= set(item)
                or set(item) - {"要求", "镜号", "未落实原因"}):
            raise DshError("客户要求落点 字段不符合 Lean 契约")
        nonempty(item["要求"], "客户要求落点.要求")
        references(item["镜号"], len(shots), "客户要求落点.镜号")
        reason = item.get("未落实原因", "")
        if not isinstance(reason, str) or (not item["镜号"] and not reason.strip()):
            raise DshError("未落实的要求须填写原因")
        if item["镜号"] and reason.strip():
            raise DshError("已落实的要求不填写未落实原因")
    requirement_texts = {item["要求"] for item in requirements if item["镜号"]}
    if not windows:
        raise DshError("Lean 最终展示结果窗口不能为空")
    for number, window in enumerate(windows, 1):
        fields(window, {"要求", "镜号", "开始秒", "结束秒"}, f"客户结果窗口{number}")
        nonempty(window["要求"], f"客户结果窗口{number}.要求")
        if requirement_texts and window["要求"] not in requirement_texts:
            raise DshError(f"客户结果窗口{number}须对应客户要求落点")
        references([window["镜号"]], len(shots), f"客户结果窗口{number}.镜号")
        shot = shots[window["镜号"] - 1]
        interval(window, f"客户结果窗口{number}", shot["开始秒"], shot["结束秒"])
        if window["镜号"] in prep and not basis.strip():
            raise DshError(f"客户结果窗口{number}不能落在准备步骤镜头")
    suggestions(value["创作资产补充建议"], len(shots))

    spoken = []
    previous_end = 0
    for number, shot in enumerate(shots, 1):
        for key in ("作用", "画面", "拍摄", "接续"):
            nonempty(shot[key], f"镜头{number}.{key}")
        if not isinstance(shot["其他声画"], str):
            raise DshError(f"镜头{number}.其他声画须为文本")
        if not isinstance(shot["口播"], list):
            raise DshError(f"镜头{number}.口播须为数组")
        for segment in shot["口播"]:
            fields(segment, SPEECH_KEYS, f"镜头{number}.口播")
            nonempty(segment["文本"], f"镜头{number}.口播.文本")
            start, end = interval(segment, f"镜头{number}.口播", shot["开始秒"], shot["结束秒"])
            if start < previous_end - 1e-8:
                raise DshError("Lean 口播句段时间重叠或倒序")
            previous_end = end
            mode = segment["声画方式"]
            if mode not in {"出镜同步", "同主播画外"}:
                raise DshError("Lean 口播声画方式无效")
            if effective["声画方式"] != "自动" and mode != effective["声画方式"]:
                raise DshError("Lean 口播违反固定声画方式")
            if effective["语音语言"].strip().casefold() in {"英文", "英语", "english", "en", "en-us", "en-gb"}:
                count = len(english_words(segment["文本"]))
                if not count or count / (end - start) > 3.3 + 1e-8:
                    raise DshError(f"镜头{number}口播超过 3.3 词/秒")
            spoken.append(segment["文本"])
    if effective["主播是否口播"] == "是" and not spoken:
        raise DshError("Lean step2 缺少必需口播")
    if effective["主播是否口播"] == "否" and spoken:
        raise DshError("Lean step2 在关闭口播时增加了台词")
    if effective["声音模式"] in {"无语音", "全静音"} and spoken:
        raise DshError("Lean step2 口播与声音模式冲突")
    if effective["是否生成音频"] == "否" and spoken:
        raise DshError("Lean step2 在关闭音频时增加了台词")
    if (effective["是否生成音频"] == "否" or effective["声音模式"] == "全静音") and any(
            shot["其他声画"].strip() for shot in shots) and effective["是否加字幕"] == "否":
        raise DshError("Lean step2 在全静音且无字幕时增加了声画内容")
    if effective["台词逐字锁定"] == "是":
        nonempty(effective["口播文本"], "逐字锁定口播原文")
        if speech_atoms(" ".join(spoken)) != speech_atoms(effective["口播文本"]):
            raise DshError("Lean step2 改动了逐字锁定台词")
    return "completed"


def validate_lean_step4(value, production, writer, expanded=False):
    if value.get("状态") == "不正常":
        fields(value, {"状态", "阻断原因"}, "Lean step4 异常稿")
        if not isinstance(value["阻断原因"], list) or not value["阻断原因"]:
            raise DshError("Lean step4 阻断原因不能为空")
        for item in value["阻断原因"]:
            nonempty(item, "阻断原因")
        return "blocked"
    fields(value, {"详细分镜剧本", "创作资产补充建议"}, "Lean step4 正常稿")
    text = value["详细分镜剧本"]
    nonempty(text, "详细分镜剧本")
    if re.search(r"```|~~~|</?[A-Za-z][^>]*>", text):
        raise DshError("Lean 导演稿不能包含代码围栏或 HTML")
    headings = list(re.finditer(r"^### ([^\n]+)$", text, re.MULTILINE))
    if not headings or headings[0][1].strip() != "全片设定" or len(headings) != len(writer["镜头"]) + 1:
        raise DshError("Lean 导演稿须有全片设定及与 step2 对应的镜头标题")
    if text[:headings[0].start()].strip():
        raise DshError("Lean 导演稿标题前不能有额外内容")
    global_text = text[headings[0].end():headings[1].start()]
    nonempty(global_text, "全片设定")
    for index, shot in enumerate(writer["镜头"], 1):
        heading = headings[index][1].strip()
        match = re.fullmatch(r"镜头(\d{2,})\s*[｜|]\s*(\d+(?:\.\d+)?)\s*秒?\s*[–—−-]\s*(\d+(?:\.\d+)?)\s*秒?\s*[｜|]\s*(.+)", heading)
        if not match or int(match[1]) != index or not math.isclose(float(match[2]), shot["开始秒"], abs_tol=1e-8) or not math.isclose(float(match[3]), shot["结束秒"], abs_tol=1e-8):
            raise DshError(f"Lean step4 镜头{index}编号或时间与 step2 不一致")
        body = text[headings[index].end():headings[index + 1].start() if index + 1 < len(headings) else len(text)]
        items = list(re.finditer(r"^[-*+]\s+(?:\*\*)?(画面|台词|拍摄)(?:\*\*)?\s*[：:]\s*", body, re.MULTILINE))
        top_items = list(re.finditer(r"^[-*+]\s+", body, re.MULTILINE))
        if [item[1] for item in items] != ["画面", "台词", "拍摄"] or len(top_items) != 3:
            raise DshError(f"Lean step4 镜头{index}须恰好包含画面、台词、拍摄三项")
        parts = [body[item.end():items[position + 1].start() if position + 1 < 3 else len(body)].strip()
                 for position, item in enumerate(items)]
        for part, name in zip(parts, ("画面", "台词", "拍摄")):
            nonempty(part, f"Lean step4 镜头{index}.{name}")
        stamps = list(re.finditer(
            r"(\d+(?:\.\d+)?)\s*[–—−-]\s*(\d+(?:\.\d+)?)\s*秒\s*[：:]", parts[1]))
        for segment in shot["口播"]:
            matched = False
            for position, stamp in enumerate(stamps):
                following = parts[1][stamp.end():stamps[position + 1].start() if position + 1 < len(stamps) else len(parts[1])]
                if segment["文本"] in following and math.isclose(float(stamp[1]), segment["开始秒"], abs_tol=1e-8) and math.isclose(float(stamp[2]), segment["结束秒"], abs_tol=1e-8):
                    matched = True
                    break
            if not matched:
                raise DshError(f"Lean step4 镜头{index}遗漏或改动了 step2 台词及时间")
        if shot["其他声画"].strip() and shot["其他声画"] not in parts[1]:
            raise DshError(f"Lean step4 镜头{index}遗漏字幕或其他声音")
    adopted = value["创作资产补充建议"]
    suggestions(adopted, len(writer["镜头"]), expanded)
    if len(adopted) != len(writer["创作资产补充建议"]):
        raise DshError("Lean step4 改变了补图建议数量")
    for before, after in zip(writer["创作资产补充建议"], adopted):
        if any(before[key] != after[key] for key in SUGGESTION_KEYS):
            raise DshError("Lean step4 改变了补图建议的内容或关联")
    return "completed"


def validate_lean_stage_output(stage, value, production, writer=None, expanded=False):
    if not isinstance(value, dict):
        raise DshError("Lean 阶段输出须为 JSON 对象")
    if stage == "step2":
        return validate_lean_step2(value, production)
    if stage == "step4":
        if not isinstance(writer, dict) or writer.get("状态") != "正常":
            raise DshError("Lean step4 缺少有效的 step2 编剧稿")
        return validate_lean_step4(value, production, writer, expanded)
    raise DshError("未知 Lean 阶段：" + str(stage))
