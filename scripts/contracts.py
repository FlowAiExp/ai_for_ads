"""Pure, deterministic stage-output contracts; no prompt, skill or file I/O."""
from __future__ import annotations

import math
import re

from errors import PipelineError as DshError
from production import DEFAULTS, effective_production, validate_writer_speech


def texts(names):
    return {name: str for name in names.split()}


def enum(*values):
    return ("enum", *values)


NUMBER = ("number",)
INTEGER = ("integer",)
POSITIVE = ("positive",)
CONFIDENCE = enum("", "高", "中", "低")
YES_NO = enum("", "是", "否")
INTERVAL = {"开始秒": NUMBER, "结束秒": NUMBER}
SUGGESTION = {"排序序号": POSITIVE, "补充编号": str, "类别": enum("", "场地", "道具", "搭配物", "关键组合状态"),
              **texts("名称 必要性与现有缺口 内容要求 沿用依据与限制"), "关联事件编号": [str]}
RESOURCE_KEYS = {"资产标识", "来源", "资源位置", "媒体类型", "参考用途", "保持内容", "使用限制", "核验状态"}
BRIEF = {
    "图片文字": [{"index": POSITIVE, "文本": str, "读取置信度": enum("高", "中", "低")}],
    "搭配图片文字": [{"素材编号": str, "文本": str, "读取置信度": enum("高", "中", "低")}],
    **{key: [{"内容": str, "来源": str}] for key in ("商品资料", "创作要求", "客户表达重点", "疑点与冲突", "搭配要求")},
    "商品操作流程": [{"步骤序号": POSITIVE, **texts("操作对象 动作与路径 操作位置 完成状态 来源"), "资料缺口": [str]}],
    "创作参考": [{**texts("来源 原文 借鉴范围"), "固定内容": [str]}],
}
PRODUCT = {
    "状态": enum("正常", "不正常"),
    "商品": {
        **texts("名称 领域 具体类别 识别依据 详细描述"),
        "品牌": {"名称": str, "信息依据": str, "读取置信度": CONFIDENCE},
        "型号与颜色信息": [texts("型号 颜色 区分特征 信息依据")],
        "可见事实": [{**texts("属性 内容"), "判断置信度": enum("高", "中", "低")}],
        "资料声明": [{**texts("声明内容 原文"), "读取置信度": enum("高", "中", "低")}],
        "相关未知": [texts("信息项 处理建议")],
        "使用说明": {"详情文本": str, "操作步骤": [str], "注意事项": [str]},
        "客户表达重点": [str],
        "使用场景": [{"场景": str, "依据类型": enum("资料展示", "资料声明", "普通用途推导"), "依据与边界": str}],
        "候选卖点": [{"内容": str, "客户需求": enum("是", "否"),
                    "依据类型": enum("可见特征", "资料声明", "用途与情境"), **texts("依据说明 表达边界")}],
    },
    "搭配参考": [texts("素材编号 对象 可见描述 用途 局限")],
    "资料概况": {"可用资料用途": [str], "资料局限与冲突": [str]},
    "外观约束": [{"特征": str}], "未经确认应避免": [str], "问题": [str],
}
WRITER = {
    "状态": enum("正常", "不正常"),
    "本片创作基础": {
        "主播": {"是否启用": YES_NO, **texts("客户指定 编号 名称 匹配依据 身份与表演资料 声音资料与局限"),
               "选择来源": enum("", "客户指定", "默认")},
        "基础穿搭": {"是否启用": YES_NO, **texts("客户指定 编号 名称 归属主播编号 匹配依据 完整套装描述"),
                 "选择来源": enum("", "客户指定", "默认")},
        "场地": {**texts("客户指定 编号 名称 补充编号 匹配依据 布局材质与陈设 光源与活动区"),
               "选择来源": enum("", "客户指定", "默认", "创作补充")},
        "最终造型": {**texts("穿戴判断与展示关系 完整造型"), "商品适配": [str], "保持项": [str]},
        "客户想法与要求": {"本次要求": [str], "固定内容": [str],
                    "参考沿用": [texts("参考内容摘录 采用范围 保留内容 调整内容 调整原因")]},
    },
    "本片展示搭配": [{**texts("对象 外观 使用关系 初始状态 变化安排"), "选择来源": enum("客户指定", "自主选配"),
                 "参考素材": [str], "保持要求": [str]}],
    "制作参数调整": ("changes",),
    "卖点与表达方式": {
        "采用卖点": [{**texts("卖点编号 卖点内容 表达重点 选择理由 采用依据 表达边界 画面呈现 台词或字幕说明"), "候选卖点序号": [POSITIVE]}],
        "客户重点承接": [{**texts("客户原意 实现方式 受限原因与已作调整"), "来源": enum("", "候选卖点", "客户表达重点", "创作要求"),
                    "候选卖点序号": NUMBER, "客户需求": YES_NO, "承接状态": enum("", "覆盖", "合并覆盖", "部分覆盖", "未覆盖"),
                    "关联卖点编号": [str], "覆盖位置": [str]}],
    },
    "剧情设计": {"实际剧情构想数量": INTEGER, **texts("表达主线 共同展示任务 组织办法 主要观看兴趣 开场方向 中段推进 结尾兑现 完成结果"),
             "连续事件": [{**texts("事件编号 起态 当下意图 主动作与接触 商品读点 反应与触发 完成态 观众新增理解 推进关系"), "关联卖点编号": [str]}]},
    "口播字幕与配时": {
        **texts("口播全文 说话者 语音语言"), "英文词数": NUMBER,
        "口播句段": [{**texts("句段编号 文本 语气与停连"), **INTERVAL, "关联事件编号": [str], "声画方式": enum("", "出镜同步", "同主播画外")}],
        "人声有声窗口": [INTERVAL], "计划人声有声秒数": NUMBER,
        "短停窗口": [{**INTERVAL, "作用": str}],
        "字幕条目": [{**texts("字幕编号 文本 语言"), **INTERVAL, "关联句段编号": [str]}],
        "其他声音": [{**texts("声音编号 内容与意图 说话者"), **INTERVAL, "类型": enum("", "音乐", "环境底声", "动作音", "独立笑声")}],
        "配时评估": {**texts("估时依据 时间压力"),
                 "动作与辨认窗口": [{"重点": str, "开始秒": NUMBER, "结束秒": NUMBER}]},
    },
    "详细分镜": {
        "共用展示与接续设计": {**texts("空间与观看锚点 全片初态 统一氛围 声音连续意图"),
                      **{key: [str] for key in ("版本与穿戴变化节点", "稳定项", "计划剪辑省略", "所需资产职责与资料局限")}},
        "镜头列表": [{"镜号": POSITIVE, **INTERVAL, "镜头作用": str, "关联事件编号": [str],
                  "剧情与画面": {**texts("详细画面描写 起态与继承 当下意图 主事件与动作接触 商品读点 反应触发与回落 观察与稳定窗口 完成态与新增理解"),
                            "镜内阶段": [{**INTERVAL, "状态与事件描述": str}]},
                  "台词与节奏": {**texts("完整台词与声画说明 表演与声画节奏"),
                            "台词引用": [{**texts("句段编号 实际词段"), **INTERVAL}], "字幕编号": [str], "声音编号": [str]},
                  "承接与拍摄意图": texts("观看范围与比较关系 切点或收束作用 下一镜接入状态 计划省略与版本接续 结果窗口")}],
    },
    "创作资产补充建议": [SUGGESTION],
    "编剧提醒": {key: [str] for key in ("不能改的内容", "可以调整的内容", "时间与执行提醒", "还需确认的事项")},
    "阻断原因": [str],
}


def reject_null(value):
    if value is None:
        raise DshError("Stage output contains null")
    if isinstance(value, float) and not math.isfinite(value):
        raise DshError("Stage output contains a non-finite number")
    if isinstance(value, dict):
        for item in value.values():
            reject_null(item)
    elif isinstance(value, list):
        for item in value:
            reject_null(item)


def check(value, schema, path="output"):
    if isinstance(schema, dict):
        if not isinstance(value, dict) or set(value) != set(schema):
            raise DshError(path + " fields do not match the fixed contract")
        for key, item in schema.items():
            check(value[key], item, path + "." + key)
    elif isinstance(schema, list):
        if not isinstance(value, list):
            raise DshError(path + " must be a list")
        for index, item in enumerate(value):
            check(item, schema[0], f"{path}[{index}]")
            if schema[0] is str:
                nonempty(item, f"{path}[{index}]")
    elif schema is str:
        if not isinstance(value, str):
            raise DshError(path + " must be text")
    elif schema[0] == "enum":
        if not isinstance(value, str) or value not in schema[1:]:
            raise DshError(path + " has an invalid enum")
    elif schema[0] == "number":
        if value != "" and (type(value) not in (int, float) or not math.isfinite(value) or value < 0):
            raise DshError(path + " must be a nonnegative number or empty text")
    elif schema[0] in {"integer", "positive"}:
        if type(value) is not int or value < (1 if schema[0] == "positive" else 0):
            raise DshError(path + " must be an integer")
    elif schema[0] == "changes":
        if not isinstance(value, dict):
            raise DshError(path + " must be an object")
        for key, item in value.items():
            if key not in DEFAULTS:
                raise DshError("step2 attempted to change a locked or unknown production field: " + key)
            # Validate standalone changes even when no production context exists.
            from production import ENUMS
            default = DEFAULTS[key]
            if isinstance(default, list):
                check(item, [str], path + "." + key)
            elif not isinstance(item, str) or (key != "口播文本" and not item.strip()):
                raise DshError(path + "." + key + " has the wrong type or empty text")
            if key in ENUMS and item not in ENUMS[key]:
                raise DshError(path + "." + key + " has an invalid enum")
    elif schema[0] in SPECIAL:
        SPECIAL[schema[0]](value, path)
    else:
        raise DshError(path + " uses an unsupported contract marker: " + str(schema[0]))


def nonempty(value, path):
    if not isinstance(value, str) or not value.strip():
        raise DshError(path + " must contain actual content")


def _face_marker(value, path):
    # Extra key validation (index/id ordering) stays in validate_step0; this only
    # guarantees the general checker never accepts an unchecked face row.
    if not isinstance(value, dict) or not isinstance(value.get("faces"), list):
        raise DshError(path + " must be an image face mapping")
    for box in value["faces"]:
        if (not isinstance(box, list) or len(box) != 4 or
                any(type(x) is not int or not 0 <= x <= 1000 for x in box) or
                box[0] >= box[2] or box[1] >= box[3]):
            raise DshError("Invalid normalized face box")


def _suggestion_marker(value, path):
    # Extra image-prompt keys are allowed here; suggestions() owns the exact
    # field set, because it knows whether image prompts are enabled.
    if not isinstance(value, dict) or not set(SUGGESTION) <= set(value):
        raise DshError(path + " must contain the eight suggestion fields")
    for key, schema in SUGGESTION.items():
        check(value[key], schema, path + "." + key)


def _resource_marker(value, path):
    if not isinstance(value, dict) or set(value) != RESOURCE_KEYS:
        raise DshError(path + " must contain exactly the eight resource keys")
    for key in RESOURCE_KEYS:
        if key == "保持内容":
            held = value[key]
            if not (isinstance(held, str) or
                    (isinstance(held, list) and all(isinstance(x, str) for x in held))):
                raise DshError(path + "." + key + " must be text or a text list")
            continue
        if not isinstance(value[key], str):
            raise DshError(path + "." + key + " must be text")
    for key in ("资产标识", "来源", "资源位置", "媒体类型"):
        nonempty(value[key], path + "." + key)


SPECIAL = {"face": _face_marker, "resource": _resource_marker, "suggestion": _suggestion_marker}


def reasons(value, normal, path):
    check(value, [str], path)
    if normal and value:
        raise DshError(path + " must be empty for normal output")
    if not normal and not value:
        raise DshError(path + " must contain blocking reasons")
    for item in value:
        nonempty(item, path)


def numbered(rows, key, prefix):
    ids = [row[key] for row in rows]
    if ids != [f"{prefix}{index:02d}" for index in range(1, len(ids) + 1)]:
        raise DshError(key + " must be continuous and unique")
    return {row[key]: row for row in rows}


def refs(ids, known, path):
    if any(item not in known for item in ids):
        raise DshError(path + " contains nonexistent references")


def interval(row, limit=None, within=None):
    start, end = row["开始秒"], row["结束秒"]
    if (type(start) not in (int, float) or type(end) not in (int, float) or
            not math.isfinite(start) or not math.isfinite(end) or not 0 <= start < end or
            (limit is not None and end > limit) or
            (within is not None and not within[0] <= start < end <= within[1])):
        raise DshError("Invalid start/end time or time outside its containing interval")
    return start, end


def timeline(rows, limit=None):
    end = 0
    for index, row in enumerate(rows, 1):
        if row["镜号"] != index:
            raise DshError("镜号 must start at 1 and be continuous")
        start, next_end = interval(row, limit)
        if not math.isclose(start, end, abs_tol=1e-8):
            raise DshError("Shot times must cover the film without gaps or overlaps")
        end = next_end
    if not rows or (limit is not None and not math.isclose(end, limit, abs_tol=1e-8)):
        raise DshError("Shot timeline does not cover the complete duration")


def atoms(text):
    # Preserve words and punctuation, while allowing cross-shot whitespace and
    # languages without word separators. Do not guess translation or semantics.
    return re.findall(r"[A-Za-z0-9]+(?:['’\-][A-Za-z0-9]+)*|[^\sA-Za-z0-9]", text)


def language_tag(value):
    """Normalize explicit language aliases, not the content or mixed languages."""
    tag = value.strip().casefold().replace("_", "-")
    if tag in {"英文", "英语", "english", "en", "en-us", "en-gb"}:
        return "en"
    if tag in {"中文", "汉语", "普通话", "chinese", "zh", "zh-cn", "zh-tw", "zh-hans", "zh-hant"}:
        return "zh"
    return tag


def contains_fragment(text, fragment):
    words, part = atoms(text), atoms(fragment)
    return bool(part) and any(words[index:index + len(part)] == part
                              for index in range(len(words) - len(part) + 1))


def validate_locked_text(production, effective, base, speech):
    # An inactive speech subparameter must not turn human voice back on.
    if effective["主播是否口播"] == "否" or effective["台词逐字锁定"] != "是":
        return
    requirements = base["客户想法与要求"]
    root = production.get("口播文本", "")
    fixed = requirements["固定内容"]
    adopted = [row for row in requirements["参考沿用"] if row["采用范围"].strip()]
    if not root.strip() and not fixed and not any(row["保留内容"].strip() for row in adopted):
        raise DshError("Verbatim speech lock has no recorded source text or fixed content")
    # Fixed-content entries are free text. Only entries literally contained in
    # the supplied root text are mechanically comparable; do not parse prose.
    locked = [item for item in fixed if contains_fragment(root, item)]
    if root.strip() and not adopted and not fixed:
        locked = [root]
    for text in locked:
        if not contains_fragment(speech["口播全文"], text):
            raise DshError("Adopted locked speech text must remain a continuous verbatim fragment")
    # An explicit reference/partial-lock range can be descriptive rather than
    # literal. PE/manual review still owns that semantic boundary.


def suggestions(rows, events=None, expanded=False):
    schema = {**SUGGESTION, **({"生图提示词": str, "可用参考资产": [("resource",)]} if expanded else {})}
    # Resource fields have no published type/enumeration table. Validate the
    # explicit eight keys and JSON/non-null values rather than inventing enums.
    if len(rows) > 2:
        raise DshError("创作资产补充建议 must contain at most two items")
    for index, row in enumerate(rows, 1):
        core = {key: value for key, value in row.items() if key not in {"生图提示词", "可用参考资产"}} if isinstance(row, dict) else row
        check(core, SUGGESTION, "创作资产补充建议")
        if not isinstance(row, dict) or set(row) != set(schema):
            raise DshError("Director asset fields do not match the image-prompt setting")
        if row["排序序号"] != index or row["补充编号"] != f"B{index:02d}":
            raise DshError("B suggestions must preserve continuous order and identifiers")
        for key in ("类别", "名称", "必要性与现有缺口", "内容要求", "沿用依据与限制"):
            nonempty(row[key], key)
        if events is not None:
            refs(row["关联事件编号"], events, "B.关联事件编号")
            if events and not row["关联事件编号"]:
                raise DshError("A normal asset suggestion must link to a reliable event")
        elif any(not re.fullmatch(r"E\d{2,}", value) for value in row["关联事件编号"]):
            raise DshError("Invalid B event reference")
        if expanded:
            nonempty(row["生图提示词"], "生图提示词")
            if not isinstance(row["可用参考资产"], list):
                raise DshError("可用参考资产 must be a list")
            for asset in row["可用参考资产"]:
                _resource_marker(asset, "可用参考资产")
    return {row["补充编号"]: row for row in rows}


def validate_step0(value):
    check(value, {"状态": enum("正常", "不正常"), "问题": [str], "images": [("face",)],
                  "matching_images": [("face",)], "客户信息整理": BRIEF})
    normal = value["状态"] == "正常"
    reasons(value["问题"], normal, "问题")
    if not normal and (value["images"] or value["matching_images"]):
        raise DshError("Stage step0 abnormal output must not contain image boxes")
    for key, identity in (("images", "index"), ("matching_images", "id")):
        seen = set()
        for index, row in enumerate(value[key], 1):
            if not isinstance(row, dict) or set(row) != {identity, "faces"}:
                raise DshError("Invalid stage-step0 face mapping")
            item = row[identity]
            if ((identity == "index" and (type(item) is not int or item != index)) or
                    (identity == "id" and (not isinstance(item, str) or not re.fullmatch(r"matching-\d{2}", item))) or item in seen):
                raise DshError("Stage-step0 image identities must be ordered and unique")
            seen.add(item)
            if not isinstance(row["faces"], list):
                raise DshError("faces must be a list")
            for box in row["faces"]:
                if (not isinstance(box, list) or len(box) != 4 or any(type(x) is not int or not 0 <= x <= 1000 for x in box) or
                        box[0] >= box[2] or box[1] >= box[3]):
                    raise DshError("Invalid normalized face box")
    brief = value["客户信息整理"]
    for key, rows in brief.items():
        for row in rows:
            fields = ({"文本"} if key in {"图片文字", "搭配图片文字"} else
                      {"来源", "原文"} if key == "创作参考" else
                      {"操作对象", "动作与路径", "来源"} if key == "商品操作流程" else {"内容", "来源"})
            for field in fields:
                nonempty(row[field], key + "." + field)
    for number, row in enumerate(brief["商品操作流程"], 1):
        if row["步骤序号"] != number:
            raise DshError("商品操作流程.步骤序号须从1连续编号")
        for gap in row["资料缺口"]:
            nonempty(gap, "商品操作流程.资料缺口")
        if not row["完成状态"].strip() and not row["资料缺口"]:
            raise DshError("商品操作流程缺少完成状态时须说明资料缺口")
    return "completed" if normal else "blocked"


def validate_step1(value):
    check(value, PRODUCT)
    normal = value["状态"] == "正常"
    reasons(value["问题"], normal, "问题")
    product = value["商品"]
    if len(product["候选卖点"]) > 6:
        raise DshError("Stage step1 has more than six candidate selling points")
    if normal:
        for key in ("名称", "领域", "具体类别", "识别依据", "详细描述"):
            nonempty(product[key], "商品." + key)
    for row in product["型号与颜色信息"]:
        for key in ("区分特征", "信息依据"):
            nonempty(row[key], key)
    for key, field in (("可见事实", "内容"), ("资料声明", "声明内容"), ("相关未知", "信息项"), ("使用场景", "场景"), ("候选卖点", "内容")):
        for row in product[key]:
            nonempty(row[field], key + "." + field)
    for row in value["外观约束"]:
        nonempty(row["特征"], "外观约束.特征")
    for row in product["资料声明"]:
        nonempty(row["原文"], "资料声明.原文")
    for row in value["搭配参考"]:
        nonempty(row["可见描述"], "搭配参考.可见描述")
        if not re.fullmatch(r"matching-\d{2}", row["素材编号"]):
            raise DshError("Invalid matching reference identity")
    if not normal and not value["资料概况"]["资料局限与冲突"]:
        raise DshError("Stage step1 blocking reasons must also be recorded in 资料局限与冲突")
    return "completed" if normal else "blocked"


def validate_step2(value, production=None, product=None):
    check(value, WRITER)
    normal = value["状态"] == "正常"
    reasons(value["阻断原因"], normal, "阻断原因")
    if len(value["创作资产补充建议"]) > 2:
        raise DshError("创作资产补充建议 must contain at most two items")
    if not normal:
        return "blocked"
    effective = effective_production(production, value["制作参数调整"]) if production is not None else None
    limit = effective["视频时长"] if effective is not None else None
    base = value["本片创作基础"]
    host, outfit, location = (base[key] for key in ("主播", "基础穿搭", "场地"))
    for row, prefix in ((host, "Z"), (outfit, "C")):
        if row["是否启用"] not in {"是", "否"}:
            raise DshError("Normal writer host/outfit activation must be 是 or 否")
        if row["是否启用"] == "是":
            if not re.fullmatch(prefix + r"\d{3}", row["编号"]):
                raise DshError("Invalid selected host/outfit identifier")
            for key in ("名称", "选择来源", "匹配依据"):
                nonempty(row[key], key)
        elif any(row[key] for key in row if key not in {"是否启用", "客户指定"}):
            raise DshError("Disabled host/outfit must not contain selected details")
    if outfit["是否启用"] == "是" and (host["是否启用"] != "是" or outfit["归属主播编号"] != host["编号"]):
        raise DshError("Writer outfit does not belong to the enabled host")
    if location["选择来源"] == "创作补充":
        if location["编号"]:
            raise DshError("New location must not claim an installed P identifier")
    elif location["选择来源"] not in {"客户指定", "默认"} or not re.fullmatch(r"P\d{3}", location["编号"]):
        raise DshError("Invalid selected location")
    for key in ("名称", "匹配依据", "布局材质与陈设", "光源与活动区"):
        nonempty(location[key], "场地." + key)
    if value["剧情设计"]["实际剧情构想数量"] < 1:
        raise DshError("Normal writer output must contain at least one actual conception")
    points = numbered(value["卖点与表达方式"]["采用卖点"], "卖点编号", "V")
    events = numbered(value["剧情设计"]["连续事件"], "事件编号", "E")
    speech = value["口播字幕与配时"]
    windows = speech["配时评估"]["动作与辨认窗口"]
    previous_end = 0
    for row in windows:
        if type(row["开始秒"]) not in (int, float) or type(row["结束秒"]) not in (int, float):
            raise DshError("动作与辨认窗口 must use numeric seconds")
        if not 0 <= row["开始秒"] < row["结束秒"]:
            raise DshError("动作与辨认窗口 must start before it ends")
        if limit is not None and row["结束秒"] > limit:
            raise DshError("动作与辨认窗口 must stay inside the film length")
        if row["开始秒"] < previous_end:
            raise DshError("动作与辨认窗口 must not overlap")
        previous_end = row["结束秒"]
        nonempty(row["重点"], "动作与辨认窗口.重点")
    if not windows and any(item["客户需求"] == "是" for item in value["卖点与表达方式"]["客户重点承接"]):
        raise DshError("客户重点承接 requires at least one 动作与辨认窗口")
    segments = numbered(speech["口播句段"], "句段编号", "D")
    subtitles = numbered(speech["字幕条目"], "字幕编号", "T")
    sounds = numbered(speech["其他声音"], "声音编号", "A")
    assets = suggestions(value["创作资产补充建议"], events)
    if location["补充编号"] and location["补充编号"] not in assets:
        raise DshError("Location references a nonexistent B suggestion")
    for row in events.values():
        refs(row["关联卖点编号"], points, "E.关联卖点编号")
    candidates = product["商品"]["候选卖点"] if product is not None else None
    for row in points.values():
        nonempty(row["卖点内容"], "采用卖点.卖点内容")
        ids = row["候选卖点序号"]
        if len(ids) != len(set(ids)) or (candidates is not None and any(index > len(candidates) for index in ids)):
            raise DshError("Invalid candidate selling-point positions")
    records = value["卖点与表达方式"]["客户重点承接"]
    recorded = []
    for row in records:
        refs(row["关联卖点编号"], points, "客户重点承接.关联卖点编号")
        if row["来源"] == "候选卖点":
            index = row["候选卖点序号"]
            if type(index) is not int or index < 1 or row["客户需求"] not in {"是", "否"}:
                raise DshError("Candidate customer record needs an integer position and original marker")
            if candidates is not None and (index > len(candidates) or row["客户需求"] != candidates[index - 1]["客户需求"]):
                raise DshError("Candidate customer marker differs from product context")
            recorded.append(index)
        elif row["候选卖点序号"] != "" or row["客户需求"] != "" or not row["来源"]:
            raise DshError("Non-candidate customer record must leave candidate metadata empty")
        if not row["承接状态"]:
            raise DshError("Normal customer record must contain an adoption status")
        if row["承接状态"] in {"覆盖", "合并覆盖", "部分覆盖"}:
            if not row["覆盖位置"]:
                raise DshError("Covered customer requirements must record actual coverage positions")
            nonempty(row["实现方式"], "客户重点承接.实现方式")
        elif row["覆盖位置"]:
            raise DshError("Uncovered customer requirements must not claim coverage positions")
        if row["承接状态"] in {"部分覆盖", "未覆盖"}:
            nonempty(row["受限原因与已作调整"], "受限原因与已作调整")
        known = set(points) | set(events) | set(segments) | set(subtitles) | set(sounds) | set(assets)
        for position in row["覆盖位置"]:
            # Paths and prose remain free text; only explicit IDs are checked.
            refs(re.findall(r"(?<![A-Za-z0-9])([VEDTAB]\d{2,})(?![A-Za-z0-9])", position), known, "覆盖位置")
            for shot_number in re.findall(r"镜(?:头|号)\s*(\d+)(?!\d)", position):
                if not 1 <= int(shot_number) <= len(value["详细分镜"]["镜头列表"]):
                    raise DshError("Coverage position references a nonexistent shot")
    if candidates is not None and any(recorded.count(index) != 1 for index, row in enumerate(candidates, 1) if row["客户需求"] == "是"):
        raise DshError("Every requested candidate must have one customer adoption record")
    previous = 0
    for row in segments.values():
        start, end = interval(row, limit)
        if start < previous:
            raise DshError("Speech segments must be in playback order without overlaps")
        previous = end
        nonempty(row["文本"], "口播句段.文本")
        if not row["声画方式"]:
            raise DshError("Actual speech segment must contain a sound-picture mode")
        refs(row["关联事件编号"], events, "D.关联事件编号")
    if atoms(speech["口播全文"]) != atoms(" ".join(row["文本"] for row in segments.values())):
        raise DshError("Speech full text differs from playback segments")
    spoken = bool(speech["口播全文"].strip())
    if spoken:
        nonempty(speech["说话者"], "说话者")
        nonempty(speech["语音语言"], "语音语言")
        if host["是否启用"] != "是":
            raise DshError("Actual host speech requires an enabled host identity")
        if speech["说话者"] not in {host["名称"], host["编号"]}:
            raise DshError("Speech speaker must be the selected host name or identifier")
        count = speech["英文词数"]
        language = language_tag(speech["语音语言"])
        if language == "en":
            if type(count) is not int or count != sum(any(char.isalnum() for char in word) for word in speech["口播全文"].split()):
                raise DshError("English word count must match actual whitespace-delimited words, excluding standalone punctuation")
            if effective is not None and count < limit * {"少量": 1, "适中": 2, "高密度": 3}[effective["口播量"]]:
                pressure = speech["配时评估"]["时间压力"]
                nonempty(pressure, "英文词数不足目标的具体时间压力说明")
                if pressure.strip().rstrip("。.!！") in {"无", "无压力", "暂无", "不适用", "无时间压力", "时间充足", "无明显压力", "无明显时间压力"}:
                    raise DshError("Below-target English speech needs a specific shortfall reason")
        elif count != "":
            raise DshError("Non-English speech must leave the English word count empty")
    elif segments or speech["说话者"] or speech["语音语言"] or speech["英文词数"] != "":
        raise DshError("No-speech output must leave speech identity, segments and word count empty")
    for rows in (speech["人声有声窗口"], speech["短停窗口"], speech["字幕条目"], speech["其他声音"]):
        for row in rows:
            interval(row, limit)
    seconds = speech["计划人声有声秒数"]
    if seconds != "" and limit is not None and seconds > limit:
        raise DshError("Planned voice seconds exceed the film duration")
    windows = sorted((row["开始秒"], row["结束秒"]) for row in speech["人声有声窗口"])
    voiced = 0
    covered_end = 0
    for start, end in windows:
        voiced += max(0, end - max(start, covered_end))
        covered_end = max(covered_end, end)
    human_ranges = [(row["开始秒"], row["结束秒"]) for row in segments.values()]
    human_ranges += [(row["开始秒"], row["结束秒"]) for row in sounds.values() if row["类型"] == "独立笑声"]
    possible = []
    for start, end in sorted(human_ranges):
        if possible and start <= possible[-1][1]:
            possible[-1] = (possible[-1][0], max(end, possible[-1][1]))
        else:
            possible.append((start, end))
    if any(not any(left <= start < end <= right for left, right in possible) for start, end in windows):
        raise DshError("Actual voiced windows must lie within speech or same-host laughter ranges")
    if human_ranges:
        if seconds == "":
            nonempty(speech["配时评估"]["估时依据"], "Unknown voice seconds.估时依据")
            nonempty(speech["配时评估"]["时间压力"], "Unknown voice seconds.时间压力")
        elif seconds == 0 or any(not any(max(row["开始秒"], start) < min(row["结束秒"], end) for start, end in windows) for row in segments.values()):
            raise DshError("Actual speech must not claim zero voice seconds or omit all voiced windows for a segment")
    if seconds != "" and not math.isclose(seconds, voiced, abs_tol=1e-8):
        raise DshError("Planned voice seconds must count the union of actual voiced windows only")
    if any(max(voice[0], pause["开始秒"]) < min(voice[1], pause["结束秒"]) for voice in windows for pause in speech["短停窗口"]):
        raise DshError("Short pauses must not overlap actual voiced windows")
    if not spoken and not any(row["类型"] == "独立笑声" for row in sounds.values()):
        if speech["人声有声窗口"] or type(seconds) not in (int, float) or seconds != 0:
            raise DshError("A definitively voiceless film must have empty windows and numeric 0 voice seconds")
    for row in subtitles.values():
        nonempty(row["文本"], "字幕.文本")
        nonempty(row["语言"], "字幕.语言")
        refs(row["关联句段编号"], segments, "T.关联句段编号")
    for row in sounds.values():
        nonempty(row["类型"], "声音.类型")
        nonempty(row["内容与意图"], "声音.内容与意图")
        if row["类型"] == "独立笑声":
            if host["是否启用"] != "是" or row["说话者"] not in {host["名称"], host["编号"]}:
                raise DshError("Laughter speaker must be the selected host name or identifier")
        elif row["说话者"]:
            raise DshError("Other sound speaker must be empty except for same-host laughter")
    shots = value["详细分镜"]["镜头列表"]
    timeline(shots, limit)
    playback = {key: [] for key in segments}
    for index, shot in enumerate(shots):
        window = interval(shot, limit)
        refs(shot["关联事件编号"], events, "镜头.关联事件编号")
        nonempty(shot["镜头作用"], "镜头作用")
        nonempty(shot["剧情与画面"]["详细画面描写"], "详细画面描写")
        nonempty(shot["台词与节奏"]["完整台词与声画说明"], "完整台词与声画说明")
        last_end = window[0]
        for phase in shot["剧情与画面"]["镜内阶段"]:
            start, end = interval(phase, limit, window)
            if start < last_end:
                raise DshError("Shot phases must be ordered without overlaps")
            last_end = end
        last_end = window[0]
        for reference in shot["台词与节奏"]["台词引用"]:
            key = reference["句段编号"]
            if key not in segments:
                raise DshError("Shot references a nonexistent speech segment")
            start, end = interval(reference, limit, window)
            interval(reference, limit, interval(segments[key], limit))
            if start < last_end:
                raise DshError("Shot speech references must follow playback order")
            last_end = end
            nonempty(reference["实际词段"], "实际词段")
            playback[key].append(reference)
        for field, known in (("字幕编号", subtitles), ("声音编号", sounds)):
            expected = [key for key, row in known.items() if row["开始秒"] < window[1] and row["结束秒"] > window[0]]
            ids = shot["台词与节奏"][field]
            refs(ids, known, field)
            if set(ids) != set(expected):
                raise DshError(field + " must cite exactly the items intersecting this shot")
        intent = shot["承接与拍摄意图"]
        if index == len(shots) - 1:
            if intent["下一镜接入状态"]:
                raise DshError("Final shot must not contain a next-shot state")
            nonempty(intent["结果窗口"], "末镜.结果窗口")
        elif intent["结果窗口"]:
            raise DshError("Only the final shot may contain 结果窗口")
    for key, row in segments.items():
        references = playback[key]
        if atoms(row["文本"]) != atoms(" ".join(reference["实际词段"] for reference in references)):
            raise DshError("Shot actual word fragments do not reconstruct the original speech segment")
        if any(right["开始秒"] < left["结束秒"] for left, right in zip(references, references[1:])):
            raise DshError("Speech fragments are replayed or overlap")
    if effective is not None:
        validate_writer_speech(effective, value)
        validate_locked_text(production, effective, base, speech)
        if spoken and language_tag(speech["语音语言"]) != language_tag(effective["语音语言"]):
            raise DshError("Speech language differs from locked production language")
        if effective["是否加字幕"] == "否" and subtitles:
            raise DshError("Subtitles were added while the subtitle switch is off")
        if effective["字幕形式"] == "逐字口播" and effective["是否加字幕"] == "是":
            if not spoken or atoms(" ".join(row["文本"] for row in subtitles.values())) != atoms(speech["口播全文"]):
                raise DshError("Verbatim subtitles differ from actual speech")
            if any(language_tag(row["语言"]) != language_tag(speech["语音语言"]) for row in subtitles.values()):
                raise DshError("Verbatim subtitle language differs from speech")
        switches = {"音乐": "是否加音乐", "环境底声": "是否加环境底声", "动作音": "是否加动作音", "独立笑声": "是否加独立笑声"}
        if any(effective[switches[row["类型"]]] == "否" for row in sounds.values()):
            raise DshError("An optional sound was added while its switch is off")
        if effective["剪辑方式"] == "一镜到底" and len(shots) != 1:
            raise DshError("一镜到底 must contain exactly one shot")
    return "completed"


def validate_step4(value, image_prompts_enabled=False, production=None, writer=None):
    if value.get("状态") == "不正常":
        check(value, {"状态": enum("不正常"), "阻断原因": [str]})
        reasons(value["阻断原因"], False, "阻断原因")
        return "blocked"
    check(value, {"详细分镜剧本": str, "创作资产补充建议": [("suggestion",)]})
    text = value["详细分镜剧本"]
    if (re.search(r"```|~~~|</?[A-Za-z][^>]*>", text) or
            any(line.strip().startswith("|") or re.match(r"^\s*\|?\s*:?-{3,}:?\s*\|", line) for line in text.splitlines())):
        raise DshError("Director Markdown must not contain fences, tables or HTML")
    headings = list(re.finditer(r"^### ([^\n]+)\s*$", text, re.MULTILINE))
    fixed = ["任务与全片风格", "商品与主播设定", "场景、摄影与声音"]
    names = [match.group(1).strip() for match in headings]
    if len(names) < 5 or names[:3] != fixed or names[-1] != "全片连续性与禁止事项":
        raise DshError("Director Markdown must contain the fixed level-three chapters in order")
    if text[:headings[0].start()].strip() or re.search(r"^#{1,2}\s|^#{4,}\s", text, re.MULTILINE):
        raise DshError("Director Markdown has content outside the fixed chapter structure")
    shots = []
    for index, heading in enumerate(headings):
        body = text[heading.end():headings[index + 1].start() if index + 1 < len(headings) else len(text)]
        nonempty(body, names[index])
        if 3 <= index < len(headings) - 1:
            match = re.fullmatch(r"镜头(\d{2,})\s*[｜|]\s*(\d+(?:\.\d+)?)\s*秒?\s*[–—−-]\s*(\d+(?:\.\d+)?)\s*秒?\s*[｜|]\s*(.+)", names[index])
            if not match:
                raise DshError("Director shot heading needs its number, actual times and purpose")
            shots.append({"镜号": int(match[1]), "开始秒": float(match[2]), "结束秒": float(match[3])})
            items = list(re.finditer(r"^(?:[-*+]|\d+[.)])\s+(?:\*\*)?(画面|台词|拍摄)(?:\*\*)?\s*[：:](?:\*\*)?\s*", body, re.MULTILINE))
            top_items = list(re.finditer(r"^(?:[-*+]|\d+[.)])\s+", body, re.MULTILINE))
            if [item[1] for item in items] != ["画面", "台词", "拍摄"] or len(top_items) != 3:
                raise DshError("Each director shot must contain exactly 画面, 台词 and 拍摄 top-level items")
            for position, item in enumerate(items):
                nonempty(body[item.end():items[position + 1].start() if position + 1 < len(items) else len(body)], item[1])
    timeline(shots, production["视频时长"] if production is not None else None)
    events = {row["事件编号"] for row in writer["剧情设计"]["连续事件"]} if writer is not None else None
    suggestions(value["创作资产补充建议"], events, image_prompts_enabled)
    if writer is not None:
        original = writer["创作资产补充建议"]
        adopted = value["创作资产补充建议"]
        preserved = ("排序序号", "补充编号", "类别", "关联事件编号")
        if len(original) != len(adopted) or any(any(before[key] != after[key] for key in preserved) for before, after in zip(original, adopted)):
            raise DshError("Director must preserve writer suggestion order, B identifiers, category and event links")
    return "completed"


def validate_stage_output(stage, value, image_prompts_enabled=False, production=None, product=None, writer=None):
    reject_null(value)
    if not isinstance(value, dict):
        raise DshError("Stage output must be one JSON object")
    if stage == "step0":
        return validate_step0(value)
    if stage == "step1":
        return validate_step1(value)
    if stage == "step2":
        return validate_step2(value, production, product)
    if stage == "step4":
        return validate_step4(value, image_prompts_enabled, production, writer)
    raise DshError("Unknown text stage: " + str(stage))
