"""Small, deterministic handoff contract for the Lean step2/step4 prompt set.

``validate_lean_stage_output`` is the v1 (anchor/lean/v20261201) checker and raises.
``lean_v2_issues`` is the v2 (anchor/lean/v20261206) checker: it only reports
findings, because the pipeline hands every model reply downstream and records
machine findings instead of blocking a stage.
"""
from __future__ import annotations

import math
import re

from dsh_web import DshError
from matching import used_matching_ids
from production import effective_production, normalize_production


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


V2_STEP_KEYS = {
    "step0": {"商品名称", "images", "客户要求", "商品事实", "卖点与声明", "操作流程", "图片清单", "搭配要求", "疑点"},
    "step1": {"商品", "图片角色", "疑点"},
    "step2": {"制作参数调整", "本片设定", "本片展示搭配", "镜头", "创作资产补充建议"},
    "step4": {"详细分镜剧本", "创作资产补充建议"},
    "step5": {"详细分镜剧本", "重做反馈落实情况"},
}
V2_IMAGE_ROLES = {"商品主体", "商品细节", "使用状态", "搭配物", "其他", "不确定"}
V2_SPEECH_MODES = {"出镜同步", "同主播画外"}
V2_ENGLISH = {"英文", "英语", "english", "en", "en-us", "en-gb"}


def _v2_numbers(values, count, where, issues):
    """Report every reference that is not an image number inside the pool."""
    result = []
    for item in values if isinstance(values, list) else []:
        if type(item) is not int or not 1 <= item <= count:
            issues.append(f"{where} 引用了无效图片序号 {item!r}")
            continue
        if item not in result:
            result.append(item)
    return result


V2_SPEECH_TARGET = {"少量": 0.9, "适中": 1.8, "高密度": 2.7}


def _v2_shots(value, duration, language, issues, density=None):
    shots = value.get("镜头")
    if not isinstance(shots, list) or not shots:
        issues.append("镜头 不能为空")
        return []
    cursor = 0.0
    previous_end = 0.0
    for number, shot in enumerate(shots, 1):
        if not isinstance(shot, dict):
            issues.append(f"镜头{number} 不是对象")
            continue
        if shot.get("镜号") != number:
            issues.append(f"镜头{number} 的镜号应为 {number}")
        start, end = shot.get("开始秒"), shot.get("结束秒")
        if not all(type(item) in (int, float) and math.isfinite(item) for item in (start, end)):
            issues.append(f"镜头{number} 的起止秒不是有限数值")
            continue
        if not math.isclose(float(start), cursor, abs_tol=1e-8):
            issues.append(f"镜头{number} 的开始秒 {start} 与上一镜结束秒 {cursor} 不连续")
        if float(end) <= float(start) or float(end) > duration + 1e-8:
            issues.append(f"镜头{number} 的起止秒越界或颠倒")
        cursor = float(end)
        speech = shot.get("口播")
        if not isinstance(speech, list):
            issues.append(f"镜头{number} 的口播不是数组")
            speech = []
        for segment in speech:
            if not isinstance(segment, dict):
                issues.append(f"镜头{number} 的口播有一项不是对象")
                continue
            text = segment.get("文本")
            s_start, s_end = segment.get("开始秒"), segment.get("结束秒")
            if not isinstance(text, str) or not text.strip():
                issues.append(f"镜头{number} 的口播缺少文本")
                continue
            if not all(type(item) in (int, float) and math.isfinite(item) for item in (s_start, s_end)):
                issues.append(f"镜头{number} 的口播起止秒不是有限数值")
                continue
            if float(s_start) < float(start) - 1e-8 or float(s_end) > float(end) + 1e-8 or float(s_end) <= float(s_start):
                issues.append(f"镜头{number} 的口播时间不在本镜内")
            if float(s_start) < previous_end - 1e-8:
                issues.append(f"镜头{number} 的口播与上一段重叠或倒序")
            previous_end = float(s_end)
            if segment.get("声画方式") not in V2_SPEECH_MODES:
                issues.append(f"镜头{number} 的口播声画方式无效")
            if isinstance(language, str) and language.strip().casefold() in V2_ENGLISH:
                words = len(english_words(text))
                target = V2_SPEECH_TARGET.get(density)
                limit = min(3.3, target + 0.3) if target else 3.3
                if not words or words / (float(s_end) - float(s_start)) > limit + 1e-8:
                    issues.append(f"镜头{number} 的英文口播超过 {limit:g} 词/秒或没有词")
    if not math.isclose(cursor, duration, abs_tol=1e-8):
        issues.append(f"镜头时间轴结束于 {cursor} 秒，未覆盖片长 {duration} 秒")
    return shots


def _v2_writer(value, context, issues):
    """Shared step2/step3 checks; step3 must keep step2's references."""
    count = context.get("images", 0)
    production = context.get("production") or {}
    rules = context.get("rules", "anchor-four-v1")
    try:
        effective = effective_production(production, value.get("制作参数调整", {}), rules)
    except (DshError, KeyError, TypeError, ValueError) as exc:
        issues.append("制作参数调整未通过校验：" + str(exc))
        effective = normalize_production(production, rules)
    step1 = context.get("step1") if isinstance(context.get("step1"), dict) else {}
    roles = step1.get("图片角色") if isinstance(step1.get("图片角色"), dict) else {}
    product_numbers = set(_v2_numbers(roles.get("商品参考图"), count, "step1 图片角色.商品参考图", []))
    matching_numbers = set()
    for row in roles.get("搭配参考") or []:
        if isinstance(row, dict):
            matching_numbers.update(_v2_numbers(row.get("图片序号"), count, "step1 图片角色.搭配参考", []))

    setting = value.get("本片设定")
    if not isinstance(setting, dict):
        issues.append("本片设定 不是对象")
        setting = {}
    primary = _v2_numbers(setting.get("主参考图片序号"), count, "本片设定.主参考图片序号", issues)
    if not primary:
        issues.append("本片设定.主参考图片序号 为空")
    if product_numbers:
        for number in primary:
            if number not in product_numbers:
                issues.append(f"主参考图片序号 {number} 不在 step1 图片角色.商品参考图 里")
    for row in setting.get("参考图说明") or []:
        if isinstance(row, dict):
            _v2_numbers([row.get("图片序号")], count, "本片设定.参考图说明", issues)

    for row in value.get("本片展示搭配") or []:
        if not isinstance(row, dict):
            issues.append("本片展示搭配 有一项不是对象")
            continue
        for number in _v2_numbers(row.get("参考素材"), count, "本片展示搭配.参考素材", issues):
            if matching_numbers and number not in matching_numbers:
                issues.append(f"本片展示搭配.参考素材 {number} 不在 step1 图片角色.搭配参考 里")

    shots = _v2_shots(value, effective["视频时长"], effective.get("语音语言"), issues,
                      effective.get("口播量"))
    _v2_budget(setting.get("配时预算"), shots, effective.get("视频时长", 0), issues)
    try:
        suggestions(value.get("创作资产补充建议"), len(shots) or 1)
    except DshError as exc:
        issues.append(str(exc))


def _v2_shot_refs(values, shot_count, where, issues):
    """Keep the shot numbers that exist; report every other reference."""
    result = []
    for item in values if isinstance(values, list) else []:
        if type(item) is not int or not 1 <= item <= shot_count:
            issues.append(f"{where} 引用了无效镜号 {item!r}")
            continue
        if item not in result:
            result.append(item)
    return result


def _v2_budget(budget, shots, duration, issues):
    """Check 配时预算: the prep-step cap and the result windows. Findings only."""
    if not isinstance(budget, dict):
        issues.append("本片设定.配时预算 不是对象")
        return
    allowed = {"准备步骤镜号", "完整流程依据", "客户结果窗口"}
    extra = set(budget) - allowed
    if extra:
        issues.append("本片设定.配时预算 含多余字段：" + "、".join(sorted(extra)))
    missing = {"准备步骤镜号", "客户结果窗口"} - set(budget)
    if missing:
        issues.append("本片设定.配时预算 缺少字段：" + "、".join(sorted(missing)))
    basis = budget.get("完整流程依据", "")
    if not isinstance(basis, str):
        issues.append("本片设定.配时预算.完整流程依据 不是文本")
        basis = ""

    shot_count = len(shots)
    prep = _v2_shot_refs(budget.get("准备步骤镜号"), shot_count, "配时预算.准备步骤镜号", issues)
    if shot_count and not basis.strip():
        seconds = sum(shots[number - 1]["结束秒"] - shots[number - 1]["开始秒"]
                      for number in prep if isinstance(shots[number - 1], dict))
        if type(duration) in (int, float) and seconds > float(duration) * 0.25 + 1e-8:
            issues.append(f"配时预算.准备步骤累计 {seconds:g} 秒，超过片长四分之一")

    windows = budget.get("客户结果窗口")
    if not isinstance(windows, list):
        issues.append("本片设定.配时预算.客户结果窗口 不是数组")
        return
    for number, window in enumerate(windows, 1):
        label = f"配时预算.客户结果窗口{number}"
        if not isinstance(window, dict):
            issues.append(label + " 不是对象")
            continue
        if set(window) - {"要求", "镜号", "开始秒", "结束秒"}:
            issues.append(label + " 含多余字段")
        if not isinstance(window.get("要求"), str) or not window["要求"].strip():
            issues.append(label + " 没有写要求")
        shot_number = window.get("镜号")
        if type(shot_number) is not int or not 1 <= shot_number <= shot_count:
            issues.append(f"{label} 引用了无效镜号 {shot_number!r}")
            continue
        shot = shots[shot_number - 1]
        if not isinstance(shot, dict):
            continue
        start, end = window.get("开始秒"), window.get("结束秒")
        if not all(type(item) in (int, float) and math.isfinite(item) for item in (start, end)):
            issues.append(label + " 的起止秒不是有限数值")
            continue
        if (float(start) < float(shot["开始秒"]) - 1e-8 or float(end) > float(shot["结束秒"]) + 1e-8
                or float(end) <= float(start)):
            issues.append(label + " 没有落在对应镜头内")
        if shot_number in prep and not basis.strip():
            issues.append(label + " 落在准备步骤镜头上")


def _v2_director(value, context, issues):
    text = value.get("详细分镜剧本")
    if not isinstance(text, str) or not text.strip():
        issues.append("详细分镜剧本 为空")
        return
    if re.search(r"```|~~~|</?[A-Za-z][^>]*>", text):
        issues.append("详细分镜剧本 不能包含代码围栏或 HTML")
    writer = context.get("step2") if isinstance(context.get("step2"), dict) else {}
    shots = writer.get("镜头") if isinstance(writer.get("镜头"), list) else []
    headings = list(re.finditer(r"^### ([^\n]+)$", text, re.MULTILINE))
    if not headings or headings[0][1].strip() != "全片设定":
        issues.append("导演稿须以 ### 全片设定 开头")
        return
    if shots and len(headings) != len(shots) + 1:
        issues.append(f"导演稿有 {len(headings) - 1} 个镜头标题，编剧稿有 {len(shots)} 个镜头")
    for index in range(1, len(headings)):
        body = text[headings[index].end():headings[index + 1].start() if index + 1 < len(headings) else len(text)]
        items = list(re.finditer(r"^[-*+]\s+(?:\*\*)?(画面|台词|拍摄)(?:\*\*)?\s*[：:]\s*", body, re.MULTILINE))
        if [item[1] for item in items] != ["画面", "台词", "拍摄"]:
            issues.append(f"导演稿镜头{index} 须恰好包含画面、台词、拍摄三项")
            continue
        if index <= len(shots) and isinstance(shots[index - 1], dict):
            shot = shots[index - 1]
            parts = [body[item.end():items[position + 1].start() if position + 1 < 3 else len(body)].strip()
                     for position, item in enumerate(items)]
            stamps = list(re.finditer(r"(\d+(?:\.\d+)?)\s*[–—−-]\s*(\d+(?:\.\d+)?)\s*秒\s*[：:]", parts[1]))
            speech = shot.get("口播")
            for segment in speech if isinstance(speech, list) else []:
                if not isinstance(segment, dict):
                    continue
                spoken = segment.get("文本")
                start, end = segment.get("开始秒"), segment.get("结束秒")
                if not isinstance(spoken, str) or not all(type(item) in (int, float) for item in (start, end)):
                    issues.append(f"编剧稿镜头{index} 的口播缺文本或时间，无法与导演稿核对")
                    continue
                matched = any(
                    spoken in parts[1][stamp.end():stamps[position + 1].start() if position + 1 < len(stamps) else len(parts[1])]
                    and math.isclose(float(stamp[1]), float(start), abs_tol=1e-8)
                    and math.isclose(float(stamp[2]), float(end), abs_tol=1e-8)
                    for position, stamp in enumerate(stamps))
                if not matched:
                    issues.append(f"导演稿镜头{index} 遗漏或改动了编剧稿的台词及时间")
                    break


def lean_v2_issues(stage, value, context=None):
    """Findings for one v2 stage reply; never raises and never blocks the run."""
    try:
        return _v2_findings(stage, value, context or {})
    except Exception as exc:  # a malformed reply must never break the stage
        return [f"契约检查未能完成（{type(exc).__name__}）：{exc}"]


def _v2_findings(stage, value, context):
    issues: list[str] = []
    if not isinstance(value, dict):
        return ["阶段回复不是 JSON 对象"]
    missing = V2_STEP_KEYS.get(stage, set()) - set(value)
    if missing:
        issues.append(f"{stage} 缺少字段：" + "、".join(sorted(missing)))
    count = context.get("images", 0)
    if stage == "step0":
        name = value.get("商品名称")
        if not isinstance(name, str) or not name.strip():
            issues.append("step0 商品名称 为空")
        elif isinstance(context.get("product_name"), str) and name.strip() != context["product_name"].strip():
            issues.append("step0 商品名称 与客户输入不一致，应原样保留")
        images = value.get("images")
        if not isinstance(images, list):
            issues.append("step0 images 不是数组")
        else:
            if any(not isinstance(row, dict) for row in images):
                issues.append("step0 images 有一项不是对象")
            elif [row.get("index") for row in images] != list(range(1, count + 1)):
                issues.append(f"step0 images 的 index 应按输入顺序覆盖 1..{count}")
        listing = value.get("图片清单")
        if not isinstance(listing, list):
            issues.append("step0 图片清单 不是数组")
        else:
            seen = []
            for row in listing:
                if not isinstance(row, dict) or type(row.get("index")) is not int:
                    issues.append("step0 图片清单 有一项缺少整数 index")
                    continue
                seen.append(row["index"])
                if row.get("暂定角色") not in V2_IMAGE_ROLES:
                    issues.append(f"step0 图片清单 {row['index']} 的暂定角色无效")
                if not isinstance(row.get("文字"), str):
                    issues.append(f"step0 图片清单 {row['index']} 缺少图上文字摘录")
                if row.get("文字置信度") not in {"高", "中", "低"}:
                    issues.append(f"step0 图片清单 {row['index']} 的文字置信度无效")
                if row.get("置信度") not in {"高", "中", "低"}:
                    issues.append(f"step0 图片清单 {row['index']} 的置信度无效")
            if sorted(seen) != list(range(1, count + 1)):
                issues.append(f"step0 图片清单 应覆盖 1..{count} 且不重复")
        for item in value.get("客户要求") or []:
            if not isinstance(item, dict) or item.get("类型") not in {"要求", "重点", "固定"}:
                issues.append("step0 客户要求 的类型无效")
                break
            if item.get("来源") not in {"创作要求", "商品详情"}:
                issues.append("step0 客户要求 的来源无效")
                break
        for item in value.get("卖点与声明") or []:
            if not isinstance(item, dict) or item.get("类型") not in {"客户卖点", "资料声明", "效果主张"}:
                issues.append("step0 卖点与声明 的类型无效")
                break
        image_source = re.compile(r"商品图:[1-9]\d*")
        for key in ("商品事实", "卖点与声明", "操作流程"):
            rows = value.get(key)
            if not isinstance(rows, list):
                issues.append(f"step0 {key} 不是数组")
                continue
            for number, row in enumerate(rows, 1):
                if not isinstance(row, dict):
                    issues.append(f"step0 {key} 第{number}项不是对象")
                    continue
                source = row.get("来源")
                if source != "商品详情" and not (isinstance(source, str) and image_source.fullmatch(source)):
                    issues.append(f"step0 {key} 第{number}项的来源无效")
                if key == "操作流程" and row.get("步骤序号") != number:
                    issues.append(f"step0 操作流程 第{number}项的步骤序号应为 {number}")
        for key in ("搭配要求", "疑点"):
            if key in value and not isinstance(value[key], list):
                issues.append(f"step0 {key} 不是数组")
        for number, row in enumerate(value.get("搭配要求") or [], 1):
            if isinstance(row, dict) and row.get("来源") not in {"搭配要求", "创作要求"}:
                issues.append(f"step0 搭配要求 第{number}项的来源无效")
    elif stage == "step1":
        product = value.get("商品") if isinstance(value.get("商品"), dict) else {}
        if not isinstance(product.get("名称"), str) or not product["名称"].strip():
            issues.append("step1 商品.名称 为空")
        if not isinstance(product.get("品牌"), str):
            issues.append("step1 商品.品牌 不是文本（无法确认时写空串）")
        if not isinstance(product.get("注意事项"), list):
            issues.append("step1 商品.注意事项 不是数组")
        for color in (product.get("款色") or {}).get("颜色") or []:
            if isinstance(color, dict):
                _v2_numbers(color.get("图片序号"), count, "step1 商品.款色.颜色.图片序号", issues)
        if len(product.get("卖点") or []) > 6:
            issues.append("step1 商品.卖点 超过 6 项")
        for item in product.get("卖点") or []:
            if isinstance(item, dict) and item.get("客户需求") not in {"是", "否"}:
                issues.append("step1 商品.卖点 的客户需求标记无效")
                break
        roles = value.get("图片角色") if isinstance(value.get("图片角色"), dict) else {}
        product_numbers = set(_v2_numbers(roles.get("商品参考图"), count, "step1 图片角色.商品参考图", issues))
        _v2_numbers(roles.get("其他"), count, "step1 图片角色.其他", issues)
        product_note_rows = roles.get("商品图说明") or []
        if not isinstance(product_note_rows, list):
            issues.append("step1 图片角色.商品图说明 不是数组")
            product_note_rows = []
        for row in product_note_rows:
            if not isinstance(row, dict):
                issues.append("step1 图片角色.商品图说明 有一项不是对象")
                continue
            numbers = _v2_numbers([row.get("图片序号")], count, "step1 图片角色.商品图说明", issues)
            if numbers and numbers[0] not in product_numbers:
                issues.append(f"商品图说明 {numbers[0]} 不在 step1 图片角色.商品参考图 里")
        for row in roles.get("搭配参考") or []:
            if isinstance(row, dict):
                _v2_numbers(row.get("图片序号"), count, "step1 图片角色.搭配参考.图片序号", issues)
    elif stage in {"step2", "step3"}:
        if not isinstance(value.get("制作参数调整"), dict):
            issues.append("制作参数调整 不是对象")
        _v2_writer(value, context, issues)
    elif stage == "step4":
        _v2_director(value, context, issues)
        writer = context.get("step2") if isinstance(context.get("step2"), dict) else {}
        adopted = value.get("创作资产补充建议")
        before = writer.get("创作资产补充建议")
        if isinstance(before, list) and adopted != before:
            issues.append("step4 的创作资产补充建议与编剧稿不一致")
    elif stage == "step5":
        if not isinstance(value.get("详细分镜剧本"), str) or not value["详细分镜剧本"].strip():
            issues.append("step5 详细分镜剧本 为空")
        if not isinstance(value.get("重做反馈落实情况"), list):
            issues.append("step5 重做反馈落实情况 不是数组")
    return issues
