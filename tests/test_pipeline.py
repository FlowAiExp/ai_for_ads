import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from dsh_web import DshError, DshWeb
from input_stage import validate_face_result, best_effort_faces
from video_stage import prepare_video, render_user_prompt, selected_creative_assets
from production import PRODUCTION_RULES, FIXED_FIELDS, LEGACY_LOCKED_FIELDS, LOCKED_FIELDS, DEFAULTS, effective_production, locked_production, normalize_production, validate_writer_speech, video_settings
from contracts import PRODUCT, WRITER, check
from run_pipeline import (latest_text, read_json, require_previous, save_json,
                          stage_input, strict_json, validate_output, wait_and_save,
                          load_stage_models, model_for_stage, require_available_models,
                          select_stage_model, load_case, prepare_workspace, write_run_index,
                          customer_sources, customer_brief, validate_customer_provenance, ensure_locked_snapshot,
                          input_fingerprint, image_prompt_setting, adopt_text,
                          review_input, wait_review, review_enabled, prompt_dir_for, resolve_prompt_set)


_previous_text_backend = None


def setUpModule():
    """These tests exercise the DSH session path; direct is the runtime default now."""
    global _previous_text_backend
    _previous_text_backend = os.environ.get("TEXT_BACKEND")
    os.environ["TEXT_BACKEND"] = "dsh"


def tearDownModule():
    if _previous_text_backend is None:
        os.environ.pop("TEXT_BACKEND", None)
    else:
        os.environ["TEXT_BACKEND"] = _previous_text_backend


def _empty_contract(schema):
    if isinstance(schema, dict):
        return {key: _empty_contract(value) for key, value in schema.items()}
    if isinstance(schema, list):
        return []
    if schema is str or schema[0] == "number":
        return ""
    if schema[0] == "enum":
        return "" if "" in schema[1:] else schema[1]
    if schema[0] == "changes":
        return {}
    return 1 if schema[0] == "positive" else 0


def production_fixture(**changes):
    return {"视频时长": 10, "画幅": "9:16", "清晰度": "720p", "是否生成音频": "是",
            "主播是否穿戴": "是", "语音语言": "英文", "主播是否口播": "是",
            "画风": "真人感", "全片听感": "现场听感", **changes}


def product_fixture():
    value = _empty_contract(PRODUCT)
    value["商品"].update({"名称": "棕色鞋", "领域": "鞋靴", "具体类别": "鞋",
                        "识别依据": "图片可见鞋面与鞋底", "详细描述": "棕色鞋面与鞋底相接。"})
    return value


def writer_fixture(production=None, duration=None, spoken=None):
    production = normalize_production(production or production_fixture(), rules="legacy-ten")
    duration = production["视频时长"] if duration is None else duration
    spoken = production["主播是否口播"] == "是" if spoken is None else spoken
    value = _empty_contract(WRITER)
    base = value["本片创作基础"]
    base["主播"].update({"是否启用": "是", "编号": "Z001", "名称": "鹿鹿", "选择来源": "默认",
                       "匹配依据": "同一声音身份与基础形象", "身份与表演资料": "保留已选身份", "声音资料与局限": "同主播声音参考"})
    base["基础穿搭"].update({"是否启用": "是", "编号": "C002", "名称": "日常套装", "归属主播编号": "Z001",
                         "选择来源": "默认", "匹配依据": "与商品颜色相容", "完整套装描述": "保留所选整套穿搭"})
    base["场地"].update({"编号": "P001", "名称": "明亮房间", "选择来源": "默认", "匹配依据": "具备展示区域",
                       "布局材质与陈设": "同一木质台面与空置活动区", "光源与活动区": "窗侧明亮区域"})
    base["最终造型"].update({"穿戴判断与展示关系": "从穿着目标鞋的状态开始", "完整造型": "已选套装与目标鞋"})
    value["剧情设计"].update({"实际剧情构想数量": 1, "表达主线": "观察棕色鞋的整体轮廓",
                           "共同展示任务": "呈现同一商品", "连续事件": [{"事件编号": "E01", "关联卖点编号": [],
                           "起态": "商品在明亮区域可见", "当下意图": "", "主动作与接触": "视线沿商品整体轮廓推进",
                           "商品读点": "棕色鞋面", "反应与触发": "", "完成态": "完整轮廓仍可辨认",
                           "观众新增理解": "", "推进关系": "观察持续至结束"}]})
    shot = _empty_contract(WRITER["详细分镜"]["镜头列表"][0])
    shot.update({"镜号": 1, "开始秒": 0, "结束秒": duration, "镜头作用": "观察商品整体", "关联事件编号": ["E01"]})
    shot["剧情与画面"]["详细画面描写"] = "同一棕色鞋在明亮区域，先读完整轮廓，再观察鞋面与鞋底关系，保持可见至片尾。"
    shot["台词与节奏"]["完整台词与声画说明"] = "鹿鹿在画面中亲口说英文，0.5至4秒只播放所列句段；无字幕和其他声音。" if spoken else "无台词；无字幕和其他声音。"
    shot["承接与拍摄意图"]["结果窗口"] = f"4至{duration}秒同一商品轮廓持续可见。"
    value["详细分镜"]["镜头列表"] = [shot]
    speech = value["口播字幕与配时"]
    speech["计划人声有声秒数"] = 3.5 if spoken else 0
    speech["配时评估"] = {"估时依据": "按文本与停连估时，尚无实际音轨，不冒称已试听",
                      "动作与辨认窗口": [{"重点": "保留商品轮廓观察", "开始秒": 4, "结束秒": duration}],
                      "时间压力": f"全片{duration}秒高密度目标{duration * 3}词，实际仅5词；只承接已有棕色外观信息，后段保留轮廓辨认，避免重复或新增无依据卖点。" if spoken else "无人声，不适用口播词数目标"}
    if spoken:
        text = "Look at the brown shoes."
        speech.update({"口播全文": text, "说话者": "鹿鹿", "语音语言": "英文", "英文词数": 5,
                       "口播句段": [{"句段编号": "D01", "文本": text, "开始秒": 0.5, "结束秒": 4,
                                  "关联事件编号": ["E01"], "声画方式": "出镜同步", "语气与停连": "邀请观察"}],
                       "人声有声窗口": [{"开始秒": 0.5, "结束秒": 4}]})
        shot["台词与节奏"]["台词引用"] = [{"句段编号": "D01", "实际词段": text, "开始秒": 0.5, "结束秒": 4}]
    return value


def set_writer_text(writer, text, count, language="英文"):
    speech = writer["口播字幕与配时"]
    speech.update({"口播全文": text, "英文词数": count, "语音语言": language})
    speech["口播句段"][0]["文本"] = text
    writer["详细分镜"]["镜头列表"][0]["台词与节奏"]["台词引用"][0]["实际词段"] = text


def director_fixture(writer=None, production=None, duration=None, suggestions=None):
    production = normalize_production(production or production_fixture(), rules="legacy-ten")
    duration = production["视频时长"] if duration is None else duration
    if suggestions is None and writer is not None:
        from copy import deepcopy
        suggestions = deepcopy(writer["创作资产补充建议"])
    text = ("### 任务与全片风格\n\n" + f"{duration}秒，9:16，720p，真人感，TikTok商品广告。\n\n"
            "### 商品与主播设定\n\n棕色鞋、鹿鹿与已选套装保持一致，从穿着目标鞋的状态开始。\n\n"
            "### 场景、摄影与声音\n\n同一明亮房间的活动区，窗侧受光；鹿鹿的同一现场听感。\n\n" +
            f"### 镜头01｜0–{duration}秒｜呈现商品整体轮廓\n\n"
            "- **画面**：同一棕色鞋位于活动区，先读完整轮廓，再沿鞋面关系观察；可见主体保持至片尾。\n\n"
            "- **台词**：鹿鹿在画面中亲口说英文，0.5–4秒：Look at the brown shoes. 句末自然收回，无字幕与其他声音。\n\n"
            "- **拍摄**：固定中景机位保持鞋面与鞋底关系清晰，侧面明亮受光和接触阴影随现有动作变化；片尾不追加对象。\n\n"
            "### 全片连续性与禁止事项\n\n保持同一人物、商品版本、场地与声音身份，不补造性能。")
    if production["主播是否口播"] == "否":
        text = text.replace("鹿鹿在画面中亲口说英文，0.5–4秒：Look at the brown shoes. 句末自然收回，无字幕与其他声音。", "无台词，无字幕与其他声音，全片无声音。")
    return {"详细分镜剧本": text, "创作资产补充建议": suggestions or []}


class PipelineTests(unittest.TestCase):
    def test_stage03_rejects_unlocked_snapshot_drift_before_prompt_submission(self):
        import contextlib
        import io
        import run_pipeline as pipeline
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stdout(io.StringIO()):
            root = Path(directory); run = root / 'runs/ads-0123456789abcdef'; run.mkdir(parents=True)
            production = production_fixture()
            save_json(run / 'input.json', {'制作参数': production})
            save_json(run / 'step0/result.json', {'客户信息整理': {key: [] for key in pipeline.CUSTOMER_SECTIONS}})
            save_json(run / 'step1/result.json', product_fixture())
            save_json(run / 'step2/result.json', writer_fixture())
            drifted = normalize_production(production); drifted['整体光影氛围'] = '未被02采用的夜景'
            save_json(run / 'step2/effective.json', drifted)
            state = {'run_id': run.name, 'session_id': 'session', 'sessions': {'step4': 'session'}, 'url': 'http://127.0.0.1:63646/',
                     'stage_models': pipeline.load_stage_models(Path(__file__).resolve().parents[1] / 'config/stage_models.json'),
                     'steps': {key: {'status': 'completed', 'attempt': key, 'result': f'{key}/result.json'} for key in ('step0', 'step1', 'step2')}}
            state['steps']['step2']['effective_production'] = 'step2/effective.json'
            save_json(run / 'state.json', state)
            calls = []
            class Client:
                base = state['url']
                def __init__(self, *args): pass
                def request(self, method, args):
                    calls.append(method)
                    if method == 'session/state': return {'running': False, 'cursor': 0}
                    raise AssertionError(method)
                def rpc(self, method, args, **kwargs):
                    calls.append(method)
                    if method == 'model': return {'selected': {k: v for k, v in args.items() if k != 'sessionId'}}
                    raise AssertionError(method)
            with patch.object(pipeline, 'ROOT', root), patch.object(pipeline, 'DshWeb', Client):
                with self.assertRaisesRegex(DshError, 'adopted writer adjustments'):
                    pipeline.main(['run', run.name, 'step4'])
            self.assertNotIn('stage', calls)
            self.assertNotIn('session/prompt', calls)
            self.assertNotIn('step4', read_json(run / 'state.json')['steps'])

    def test_normalization_fills_all_defaults_and_accepts_omitted_unlocked_changes(self):
        from copy import deepcopy
        original = production_fixture()
        snapshot = deepcopy(original)
        normalized = normalize_production(original)
        self.assertEqual(set(normalized), set(LOCKED_FIELDS) | set(FIXED_FIELDS) | set(DEFAULTS))
        self.assertEqual(normalized["整体光影氛围"], "阳光明媚、明亮通透")
        normalized["商品展示版本"].append("棕色")
        self.assertEqual(original, snapshot)
        self.assertEqual(normalize_production(original)["商品展示版本"], [])
        effective = effective_production(original, {"整体光影氛围": "阴天仍保证主体清楚", "说明语言": "英文", "是否加字幕": "是", "口播文本": ""})
        self.assertEqual(effective["说明语言"], "英文")
        self.assertEqual(effective["是否加字幕"], "是")
        self.assertEqual(original, snapshot)
        brief = {key: [] for key in ("图片文字", "商品资料", "创作要求", "客户表达重点", "创作参考", "疑点与冲突")}
        payload = stage_input("step2", {"制作参数": original}, {"step0": {"客户信息整理": brief}, "step1": product_fixture()})
        self.assertEqual(payload["制作参数"], normalize_production(original))
        # A customer may resolve an unlocked mode conflict in stage 02.
        conflicting = {**original, "声音模式": "全静音"}
        normalize_production(conflicting)
        writer = writer_fixture()
        writer["制作参数调整"] = {"声音模式": "正常"}
        self.assertEqual(validate_output("step2", writer, production=conflicting), "completed")

    def test_production_known_field_types_enums_and_locked_required_values(self):
        for changes in ({"声音模式": "随意"}, {"是否加字幕": True}, {"出镜范围": "背部"},
                        {"口播量": "很高"}, {"商品展示版本": "棕色"}, {"拍摄与声音限制": [None]},
                        {"说明语言": ""}, {"整体光影氛围": " "}, {"口播文本": None}, {"语言": "中文"}):
            with self.subTest(changes=changes), self.assertRaises(DshError):
                normalize_production({**production_fixture(), **changes})
        for key in LOCKED_FIELDS:
            if key == "主播是否出镜":
                continue
            original = production_fixture()
            del original[key]
            with self.subTest(key=key), self.assertRaises(DshError):
                normalize_production(original)
        for changes in ({"说明语言": 1}, {"声音模式": "随意"}, {"新字段": "值"}):
            with self.subTest(changes=changes), self.assertRaises(DshError):
                effective_production(production_fixture(), changes)

    def test_spoken_windows_allow_internal_pauses_but_not_false_zero(self):
        from copy import deepcopy
        writer = writer_fixture()
        speech = writer["口播字幕与配时"]
        speech["人声有声窗口"] = [{"开始秒": 0.5, "结束秒": 2}, {"开始秒": 2.2, "结束秒": 4}]
        speech["短停窗口"] = [{"开始秒": 2, "结束秒": 2.2, "作用": "句内自然停连"}]
        speech["计划人声有声秒数"] = 3.3
        self.assertEqual(validate_output("step2", writer, production=production_fixture()), "completed")
        for changes in ({"人声有声窗口": [], "计划人声有声秒数": 0},
                        {"人声有声窗口": [{"开始秒": 4.5, "结束秒": 6}], "计划人声有声秒数": 1.5},
                        {"短停窗口": [{"开始秒": 1, "结束秒": 1.2, "作用": "错误覆盖发声"}]}):
            bad = deepcopy(writer)
            bad["口播字幕与配时"].update(changes)
            with self.subTest(changes=changes), self.assertRaises(DshError):
                validate_output("step2", bad, production=production_fixture())
        speech.update({"人声有声窗口": [], "短停窗口": [], "计划人声有声秒数": ""})
        self.assertEqual(validate_output("step2", writer, production=production_fixture()), "completed")
        speech["配时评估"]["估时依据"] = ""
        with self.assertRaises(DshError):
            validate_output("step2", writer, production=production_fixture())

    def test_declared_language_count_and_shortfall_are_checked_without_translation(self):
        from copy import deepcopy
        for alias in ("英文", "英语", "English", "en", "en-US"):
            writer = writer_fixture()
            writer["口播字幕与配时"]["语音语言"] = alias
            self.assertEqual(validate_output("step2", writer, production=production_fixture()), "completed")
        for count in ("", 6, "5"):
            bad = writer_fixture()
            bad["口播字幕与配时"]["英文词数"] = count
            with self.subTest(count=count), self.assertRaises(DshError):
                validate_output("step2", bad, production=production_fixture())
        for pressure in ("", "无时间压力"):
            bad = writer_fixture()
            bad["口播字幕与配时"]["配时评估"]["时间压力"] = pressure
            with self.assertRaises(DshError):
                validate_output("step2", bad, production=production_fixture())
        for language, text in (("中文", "请看这双棕色鞋。"), ("法语", "Regardez ces chaussures marron.")):
            production = production_fixture(语音语言=language)
            writer = writer_fixture(production)
            set_writer_text(writer, text, "", language)
            self.assertEqual(validate_output("step2", writer, production=production), "completed")
            bad = deepcopy(writer)
            bad["口播字幕与配时"]["英文词数"] = 1
            with self.assertRaises(DshError):
                validate_output("step2", bad, production=production)
        production = production_fixture(是否加字幕="是", 字幕形式="逐字口播")
        writer = writer_fixture(production)
        writer["口播字幕与配时"]["字幕条目"] = [{"字幕编号": "T01", "文本": "Look at the brown shoes.",
            "语言": "英语", "开始秒": 0.5, "结束秒": 4, "关联句段编号": ["D01"]}]
        writer["详细分镜"]["镜头列表"][0]["台词与节奏"]["字幕编号"] = ["T01"]
        self.assertEqual(validate_output("step2", writer, production=production), "completed")

    def test_speech_identity_and_actual_customer_coverage_are_checked(self):
        from copy import deepcopy
        writer = writer_fixture()
        writer["口播字幕与配时"]["说话者"] = "Z001"
        self.assertEqual(validate_output("step2", writer, production=production_fixture()), "completed")
        writer["口播字幕与配时"]["说话者"] = "旁白"
        with self.assertRaises(DshError):
            validate_output("step2", writer, production=production_fixture())
        writer = writer_fixture()
        record = {"客户原意": "看清棕色", "来源": "客户表达重点", "候选卖点序号": "", "客户需求": "",
                  "承接状态": "覆盖", "关联卖点编号": [], "实现方式": "在整体镜内呈现", "覆盖位置": ["E01", "镜头01"],
                  "受限原因与已作调整": ""}
        writer["卖点与表达方式"]["客户重点承接"] = [record]
        self.assertEqual(validate_output("step2", writer), "completed")
        for changes in ({"覆盖位置": []}, {"实现方式": ""}, {"覆盖位置": ["E99"]},
                        {"承接状态": "部分覆盖", "受限原因与已作调整": ""}, {"承接状态": "未覆盖"}):
            bad = deepcopy(writer)
            bad["卖点与表达方式"]["客户重点承接"][0].update(changes)
            with self.subTest(changes=changes), self.assertRaises(DshError):
                validate_output("step2", bad)
        record.update({"承接状态": "未覆盖", "覆盖位置": [], "受限原因与已作调整": "现有依据不能支持该效果"})
        self.assertEqual(validate_output("step2", writer), "completed")

    def test_verbatim_fragments_preserve_words_and_partial_reference_permissions(self):
        production = production_fixture(台词逐字锁定="是", 口播文本="Look at the brown shoes.")
        writer = writer_fixture(production)
        self.assertEqual(validate_output("step2", writer, production=production), "completed")
        set_writer_text(writer, "Please look. Look at the brown shoes. Notice the shape.", 10)
        self.assertEqual(validate_output("step2", writer, production=production), "completed")
        for text in ("Look at the red shoes.", "Lookat the brown shoes.", "Look at the brown shoes!"):
            set_writer_text(writer, text, len(text.split()))
            with self.subTest(text=text), self.assertRaises(DshError):
                validate_output("step2", writer, production=production)
        partial = production_fixture(台词逐字锁定="是", 口播文本="Look at the brown shoes. Notice the curved seam.")
        writer = writer_fixture(partial)
        requirements = writer["本片创作基础"]["客户想法与要求"]
        requirements["固定内容"] = ["Look at the brown shoes."]
        self.assertEqual(validate_output("step2", writer, production=partial), "completed")
        set_writer_text(writer, "Look at the red shoes.", 5)
        with self.assertRaises(DshError):
            validate_output("step2", writer, production=partial)
        missing = production_fixture(台词逐字锁定="是", 口播文本="")
        writer = writer_fixture(missing)
        with self.assertRaises(DshError):
            validate_output("step2", writer, production=missing)
        writer["本片创作基础"]["客户想法与要求"]["固定内容"] = ["客户原句：Look at the brown shoes."]
        self.assertEqual(validate_output("step2", writer, production=missing), "completed")
        silent = production_fixture(主播是否口播="否", 是否生成音频="否", 台词逐字锁定="是")
        with self.assertRaises(DshError):
            validate_output("step2", writer_fixture(silent), production=silent)

    def test_product_evidence_enums_reject_empty_but_unknown_brand_is_preserved(self):
        from copy import deepcopy
        product = product_fixture()
        product["商品"]["可见事实"] = [{"属性": "颜色", "内容": "棕色", "判断置信度": "高"}]
        product["商品"]["资料声明"] = [{"声明内容": "棕色鞋", "原文": "Brown shoes", "读取置信度": "中"}]
        product["商品"]["使用场景"] = [{"场景": "日常穿搭", "依据类型": "资料声明", "依据与边界": "资料称"}]
        product["商品"]["候选卖点"] = [{"内容": "棕色轮廓便于搭配", "客户需求": "否", "依据类型": "可见特征",
                                    "依据说明": "可见棕色", "表达边界": "不保证普遍适配"}]
        self.assertEqual(validate_output("step1", product), "completed")
        for section, key in (("可见事实", "判断置信度"), ("资料声明", "读取置信度"),
                             ("使用场景", "依据类型"), ("候选卖点", "依据类型")):
            bad = deepcopy(product)
            bad["商品"][section][0][key] = ""
            with self.subTest(section=section), self.assertRaises(DshError):
                validate_output("step1", bad)
        self.assertEqual(product["商品"]["品牌"], {"名称": "", "信息依据": "", "读取置信度": ""})

    def test_complete_01_02_contracts_and_abnormal_envelopes(self):
        from copy import deepcopy
        product = product_fixture()
        writer = writer_fixture()
        self.assertEqual(validate_output("step1", product), "completed")
        self.assertEqual(validate_output("step2", writer, production=production_fixture(), product=product), "completed")
        for stage, original, section, key in (("step1", product, "商品", "品牌"), ("step2", writer, "编剧提醒", "时间与执行提醒")):
            malformed = deepcopy(original)
            del malformed[section][key]
            with self.assertRaises(DshError):
                validate_output(stage, malformed)
        abnormal = _empty_contract(WRITER)
        abnormal["状态"] = "不正常"
        abnormal["阻断原因"] = ["商品身份资料缺失，无法设计可执行镜头"]
        self.assertEqual(validate_output("step2", abnormal), "blocked")
        for stage, minimal in (("step1", {"状态": "不正常", "问题": ["缺资料"]}), ("step2", {"状态": "不正常", "阻断原因": ["缺资料"]})):
            with self.assertRaises(DshError):
                validate_output(stage, minimal)
        product["状态"] = "不正常"
        product["问题"] = ["存在无法辨别的商品版本"]
        product["资料概况"]["资料局限与冲突"] = product["问题"][:]
        self.assertEqual(validate_output("step1", product), "blocked")

    def test_deep_writer_cross_shot_words_references_and_times(self):
        from copy import deepcopy
        writer = writer_fixture()
        first = writer["详细分镜"]["镜头列表"][0]
        second = deepcopy(first)
        first["结束秒"] = 2
        first["承接与拍摄意图"]["下一镜接入状态"] = "继续同一商品观察"
        first["承接与拍摄意图"]["结果窗口"] = ""
        first["台词与节奏"]["台词引用"][0].update({"实际词段": "Look at", "结束秒": 2})
        second.update({"镜号": 2, "开始秒": 2})
        second["台词与节奏"]["台词引用"][0].update({"实际词段": "the brown shoes.", "开始秒": 2})
        writer["详细分镜"]["镜头列表"].append(second)
        self.assertEqual(validate_output("step2", writer, production=production_fixture(), product=product_fixture()), "completed")
        for kind in ("missing_id", "outside_segment", "outside_shot", "missing_words", "gap", "nested_type"):
            malformed = deepcopy(writer)
            shot = malformed["详细分镜"]["镜头列表"][1]
            reference = shot["台词与节奏"]["台词引用"][0]
            if kind == "missing_id":
                reference["句段编号"] = "D02"
            elif kind == "outside_segment":
                reference["结束秒"] = 4.1
            elif kind == "outside_shot":
                reference["开始秒"] = 1.9
            elif kind == "missing_words":
                reference["实际词段"] = "brown shoes."
            elif kind == "gap":
                shot["开始秒"] = 2.1
            else:
                shot["剧情与画面"]["镜内阶段"] = [{"开始秒": 2, "结束秒": "3", "状态与事件描述": "观察"}]
            with self.subTest(kind=kind), self.assertRaises(DshError):
                validate_output("step2", malformed, production=production_fixture())

    def test_numeric_unknowns_and_voice_window_union_follow_the_pe(self):
        from copy import deepcopy
        writer = writer_fixture()
        writer["口播字幕与配时"]["计划人声有声秒数"] = ""
        self.assertEqual(validate_output("step2", writer), "completed")
        bad = deepcopy(writer)
        bad["口播字幕与配时"]["计划人声有声秒数"] = 5
        with self.assertRaises(DshError):
            validate_output("step2", bad)
        bad = deepcopy(writer)
        bad["口播字幕与配时"]["英文词数"] = 6
        with self.assertRaises(DshError):
            validate_output("step2", bad)
        bad = deepcopy(writer)
        bad["编剧提醒"]["还需确认的事项"] = [""]
        with self.assertRaises(DshError):
            validate_output("step2", bad)

    def test_customer_candidate_markers_require_product_context(self):
        from copy import deepcopy
        product = product_fixture()
        product["商品"]["候选卖点"] = [{"内容": "棕色便于观察整体", "客户需求": "是", "依据类型": "可见特征",
                                         "依据说明": "可見棕色鞋面", "表达边界": "只作审美展示"}]
        writer = writer_fixture()
        writer["卖点与表达方式"]["客户重点承接"] = [{"客户原意": "观察颜色", "来源": "候选卖点", "候选卖点序号": 1,
                  "客户需求": "是", "承接状态": "覆盖", "关联卖点编号": [], "实现方式": "保持可见", "覆盖位置": ["E01"], "受限原因与已作调整": ""}]
        self.assertEqual(validate_output("step2", writer, product=product), "completed")
        bad = deepcopy(writer)
        bad["卖点与表达方式"]["客户重点承接"][0]["客户需求"] = "否"
        self.assertEqual(validate_output("step2", bad), "completed")
        with self.assertRaises(DshError):
            validate_output("step2", bad, product=product)
        bad = deepcopy(writer)
        bad["卖点与表达方式"]["客户重点承接"] = []
        with self.assertRaises(DshError):
            validate_output("step2", bad, product=product)

    def test_sound_and_subtitle_switches_allow_empty_content_but_reject_added_content(self):
        writer = writer_fixture()
        production = production_fixture(是否加音乐="是", 是否加字幕="是")
        self.assertEqual(validate_output("step2", writer, production=production), "completed")
        writer["口播字幕与配时"]["字幕条目"] = [{"字幕编号": "T01", "文本": "Brown", "语言": "英文", "开始秒": 2, "结束秒": 3, "关联句段编号": []}]
        writer["详细分镜"]["镜头列表"][0]["台词与节奏"]["字幕编号"] = ["T01"]
        with self.assertRaises(DshError):
            validate_output("step2", writer, production=production_fixture())
        self.assertEqual(validate_output("step2", writer, production=production), "completed")
        with self.assertRaises(DshError):
            validate_output("step2", writer, production={**production, "字幕形式": "逐字口播"})
        silent = production_fixture(是否生成音频="否", 主播是否口播="否", 主播是否穿戴="否", 主播是否出镜="否")
        silent_writer = writer_fixture(silent)
        silent_writer["本片创作基础"]["主播"] = {key: "否" if key == "是否启用" else "" for key in silent_writer["本片创作基础"]["主播"]}
        silent_writer["本片创作基础"]["基础穿搭"] = {key: "否" if key == "是否启用" else "" for key in silent_writer["本片创作基础"]["基础穿搭"]}
        with self.assertRaises(DshError):
            validate_output("step2", silent_writer, production=silent)

    def test_writer_prompt_connects_behavior_speech_and_cuts(self):
        prompt = (Path(__file__).resolve().parents[1] / "prompts/anchor/vip/v20261201/step2_编剧.md").read_text(encoding="utf-8")
        behavior = prompt.split("### Step 3：", 1)[1].split("### Step 4：", 1)[0]
        speech = prompt.split("### Step 4：", 1)[1].split("### Step 5：", 1)[0]
        cuts = prompt.split("### Step 5：", 1)[1].split("### Step 6：", 1)[0]
        self.assertIn("先连起从开场到结束的行为，再决定怎样分镜", behavior)
        self.assertIn("不强行连成一次动作", behavior)
        self.assertIn("不默认说完才动，也不默认动作结束才开口", speech)
        self.assertIn("确需专注、受力或换气时再安排短停", speech)
        self.assertIn("脸部是否入画只决定对应词段的声画标注，不是动作或停口的理由", speech)
        self.assertIn("在可见性变化处拆分句段", speech)
        self.assertIn("先分清连续动作与有意跳切、并列展示或时间转换", cuts)
        self.assertIn("跨镜台词只播放一次", cuts)
        self.assertIn("动作和台词也不必同时结束", cuts)
        self.assertIn("不因换景别就认定动作自然接上", cuts)
        self.assertIn("不强行补全中间动作", cuts)
        self.assertIn("嘴接当前词段，动作接当前阶段", cuts)
        self.assertIn("不重新起句或摆回起始姿势", cuts)
        self.assertIn("实际停口才收口，不因切镜停口", cuts)

    def test_director_prompt_connects_shots_without_rewriting_core_events(self):
        prompt = (Path(__file__).resolve().parents[1] / "prompts/anchor/vip/v20261201/step4_导演.md").read_text(encoding="utf-8")
        actions = prompt.split("### Step 2：", 1)[1].split("### Step 3：", 1)[0]
        camera = prompt.split("### Step 3：", 1)[1].split("### Step 4：", 1)[0]
        review = prompt.split("### Step 6：", 1)[1].split("## 五、输出要求", 1)[0]
        self.assertLess(actions.index("先接住前镜"), actions.index("本镜要让观众看懂什么"))
        self.assertIn("动作和讲话可以跨镜继续", actions)
        self.assertIn("有意跳切、并列展示或时间转换则按已定前后状态展开，不强补过渡", actions)
        self.assertIn("先分清连续动作与有意跳切、并列展示或时间转换", camera)
        self.assertIn("取景或观察方向变化不等于人物转身", camera)
        self.assertIn("在授权范围内调整辅助动作、构图或切点", camera)
        self.assertIn("编剧自定的省略不是固定要求", camera)
        self.assertIn("核心事件、必要操作和客户固定要求仍须保留", camera)
        self.assertIn("有意跳切、并列展示或时间转换保留其表达目的，不强行补成连续动作", camera)
        self.assertLess(review.index("连着读相邻镜头的交接"), review.index("再回到本镜目的"))
        self.assertIn("修正时同步前后镜与词段", review)

    def test_director_prompt_preserves_mid_sentence_speech_across_cuts(self):
        prompt = (Path(__file__).resolve().parents[1] / "prompts/anchor/vip/v20261201/step4_导演.md").read_text(encoding="utf-8")
        speech = prompt.split("### Step 4：", 1)[1].split("### Step 5：", 1)[0]
        review = prompt.split("### Step 6：", 1)[1].split("## 五、输出要求", 1)[0]
        output = prompt.split("### 3. 每镜三项的细度", 1)[1].split("### 4. 资产建议字段", 1)[0]
        self.assertIn("嘴接当前词段，动作接当前阶段", speech)
        self.assertIn("不重新起句或摆回起始姿势", speech)
        self.assertIn("不因此打断转身、走动或收手", speech)
        for section in (speech, review, output):
            with self.subTest(section=section[:80]):
                self.assertIn("本镜实际发生的起句、续说或停口", section)
        self.assertIn("跨镜续说不补起句或收口", speech)
        self.assertIn("不把续说改成重新开口", review)
        self.assertIn("跨镜续说直接接当前词段，不补起句或收口", output)
        for obsolete in ("已写起句、讲话中与停口", "缺起句、讲话中或停口", "每段可见的起句开口"):
            self.assertNotIn(obsolete, prompt)

    def test_director_prompt_selects_needed_actions_before_detail(self):
        prompt = (Path(__file__).resolve().parents[1] / "prompts/anchor/vip/v20261201/step4_导演.md").read_text(encoding="utf-8")
        actions = prompt.split("### Step 2：", 1)[1].split("### Step 3：", 1)[0]
        self.assertLess(actions.index("本镜要让观众看懂什么"), actions.index("确定动作后"))
        self.assertIn("保留编剧已定的核心动作、必要操作和互动强度", actions)
        self.assertIn("接触本身就是展示重点时，仍须完整呈现", actions)
        self.assertIn("不能因难拍就删掉必要动作", actions)
        self.assertIn("也不把所有镜头改成静止陈列", actions)
        self.assertIn("先调整允许的取景范围", actions)

    def test_director_prompt_reconciles_frame_descriptions_before_delivery(self):
        prompt = (Path(__file__).resolve().parents[1] / "prompts/anchor/vip/v20261201/step4_导演.md").read_text(encoding="utf-8")
        camera = prompt.split("### Step 3：", 1)[1].split("### Step 4：", 1)[0]
        review = prompt.split("### Step 6：", 1)[1].split("## 五、输出要求", 1)[0]
        self.assertIn("完整可见、只露一部分或不入画", camera)
        self.assertIn("不能一处写上衣不入画，另一处又写露出一线", camera)
        self.assertIn("删去没有作用的手势和重复接触", review)
        self.assertIn("三项和连续性说明须说同一件事", review)
        self.assertIn("改正原句并同步相关段落", review)
        self.assertIn("不在末尾再加一条相反的禁令", review)

    def test_director_abnormal_mutual_exclusion_markdown_structure_and_asset_adoption(self):
        from copy import deepcopy
        writer = writer_fixture()
        suggestion = {"排序序号": 1, "补充编号": "B01", "类别": "关键组合状态", "名称": "商品组合参考",
                      "必要性与现有缺口": "缺同一组合状态的参考", "内容要求": "一份明确关系参考", "沿用依据与限制": "保持商品版本", "关联事件编号": ["E01"]}
        writer["创作资产补充建议"] = [suggestion]
        director = director_fixture(writer)
        self.assertEqual(validate_output("step4", director, production=production_fixture(), writer=writer), "completed")
        for changes in ({"状态": "不正常", "阻断原因": ["缺稿"]}, {"状态": "正常"}):
            with self.assertRaises(DshError):
                validate_output("step4", {**director, **changes})
        for changed in ([], [{**suggestion, "补充编号": "B02"}], [{**suggestion, "类别": "道具"}], [{**suggestion, "关联事件编号": []}]):
            with self.subTest(changed=changed), self.assertRaises(DshError):
                validate_output("step4", {**director, "创作资产补充建议": changed}, writer=writer)
        for malformed in ("正文", director["详细分镜剧本"].replace("### 商品与主播设定", "## 商品与主播设定"),
                          director["详细分镜剧本"].replace("- **拍摄**：", "- **其他**："),
                          director["详细分镜剧本"] + "\n```\n", director["详细分镜剧本"] + "\n<table></table>",
                          director["详细分镜剧本"] + "\n| A | B |", director["详细分镜剧本"].replace("0–10秒", "1–10秒")):
            with self.subTest(malformed=malformed[:50]), self.assertRaises(DshError):
                validate_output("step4", {**director, "详细分镜剧本": malformed})
        expanded = deepcopy(director)
        expanded["创作资产补充建议"][0].update({"生图提示词": "保留同一商品关系的图片", "可用参考资产": [{"资产标识": "product-01", "来源": "商品图", "资源位置": "inputs/product.png",
                           "媒体类型": "图片", "参考用途": "关系参考", "保持内容": ["商品颜色"], "使用限制": "未核验", "核验状态": "未绑定"}]})
        self.assertEqual(validate_output("step4", expanded, True, writer=writer), "completed")
        del expanded["创作资产补充建议"][0]["可用参考资产"][0]["核验状态"]
        with self.assertRaises(DshError):
            validate_output("step4", expanded, True, writer=writer)

    def test_prompt_sets_resolve_independently_with_the_same_chain(self):
        """Two selectable prompt sets; lean starts as a copy of vip until its PE diverges."""
        import run_pipeline as pipeline
        chains = {}
        for name in ("vip_20261201", "lean_20261201"):
            with self.subTest(prompt_set=name):
                directory = pipeline.resolve_prompt_set(name)
                chains[name] = pipeline.load_chain(directory, name)
                for stage_name in pipeline.CHAIN_STAGES:
                    filename = pipeline.PE_NAMES[stage_name]
                    self.assertTrue((directory / filename).is_file(), filename)
                self.assertTrue((directory / "step3_一次审修.md").is_file())
        self.assertEqual(chains["vip_20261201"], chains["lean_20261201"])
        self.assertEqual(chains["lean_20261201"]["stages"], ["step0", "step1", "step2", "step4"])
        self.assertEqual(chains["lean_20261201"]["review"], ["step2"])

    def test_a_chain_can_drop_a_stage_and_its_upstream_is_omitted(self):
        """The mechanism is ready for a lean chain; today both sets still declare the full one."""
        import run_pipeline as pipeline
        project = Path(__file__).resolve().parents[1]
        lean_state = {"stage_chain": {"stages": ["step0", "step2", "step4"], "review": []}, "steps": {}}
        with self.assertRaises(DshError) as caught:
            pipeline.require_previous(lean_state, "step1")
        self.assertIn("not part of prompt set", str(caught.exception))
        self.assertEqual(pipeline.stage_chain(lean_state), ["step0", "step2", "step4"])
        done = {"stage_chain": {"stages": ["step0", "step2", "step4"], "review": []},
                "steps": {stage: {"status": "completed"} for stage in ("step0", "step2", "step4")}}
        pipeline.require_previous(done, "step_final")
        original = read_json(project / "cases/cushion-1/input.json")
        brief = {"商品操作流程": []}
        writer_input = pipeline.stage_input("step2", original, {"step0": brief})
        self.assertNotIn("商品理解", writer_input)
        self.assertEqual(writer_input["客户信息整理"], brief)
        director_input = pipeline.stage_input("step4", original, {"step0": brief, "step2": {"剧情设计": []}})
        self.assertNotIn("商品理解", director_input)

    def test_legacy_state_without_a_recorded_chain_keeps_the_full_order(self):
        import run_pipeline as pipeline
        state = {"steps": {"step0": {"status": "completed"}, "step1": {"status": "completed"},
                           "step2": {"status": "completed", "review": {"status": "completed"}},
                           "step4": {"status": "completed"}}}
        self.assertEqual(pipeline.stage_chain(state), ["step0", "step1", "step2", "step4"])
        pipeline.require_previous(state, "step_final")

    def test_init_rejects_media_the_running_server_cannot_resolve(self):
        """Stage 04 resolves media from the installed skills, not the repository copy."""
        import run_pipeline as pipeline
        selection = {"主播": "Z001", "穿搭": "C002", "场地": "P002", "出镜": "是"}
        effective = {"主播是否出镜": "是", "主播是否口播": "否"}
        missing = {"skillAssets": {"ecommerce-hosts": ["Z001-C002-original-image"],
                                  "ecommerce-locations": ["P001-room-image"]}}
        with self.assertRaises(DshError) as caught:
            pipeline.require_installed_assets(missing, selection, effective)
        self.assertIn("P002-room-image", str(caught.exception))
        complete = {"skillAssets": {"ecommerce-hosts": ["Z001-C002-original-image"],
                                    "ecommerce-locations": ["P001-room-image", "P002-room-image"]}}
        pipeline.require_installed_assets(complete, selection, effective)
        # Older plugin reports no asset list; stage 04 keeps its own check.
        pipeline.require_installed_assets({"version": "0.4.3"}, selection, effective)
        # Voice is only required when the host actually speaks.
        spoken = {"skillAssets": {"ecommerce-hosts": ["Z001-C002-original-image"],
                                  "ecommerce-locations": ["P002-room-image"]}}
        pipeline.require_installed_assets(spoken, selection, {"主播是否出镜": "是", "主播是否口播": "否"})
        with self.assertRaises(DshError):
            pipeline.require_installed_assets(spoken, selection, {"主播是否出镜": "是", "主播是否口播": "是"})

    def test_case_initialization_sends_only_run_workspace_and_does_not_infer(self):
        import run_pipeline as pipeline
        import contextlib
        import io
        import shutil
        project = Path(__file__).resolve().parents[1]
        calls = []
        class Client:
            base = "http://127.0.0.1:63646/"
            def __init__(self, *args):
                pass
            def rpc(self, method, args, **kwargs):
                calls.append(method)
                if method == "session/modelCatalog":
                    schedule = load_stage_models(project / "config/stage_models.json")
                    return {"groups": [{"id": "volcengine-ark", "models": [{"id": x["model"]} for x in schedule.values()]}]}
                if method == "health":
                    return {"version": "test"}
                if method == "video/health":
                    return {"version": "test", "matchingReferences": True,
                            "skillAssets": {"ecommerce-hosts": ["Z001-C002-look-image", "Z001-voice-audio"],
                                            "ecommerce-locations": ["P001-room-image", "P002-room-image"]}}
                if method == "model":
                    return {"selected": {k: v for k, v in args.items() if k != "sessionId"}}
                raise AssertionError(method)
            def request(self, method, request):
                calls.append(method)
                if method == "session/create":
                    self_outer.assertEqual(request["sessionId"], Path(request["cwd"]).parent.name + "-step0")
                    self_outer.assertEqual(Path(request["cwd"]).name, "workspace")
                    return {"sessionId": request["sessionId"]}
                if method == "skills/list":
                    return {"skills": [{"name": x} for x in pipeline.SKILLS]}
                raise AssertionError(method)
        self_outer = self
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            (base / "config").mkdir()
            shutil.copyfile(project / "config/stage_models.json", base / "config/stage_models.json")
            shutil.copyfile(project / "config/video_stage.json", base / "config/video_stage.json")
            (base / "config/yy").mkdir()
            shutil.copyfile(project / "config/yy/models.json", base / "config/yy/models.json")
            case = base / "cases/example"
            case.mkdir(parents=True)
            save_json(case / "input.json", {"制作参数": {"视频时长": 15, "画幅": "9:16", "清晰度": "720p", "是否生成音频": "是", "主播是否穿戴": "是", "语音语言": "英文", "主播是否口播": "是", "画风": "真人感", "全片听感": "现场听感"}, "创作要求": "", "商品详情": "", "补充文件": []})
            (case / "product.png").write_bytes(b"snapshot-reference")
            save_json(case / "case.json", {"input": "input.json", "images": ["product.png"]})
            with patch.object(pipeline, "ROOT", base), patch.object(pipeline, "DshWeb", Client), contextlib.redirect_stdout(io.StringIO()):
                pipeline.main(["init", "--case", str(case / "case.json")])
            run = next((base / "runs").iterdir())
            state = read_json(run / "state.json")
            self.assertEqual(Path(state["server_cwd"]), (run / "workspace").resolve())
            self.assertEqual((run / state["images"][0]).read_bytes(), b"snapshot-reference")
            self.assertTrue((run / "README.md").is_file())
            self.assertTrue((run / "workspace/.tmp").is_dir())
            self.assertEqual(state["video_settings"], {"duration": 15, "ratio": "9:16", "resolution": "720p", "generate_audio": True})
            self.assertEqual(state["locked_production"], locked_production(read_json(run / "input.json")["制作参数"]))
            self.assertEqual(state["input_sha256"], input_fingerprint(read_json(run / "input.json")))
            import hashlib
            self.assertEqual(state["product_images"], [{"index": 1, "file": state["images"][0],
                             "sha256": hashlib.sha256(b"snapshot-reference").hexdigest()}])
            self.assertNotIn("视频用途", read_json(run / "input.json")["制作参数"])
            self.assertFalse((base / ".tmp").exists())
            self.assertNotIn("session/prompt", calls)

    def test_initialization_rejects_unlocked_invalid_input_before_server_calls(self):
        import run_pipeline as pipeline
        calls = []
        class Client:
            base = "http://127.0.0.1:63646/"
            def __init__(self, *args):
                pass
            def rpc(self, *args, **kwargs):
                calls.append(args)
                raise AssertionError("Invalid production must fail before contacting a service")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            save_json(root / "input.json", {"制作参数": production_fixture(声音模式="非法模式")})
            image = root / "product.png"
            image.write_bytes(b"image")
            with patch.object(pipeline, "DshWeb", Client), self.assertRaises(DshError):
                pipeline.main(["init", "--input", str(root / "input.json"), "--image", str(image)])
        self.assertEqual(calls, [])

    def test_invalid_contract_preserves_original_reply_on_collection(self):
        malformed = {**director_fixture(), "状态": "不正常", "阻断原因": ["缺编剧稿"]}
        text = json.dumps(malformed, ensure_ascii=False)
        class Client:
            def request(self, method, request, **kwargs):
                return {"reason": "idle", "output": {"records": [{"event": {"data": {"content": [{"type": "text", "text": text}]}}}]}}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            attempt = root / "attempts/step4"
            attempt.mkdir(parents=True)
            state = {"session_id": "same-session", "steps": {"step4": {"attempt": "attempts/step4", "after_seq": 1, "status": "submitted"}}}
            with patch("run_pipeline.get_history", return_value=[{"type": "turn/end", "data": {"reason": {"kind": "completed"}}}]):
                wait_and_save(Client(), root, state, "step4", 1)
            self.assertEqual((attempt / "raw.txt").read_text(), text)
            self.assertEqual(read_json(root / "state.json")["steps"]["step4"]["status"], "completed")
            self.assertEqual((attempt / "director.md").read_text(), malformed["详细分镜剧本"])

    def test_writer_collection_validates_context_and_saves_complete_effective_parameters(self):
        writer = writer_fixture()
        writer["制作参数调整"] = {"说明语言": "英文", "是否加字幕": "是"}
        text = json.dumps(writer, ensure_ascii=False)
        class Client:
            def request(self, method, request, **kwargs):
                return {"reason": "idle", "output": {"records": [{"event": {"data": {"content": [{"type": "text", "text": text}]}}}]}}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "attempts/step2").mkdir(parents=True)
            original = {"制作参数": production_fixture(), "创作要求": "说明用英文"}
            save_json(root / "input.json", original)
            brief = {key: [] for key in ("图片文字", "商品资料", "创作要求", "客户表达重点", "创作参考", "疑点与冲突", "搭配要求", "搭配图片文字")}
            save_json(root / "attempts/step0/result.json", {"客户信息整理": brief})
            save_json(root / "attempts/step1/result.json", product_fixture())
            state = {"session_id": "same-session", "video_settings": video_settings(original["制作参数"]), "steps": {
                     "step0": {"result": "attempts/step0/result.json"}, "step1": {"result": "attempts/step1/result.json"},
                     "step2": {"attempt": "attempts/step2", "after_seq": 1, "status": "submitted"}}}
            with patch("run_pipeline.get_history", return_value=[{"type": "turn/end", "data": {"reason": {"kind": "completed"}}}]), patch("builtins.print"):
                wait_and_save(Client(), root, state, "step2", 1)
            adopted = read_json(root / state["steps"]["step2"]["effective_production"])
            self.assertEqual(set(adopted), set(DEFAULTS) | set(LEGACY_LOCKED_FIELDS))
            self.assertEqual(adopted["说明语言"], "英文")
            self.assertEqual(adopted["是否加字幕"], "是")
            self.assertEqual(read_json(root / "input.json"), original)
            self.assertEqual(state["steps"]["step2"]["status"], "completed")

    def test_new_runs_isolate_scratch_and_require_explicit_remote_workspace(self):
        with tempfile.TemporaryDirectory() as directory:
            run = Path(directory) / "run"
            run.mkdir()
            selected = prepare_workspace(run, "http://127.0.0.1:63646/")
            self.assertEqual(Path(selected), (run / "workspace").resolve())
            self.assertTrue((run / "workspace/.tmp").is_dir())
            other = Path(directory) / "remote"
            other.mkdir()
            with self.assertRaises(DshError):
                prepare_workspace(other, "https://remote.example/")

    def test_case_paths_cannot_escape_case_and_snapshots_use_original_files(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            case = base / "case"
            case.mkdir()
            (case / "input.json").write_text('{}')
            (case / "image.png").write_bytes(b"reference")
            save_json(case / "case.json", {"input": "input.json", "images": ["image.png"]})
            source, images = load_case(case / "case.json")
            self.assertEqual(source, (case / "input.json").resolve())
            self.assertEqual(images, [(case / "image.png").resolve()])
            (base / "outside.png").write_bytes(b"outside")
            save_json(case / "case.json", {"input": "input.json", "images": ["../outside.png"]})
            with self.assertRaises(DshError):
                load_case(case / "case.json")

    def test_stage_switch_changes_model_and_effort_but_preserves_session(self):
        schedule = load_stage_models(Path(__file__).resolve().parents[1] / "config" / "stage_models.json")
        state = {"session_id": "same-session", "stage_models": schedule}
        calls = []
        class Client:
            def rpc(self, method, args, **kwargs):
                calls.append((method, args, kwargs))
                return {"selected": {key: value for key, value in args.items() if key != "sessionId"}}
        for stage in ["step0", "step1", "step2", "step4"]:
            select_stage_model(Client(), state, stage)
        self.assertEqual([args["sessionId"] for _, args, _ in calls], ["same-session"] * 4)
        self.assertEqual([args["reasoningEffort"] for _, args, _ in calls], ["high", "medium", "high", "high"])
        self.assertEqual(calls[1][1]["model"], "doubao-seed-2-1-pro-260915")
        self.assertEqual(calls[0][1]["model"], calls[2][1]["model"])

    def test_stage00_requires_complete_ordered_face_mapping(self):
        validate_face_result({"images": [{"index": 1, "faces": [[100, 100, 400, 500]]},
                                         {"index": 2, "faces": []}]}, 2)
        with self.assertRaises(DshError):
            validate_face_result({"images": [{"index": 2, "faces": []}]}, 2)
        with self.assertRaises(DshError):
            validate_face_result({"images": [{"index": 1, "faces": [[400, 100, 100, 500]]}]}, 1)

    def test_video_assets_follow_writer_selection(self):
        host = {"assets": {"Z001-C001-original-image": {"kind": "lineart"},
                           "Z001-C002-original-image": {"kind": "masked_photo"}, "Z001-voice-audio": {}}}
        location = {"assets": {"P001-room-image": {}}}
        writer = {"本片创作基础": {"主播": {"编号": "Z001", "是否启用": "是"},
                                   "基础穿搭": {"编号": "C001", "归属主播编号": "Z001", "是否启用": "是"},
                                   "场地": {"编号": "P001"}},
                  "口播字幕与配时": {"口播全文": "Hello"}}
        self.assertEqual([x["assetId"] for x in selected_creative_assets(host, location, {"主播是否口播": "是"}, {"主播": "Z001", "穿搭": "C001", "场地": "P001", "出镜": "是"})],
                         ["Z001-C001-original-image", "P001-room-image", "Z001-voice-audio"])
        writer["本片创作基础"]["基础穿搭"]["编号"] = "C002"
        self.assertEqual([x["assetId"] for x in selected_creative_assets(host, location, {"主播是否口播": "是"}, {"主播": "Z001", "穿搭": "C002", "场地": "P001", "出镜": "是"})],
                         ["Z001-C002-original-image", "P001-room-image", "Z001-voice-audio"])
        writer["本片创作基础"]["基础穿搭"]["归属主播编号"] = "Z002"
        with self.assertRaises(DshError):
            selected_creative_assets(host, location, {"主播是否口播": "是"}, {"主播": "", "穿搭": "C002", "场地": "P001", "出镜": "是"})

    def test_audio_business_switch_is_strict_and_maps_to_api_bool(self):
        production = production_fixture(主播是否口播="否")
        self.assertTrue(video_settings(production)["generate_audio"])
        self.assertNotIn("是否生成音频", locked_production(production))
        self.assertEqual(stage_input("step0", {"制作参数": production}, {})["制作参数"]["是否生成音频"], "是")
        with self.assertRaises(DshError):
            normalize_production({**production, "是否生成音频": "否"})
        for invalid in (True, False, 0, 1, None, "", "true", "false", " 是", "否 ", "自动", [], {}):
            with self.subTest(invalid=invalid):
                with self.assertRaises(DshError):
                    video_settings({**production, "是否生成音频": invalid})
                with self.assertRaises(DshError):
                    normalize_production({**production, "是否生成音频": invalid})
        self.assertTrue(video_settings({key: value for key, value in production.items()
                                       if key != "是否生成音频"})["generate_audio"])

    def test_locked_video_settings_and_effective_production(self):
        original = {"视频时长": 15, "画幅": "9:16", "清晰度": "720p", "是否生成音频": "是", "主播是否穿戴": "是", "语音语言": "英文", "主播是否口播": "是", "画风": "真人感", "全片听感": "现场听感", "说明语言": "英文"}
        self.assertIs(video_settings(original)["generate_audio"], True)
        effective = effective_production(original, {"说明语言": "中文"})
        self.assertEqual(effective["说明语言"], "中文")
        self.assertEqual(original["说明语言"], "英文")
        ensure_locked_snapshot({"production_rules": PRODUCTION_RULES, "locked_production": locked_production(original)}, {"制作参数": original})
        with self.assertRaises(DshError):
            ensure_locked_snapshot({"production_rules": PRODUCTION_RULES, "locked_production": locked_production(original)},
                                   {"制作参数": {**original, "语音语言": "中文"}})
        snapshot = {"制作参数": original, "创作要求": "先整体后细节"}
        ensure_locked_snapshot({"input_sha256": input_fingerprint(snapshot)}, snapshot)
        with self.assertRaises(DshError):
            ensure_locked_snapshot({"input_sha256": input_fingerprint(snapshot)},
                                   {**snapshot, "创作要求": "改为先细节后整体"})
        for changes in ({key: "changed"} for key in LOCKED_FIELDS):
            with self.assertRaises(DshError):
                effective_production(original, changes)
        for changes in ({"新字段": "值"}, {"说明语言": 1}):
            with self.assertRaises(DshError):
                effective_production(original, changes)
        for broken in ({**original, "画幅": []}, {**original, "清晰度": []}, {**original, "视频时长": True}):
            with self.assertRaises(DshError):
                video_settings(broken)
        for broken in ({**original, "主播是否穿戴": []}, {**original, "主播是否口播": []},
                       {**original, "全片听感": []}):
            with self.assertRaises(DshError):
                normalize_production(broken)
        with self.assertRaisesRegex(DshError, "固定为是"):
            locked_production({**original, "是否生成音频": "否"})
        validate_writer_speech(original, {"口播字幕与配时": {"口播全文": "Look at the shoes."}})
        with self.assertRaises(DshError):
            validate_writer_speech(original, {"口播字幕与配时": {"口播全文": ""}})
        with self.assertRaises(DshError):
            validate_writer_speech({**original, "主播是否口播": "否"},
                                   {"口播字幕与配时": {"口播全文": "Look at the shoes."}})
        with self.assertRaises(DshError):
            validate_writer_speech({**original, "声音模式": "全静音"},
                                   {"口播字幕与配时": {"口播全文": "Look at the shoes."}})
        silent = {**original, "主播是否口播": "否", "是否生成音频": "否"}
        validate_writer_speech(silent, {"口播字幕与配时": {"口播全文": "", "其他声音": []}})
        with self.assertRaises(DshError):
            validate_writer_speech(silent,
                                   {"口播字幕与配时": {"口播全文": "", "其他声音": [{"类型": "动作音"}]}})

    def test_00_conflict_and_stage_handoff(self):
        production = {"视频时长": 10, "画幅": "9:16", "清晰度": "720p", "是否生成音频": "是", "主播是否穿戴": "是", "语音语言": "英文", "主播是否口播": "是", "画风": "真人感", "全片听感": "现场听感", "说明语言": "英文"}
        original = {"创作要求": "15秒，但参考脚本只借节奏", "商品详情": "深棕色鞋面", "补充文件": [{"来源": "说明书", "文本": "牛皮鞋面"}], "制作参数": production}
        brief = {"图片文字": [{"index": 1, "文本": "深棕色", "读取置信度": "高"}], "搭配图片文字": [], "搭配要求": [],
                 "商品资料": [{"内容": "牛皮鞋面", "来源": "补充文件:说明书"}], "商品操作流程": [],
                 "创作要求": [{"内容": "做15秒视频", "来源": "创作要求"}],
                 "客户表达重点": [],
                 "创作参考": [{"来源": "创作要求", "原文": "先看整体再看细节", "借鉴范围": "只借节奏", "固定内容": []}],
                 "疑点与冲突": []}
        self.assertEqual(stage_input("step0", original, {})["制作参数"], {**locked_production(production), **FIXED_FIELDS})
        self.assertEqual(validate_output("step0", {"状态": "不正常", "问题": ["已选10秒，客户要求15秒"], "images": [], "matching_images": [], "客户信息整理": brief}), "blocked")
        self.assertEqual(validate_output("step0", {"状态": "正常", "问题": [], "images": [{"index": 1, "faces": []}], "matching_images": [], "客户信息整理": brief}), "completed")
        with self.assertRaises(DshError):
            validate_output("step0", {"状态": "不正常", "问题": [], "images": [], "matching_images": [], "客户信息整理": brief})
        results = {"step0": {"客户信息整理": brief}, "step1": {"商品": "资料"}, "step2": {"编剧": "正文"}, "有效制作参数": effective_production(production, {"说明语言": "中文"})}
        self.assertEqual(stage_input("step1", original, results)["补充文件"], original["补充文件"])
        self.assertEqual(stage_input("step1", original, results)["客户信息整理"], brief)
        self.assertNotIn("创作要求", stage_input("step2", original, results))
        self.assertNotIn("补充文件", stage_input("step2", original, results))
        self.assertEqual(stage_input("step2", original, results)["客户信息整理"], brief)
        self.assertEqual(stage_input("step4", original, results)["制作参数"]["说明语言"], "中文")
        self.assertEqual(stage_input("step4", original, results)["主播 skill"], "ecommerce-hosts")
        self.assertEqual(stage_input("step4", original, results)["场地 skill"], "ecommerce-locations")

    def test_operation_steps_are_traced_and_legacy_briefs_remain_readable(self):
        brief = {"图片文字": [], "搭配图片文字": [], "搭配要求": [], "商品资料": [],
                 "商品操作流程": [
                     {"步骤序号": 1, "操作对象": "靠背弹力带", "动作与路径": "从顶部套过椅背，下拉到中段", "操作位置": "椅背背面中段",
                      "完成状态": "松手后收紧", "来源": "商品详情", "资料缺口": []},
                     {"步骤序号": 2, "操作对象": "左侧系绳", "动作与路径": "绕过左侧木支撑", "操作位置": "左侧木支撑",
                      "完成状态": "左侧蝴蝶结", "来源": "商品详情", "资料缺口": []},
                     {"步骤序号": 3, "操作对象": "右侧系绳", "动作与路径": "绕过右侧木支撑", "操作位置": "右侧木支撑",
                      "完成状态": "右侧蝴蝶结", "来源": "商品详情", "资料缺口": []}],
                 "创作要求": [{"内容": "简单演示安装", "来源": "创作要求"}], "客户表达重点": [], "创作参考": [], "疑点与冲突": []}
        result = {"状态": "正常", "问题": [], "images": [], "matching_images": [], "客户信息整理": brief}
        original = {"创作要求": "简单演示安装", "商品详情": "弹力带套过椅背；左右系绳分别固定", "补充文件": [],
                    "制作参数": production_fixture()}
        self.assertEqual(validate_output("step0", result), "completed")
        validate_customer_provenance(brief, original, 0)
        self.assertEqual(stage_input("step2", original, {"step0": result, "step1": product_fixture()})["客户信息整理"]["商品操作流程"],
                         brief["商品操作流程"])
        legacy = {key: value for key, value in brief.items() if key != "商品操作流程"}
        self.assertEqual(customer_brief({"客户信息整理": legacy}), legacy)
        with self.assertRaises(DshError):
            validate_output("step0", {**result, "客户信息整理": legacy})
        without_location = {**brief, "商品操作流程": [
            {"步骤序号": 1, "操作对象": "语音指令", "动作与路径": "说出唤醒词", "操作位置": "",
             "完成状态": "设备响应", "来源": "商品详情", "资料缺口": []}]}
        self.assertEqual(validate_output("step0", {**result, "客户信息整理": without_location}), "completed")
        self.assertEqual(customer_brief({"客户信息整理": without_location}), without_location)
        validate_customer_provenance(without_location, {**original, "商品详情": "说出唤醒词后设备响应"}, 0)
        old_shape = {**brief, "商品操作流程": [dict(row) for row in brief["商品操作流程"]]}
        for row in old_shape["商品操作流程"]:
            row["固定位置"] = row.pop("操作位置")
        self.assertEqual(customer_brief({"客户信息整理": old_shape}), old_shape)
        with self.assertRaises(DshError):
            validate_output("step0", {**result, "客户信息整理": old_shape})
        for changed in ({"步骤序号": 4}, {"来源": "补充文件:不存在"}, {"完成状态": "", "资料缺口": []}):
            candidate = {**brief, "商品操作流程": [dict(row) for row in brief["商品操作流程"]]}
            candidate["商品操作流程"][1].update(changed)
            if "来源" in changed:
                with self.assertRaises(DshError):
                    validate_customer_provenance(candidate, original, 0)
            else:
                self.assertIsInstance(customer_brief({"客户信息整理": candidate}), dict)

    def test_customer_sources_keep_documents_and_references_separate(self):
        self.assertEqual(customer_sources({"创作要求": "拍快一点", "商品详情": "牛皮鞋面", "补充文件": []}),
                         {"创作要求": "拍快一点", "商品详情": "牛皮鞋面", "补充文件": []})
        for value in (
            {"创作要求": "", "补充文件": [{"来源": "说明书", "文本": "甲"}, {"来源": "说明书", "文本": "乙"}]},
            {"创作要求": "", "补充文件": [{"来源": "说明书", "文本": ""}]},
        ):
            with self.assertRaises(DshError):
                customer_sources(value)
        brief = {"图片文字": [], "商品资料": [], "创作要求": [], "客户表达重点": [],
                 "创作参考": [{"来源": "创作要求", "原文": "先整体再细节", "借鉴范围": "节奏", "固定内容": []}], "疑点与冲突": []}
        self.assertEqual(stage_input("step2", {"制作参数": production_fixture()}, {"step0": {"客户信息整理": brief}, "step1": product_fixture()})["客户信息整理"]["创作参考"][0]["原文"], "先整体再细节")
        validate_customer_provenance(brief, {"创作要求": "先整体再细节"}, 1)
        brief["创作参考"][0]["来源"] = "补充文件:不存在.pdf"
        with self.assertRaises(DshError):
            validate_customer_provenance(brief, {"创作要求": "先整体再细节"}, 1)

    def test_image_only_brief_can_describe_missing_optional_text(self):
        brief = {key: [] for key in ("图片文字", "商品资料", "创作要求", "客户表达重点", "创作参考", "疑点与冲突")}
        brief["商品资料"] = [{"内容": "深棕色鞋", "来源": "商品图:1"}]
        brief["疑点与冲突"] = [{"内容": "客户未填写文字资料", "来源": source}
                             for source in ("创作要求", "商品详情")]
        original = {"创作要求": "", "商品详情": "", "补充文件": []}
        validate_customer_provenance(brief, original, 4)
        for section in ("商品资料", "创作要求", "客户表达重点", "创作参考", "疑点与冲突"):
            for source in ("补充文件:不存在.pdf", "商品图:5"):
                with self.subTest(section=section, source=source):
                    candidate = {key: list(value) for key, value in brief.items()}
                    candidate[section] = [{"内容": "虚构资料", "来源": source}]
                    with self.assertRaises(DshError):
                        validate_customer_provenance(candidate, original, 4)
        for section in ("商品资料", "创作要求", "客户表达重点", "创作参考"):
            for source in ("创作要求", "商品详情"):
                candidate = {key: list(value) for key, value in brief.items()}
                candidate[section] = [{"内容": "空文本不能支持事实或要求", "来源": source}]
                with self.assertRaises(DshError):
                    validate_customer_provenance(candidate, original, 4)

    def test_04_prompt_uses_actual_media_order(self):
        assets = [{"assetId": "Z001-C002-look-image", "label": "host", "role": "reference_image"},
                  {"assetId": "P001-room-image", "label": "room", "role": "reference_image"},
                  {"assetId": "P002-room-image", "label": "room", "role": "reference_image"},
                  {"assetId": "Z001-voice-audio", "label": "voice", "role": "reference_audio"}]
        template = "以图片{主播图片编号}中的主播定妆参考生成照片级真人画面。\n{参考素材清单}"
        prompt, references = render_user_prompt(template, assets, ["product-02", "product-03"])
        self.assertIn("以图片1中的主播", prompt)
        self.assertIn("@图片4、@图片5 ：拍摄场地", prompt)
        self.assertIn("@图片2 ：商品主参考", prompt)
        self.assertIn("@图片3 ：商品补充参考", prompt)
        self.assertIn("@音频1 ：主播音色参考", prompt)
        self.assertEqual([x["assetId"] for x in references], ["Z001-C002-look-image", "product-02", "product-03", "P001-room-image", "P002-room-image", "Z001-voice-audio"])
        self.assertNotIn(".png", prompt)

    def test_04_reference_notes_follow_selected_media(self):
        template = (Path(__file__).resolve().parents[1] / 'prompts/common/step_final_视频生成.md').read_text()
        assets = [{"assetId": "Z001-C002-look-image", "label": "host", "role": "reference_image"},
                  {"assetId": "P001-room-image", "label": "room", "role": "reference_image"}]
        plain, _ = render_user_prompt(template, assets, ["product-01"], host_kind="masked_photo")
        self.assertNotIn('线稿笔触', plain)
        self.assertNotIn('- 搭配图：', plain)
        lineart, _ = render_user_prompt(template, assets, ["product-01"], host_kind="lineart")
        self.assertIn('线稿笔触只用于识别', lineart)
        with_matching, _ = render_user_prompt(template, assets, ["product-01"],
                                              [{"id": "matching-01", "说明": "本片用法：开场就穿着图中的鞋。"}],
                                              host_kind="masked_photo")
        self.assertIn('@图片4 ：参考对象：', with_matching)
        self.assertIn('本片用法：开场就穿着图中的鞋', with_matching)
        self.assertNotIn('matching-01', with_matching)

    def test_04_prepare_uses_run_settings_and_records_numbered_media(self):
        import hashlib
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run = root / "runs" / "ads-0123456789abcdef"
            (run / "attempts" / "step2").mkdir(parents=True)
            (run / "attempts" / "step4").mkdir(parents=True)
            (run / "inputs").mkdir()
            (root / "config").mkdir()
            save_json(root / "config" / "video_stage.json", {"provider": "volcengine-ark", "model": "seedance-test", "tosBucket": "test-bucket"})
            for name, asset_id in (("ecommerce-hosts", "Z001-C002-look-image"), ("ecommerce-locations", "P001-room-image")):
                directory_path = root / ".agents" / "skills" / name
                directory_path.mkdir(parents=True)
                kind = "masked_photo" if name == "ecommerce-hosts" else "room"
                save_json(directory_path / "assets.json", {"assets": {asset_id: {"sha256": "a" * 64, "bytes": 1, "kind": kind}}})
            original = production_fixture(清晰度="480p", 是否生成音频="否", 主播是否口播="否")
            effective = normalize_production(original, rules="legacy-ten")
            writer = writer_fixture(original)
            director = director_fixture(writer, effective)
            save_json(run / "input.json", {"制作参数": original})
            save_json(run / "attempts" / "step2" / "effective-production.json", effective)
            save_json(run / "attempts" / "step2" / "result.json", writer)
            save_json(run / "attempts" / "step4" / "result.json", director)
            (run / "attempts" / "step4" / "director.md").write_text(director["详细分镜剧本"])
            product = run / "inputs" / "product.png"
            product.write_bytes(b"image")
            prompt_file = root / "04.md"
            prompt_file.write_text("将图片{主播图片编号}转换为真人。\n{参考素材清单}")
            state = {"run_id": run.name, "session_id": "same-session", "face_masking": True,
                     "selection": {"主播": "Z001", "穿搭": "C002", "场地": "P001", "出镜": "是"},
                     "video_settings": video_settings(original), "images": ["inputs/product.png"],
                     "effective_images": ["inputs/product.png"], "steps": {
                         "step2": {"result": "attempts/step2/result.json", "effective_production": "attempts/step2/effective-production.json"},
                         "step4": {"status": "completed", "attempt": "attempts/step4", "result": "attempts/step4/result.json"}}}
            receipt = {"asset_id": "product-01", "sha256": hashlib.sha256(b"image").hexdigest(), "bytes": 5}
            class Client:
                def rpc(self, method, request, **kwargs):
                    if method == "video/health":
                        return {"tosBucket": "test-bucket"}
                    self_outer.assertEqual(method, "video/prepare")
                    self_outer.assertEqual(request["settings"], video_settings(original))
                    self_outer.assertIn("将图片1转换为真人", request["userPrompt"])
                    return {"status": "prepared", "runId": request["runId"], "sessionId": request["sessionId"], "attemptId": request["attemptId"],
                            "provider": "volcengine-ark", "model": "seedance-test", "settings": request["settings"],
                            "assets": [{"assetId": "Z001-C002-look-image", "sha256": "a" * 64, "bytes": 1, "source": "dsh-installed-skill"},
                                       {"assetId": "product-01", "sha256": receipt["sha256"], "bytes": 5, "source": "client-upload"},
                                       {"assetId": "P001-room-image", "sha256": "a" * 64, "bytes": 1, "source": "dsh-installed-skill"}]}
            self_outer = self
            with patch("video_stage._upload_product", return_value=receipt), patch("builtins.print"):
                prepare_video(Client(), root, run, state, [1], prompt_file, save_json)
            attempt = run / state["steps"]["step_final"]["attempt"]
            mapping = read_json(attempt / "media-map.json")["references"]
            self.assertEqual([(x["medium"], x["number"]) for x in mapping], [("图片", 1), ("图片", 2), ("图片", 3)])
            self.assertEqual((attempt / "system.md").read_text(), director["详细分镜剧本"])
            self.assertTrue((attempt / "prompt.txt").read_text().startswith("### 任务与全片风格"))
            self.assertEqual(read_json(attempt / "prepare-request.json")["settings"]["duration"], 10)
            self.assertIs(read_json(attempt / "prepare-request.json")["settings"]["generate_audio"], False)
            save_json(run / "input.json", {"制作参数": original, "主播 skill": "custom-hosts"})
            with self.assertRaises(DshError):
                prepare_video(Client(), root, run, state, [1], prompt_file, save_json)

    def test_unavailable_model_fails_before_any_request(self):
        with self.assertRaises(DshError):
            require_available_models({"groups": []}, {"step1": {"provider": "p", "model": "m", "reasoning_effort": "low"}})

    def test_malformed_stage_schedule_fails_before_any_request(self):
        with tempfile.TemporaryDirectory() as directory:
            p = Path(directory) / "models.json"
            save_json(p, {"step1": {"model": "only-one"}})
            with self.assertRaises(DshError):
                load_stage_models(p)

    def test_later_stage_consumes_new_result_not_stale_input(self):
        source = {"创作要求": "保持台词", "制作参数": production_fixture(视频时长=15), "商品理解": {"旧": True}, "编剧稿": {"旧": True}}
        fresh = {"step0": {"客户信息整理": {"图片文字": [], "商品资料": [], "创作要求": [], "客户表达重点": [], "创作参考": [], "疑点与冲突": []}},
                 "step1": {"商品": "新"}, "step2": {"剧情": "新"}}
        writer = stage_input("step2", source, fresh)
        director = stage_input("step4", source, fresh)
        self.assertEqual(writer["商品理解"], fresh["step1"])
        self.assertNotIn("编剧稿", writer)
        self.assertNotIn("创作要求", writer)
        self.assertEqual(director["编剧稿"], fresh["step2"])
        self.assertNotIn("创作要求", director)
        self.assertEqual(source["制作参数"], director["制作参数"])
        self.assertEqual(director["补充素材生图提示词"], "否")

    def test_director_image_prompt_business_switch_defaults_to_no_and_is_strict(self):
        source = {"制作参数": production_fixture(视频时长=15)}
        results = {"step1": {"商品": "新"}, "step2": {"剧情": "新"}}
        for setting, choice, enabled in (({}, "否", False),
                                        ({"补充素材生图提示词": "是"}, "是", True),
                                        ({"补充素材生图提示词": "否"}, "否", False)):
            with self.subTest(setting=setting):
                original = {**source, **setting}
                self.assertIs(image_prompt_setting(original), enabled)
                self.assertEqual(stage_input("step4", original, results)["补充素材生图提示词"], choice)
                self.assertEqual(original, {**source, **setting})
        for invalid in (True, False, 0, 1, None, "", "true", "false", " 是", "否 ", "自动", [], {}):
            with self.subTest(invalid=invalid):
                original = {**source, "补充素材生图提示词": invalid}
                with self.assertRaises(DshError):
                    image_prompt_setting(original)
                with self.assertRaises(DshError):
                    stage_input("step4", original, results)

    def test_director_image_prompts_are_opt_in(self):
        suggestion = {"排序序号": 1, "补充编号": "B01", "类别": "关键组合状态", "名称": "坐姿参考",
                      "必要性与现有缺口": "缺组合参考", "内容要求": "坐稳状态", "沿用依据与限制": "保持同一人",
                      "关联事件编号": ["E03"]}
        output = director_fixture(suggestions=[suggestion])
        self.assertEqual(validate_output("step4", output), "completed")
        with self.assertRaises(DshError):
            validate_output("step4", output, image_prompts_enabled=True)
        expanded = {**suggestion, "生图提示词": "一张坐稳的参考图", "可用参考资产": []}
        output["创作资产补充建议"] = [expanded]
        self.assertEqual(validate_output("step4", output, image_prompts_enabled=True), "completed")
        with self.assertRaises(DshError):
            validate_output("step4", output)

    def test_stage_gate_rejects_failed_or_unrun_previous_step(self):
        for status in ("blocked", "submitted"):
            with self.assertRaises(DshError):
                require_previous({"steps": {"step0": {"status": "completed"}, "step1": {"status": status}}}, "step2")
        with self.assertRaises(DshError):
            require_previous({"steps": {"step0": {"status": "completed"}}}, "step2")
        require_previous({"steps": {"step0": {"status": "completed"}, "step1": {"status": "completed"}}}, "step2")
        with self.assertRaises(DshError):
            require_previous({"steps": {}}, "step1")
        require_previous({"steps": {"step0": {"status": "completed"}}}, "step1")

    def test_bad_json_is_not_silently_repaired(self):
        for text in ['{"状态":"正常","状态":"不正常"}', '{"value":NaN}', '{"a":1,}']:
            with self.assertRaises(DshError):
                strict_json(text)
        # Fenced JSON is unwrapped but still goes through every strict check.
        self.assertEqual(strict_json('```json\n{"ok": 1}\n```'), {"ok": 1})
        with self.assertRaises(DshError):
            strict_json('```\n{"a":1,"a":2}\n```')

    def test_abnormal_results_block_downstream(self):
        self.assertEqual(validate_output("step4", {"状态": "不正常", "阻断原因": ["缺编剧稿"]}), "blocked")
        with self.assertRaises(DshError):
            validate_output("step4", {"详细分镜剧本": "", "创作资产补充建议": []})
        with self.assertRaises(DshError):
            validate_output("step4", {"详细分镜剧本": "正文", "创作资产补充建议": [None]})

    def test_newest_message_and_private_atomic_state(self):
        def record(text):
            return {"event": {"data": {"content": [{"type": "text", "text": text}]}}}
        self.assertEqual(latest_text([record("最终结果"), record("过程")]), "最终结果")
        with tempfile.TemporaryDirectory() as directory:
            p = Path(directory) / "state.json"
            save_json(p, {"session_id": "same-session"})
            self.assertEqual(read_json(p)["session_id"], "same-session")
            self.assertEqual(p.stat().st_mode & 0o077, 0)

    def test_login_refuses_token_redirect_to_other_host(self):
        with tempfile.TemporaryDirectory() as directory:
            client = DshWeb("http://127.0.0.1:63646/", Path(directory) / "cookies")
            with self.assertRaises(DshError):
                client.login("https://other.example/?token=secret")

    def test_collect_keeps_legacy_boolean_snapshots_without_relaxing_new_input(self):
        import contextlib
        import io
        import run_pipeline as pipeline
        from copy import deepcopy
        original = {"制作参数": production_fixture(), "补充素材生图提示词": False}
        original["制作参数"]["是否生成音频"] = True
        snapshot = dict(original["制作参数"])
        snapshot.setdefault("主播是否出镜", "自动")
        fixed = {key: snapshot[key] for key in LEGACY_LOCKED_FIELDS}
        frozen = deepcopy(original)
        state = {"input_sha256": input_fingerprint(original), "locked_production": fixed}
        ensure_locked_snapshot(state, original, readonly_legacy=True)
        self.assertEqual(original, frozen)
        with self.assertRaises(DshError):
            ensure_locked_snapshot(state, original)
        changed = deepcopy(original)
        changed["制作参数"]["是否生成音频"] = "是"
        with self.assertRaises(DshError):
            ensure_locked_snapshot({"locked_production": fixed}, changed, readonly_legacy=True)
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stdout(io.StringIO()):
            root = Path(directory)
            run = root / "runs" / "ads-0123456789abcdef"
            (run / "attempts/step_final-old").mkdir(parents=True)
            state.update({"run_id": run.name, "session_id": "old-session", "url": "http://127.0.0.1:63646/",
                          "steps": {key: {"status": "completed", "attempt": f"attempts/{key}-old"}
                                    for key in ("step0", "step1", "step2", "step4")}})
            state["steps"]["step_final"] = {"status": "queued", "server_managed": True,
                                       "attempt": "attempts/step_final-old", "task_id": "cgt-existing"}
            save_json(run / "input.json", original)
            save_json(run / "state.json", state)
            before = (run / "input.json").read_bytes()
            calls = []
            class Client:
                base = "http://127.0.0.1:63646/"
                def __init__(self, *args):
                    pass
                def rpc(self, method, args, **kwargs):
                    calls.append(method)
                    self_outer.assertEqual(method, "video/status")
                    return {"status": "running", "taskId": "cgt-existing"}
            self_outer = self
            with patch.object(pipeline, "ROOT", root), patch.object(pipeline, "DshWeb", Client):
                pipeline.main(["collect", run.name, "step_final"])
            self.assertEqual(calls, ["video/status"])
            self.assertEqual((run / "input.json").read_bytes(), before)
            saved = read_json(run / "state.json")
            self.assertIs(saved["locked_production"]["是否生成音频"], True)
            self.assertEqual(saved["steps"]["step_final"]["status"], "running")

    def test_text_collect_uses_temporary_legacy_switch_context(self):
        import contextlib
        import io
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stdout(io.StringIO()):
            run = Path(directory)
            (run / "attempts/step4-old").mkdir(parents=True)
            original = {"制作参数": production_fixture(), "补充素材生图提示词": False}
            original["制作参数"]["是否生成音频"] = True
            effective = dict(original["制作参数"])
            save_json(run / "input.json", original)
            save_json(run / "step2/effective.json", effective)
            save_json(run / "step2/result.json", writer_fixture())
            save_json(run / "step1/result.json", product_fixture())
            before = (run / "input.json").read_bytes()
            state = {"run_id": "ads-0123456789abcdef", "session_id": "old-session", "steps": {
                "step1": {"status": "completed", "result": "step1/result.json"},
                "step2": {"status": "completed", "result": "step2/result.json", "effective_production": "step2/effective.json"},
                "step4": {"status": "submitted", "attempt": "attempts/step4-old", "after_seq": 12}}}
            calls = []
            class Client:
                def request(self, method, args, **kwargs):
                    calls.append(method)
                    return {"reason": "idle", "output": {"records": [{"event": {"data": {"content": [
                        {"type": "text", "text": json.dumps(director_fixture())}]}}}]}}
            with patch("run_pipeline.get_history", return_value=[{"type": "turn/end", "data": {"reason": {"kind": "completed"}}}]):
                wait_and_save(Client(), run, state, "step4", 1, readonly_legacy=True)
            self.assertEqual(calls, ["session/wait"])
            self.assertEqual(state["steps"]["step4"]["status"], "completed")
            self.assertEqual((run / "input.json").read_bytes(), before)
            self.assertIs(read_json(run / "step2/effective.json")["是否生成音频"], True)

    def test_collect_uses_same_session_without_prompt_resubmission(self):
        class FakeClient:
            def __init__(self):
                self.calls = []
            def request(self, method, request, **kwargs):
                self.calls.append((method, request))
                self_outer.assertEqual(method, "session/wait")
                return {"reason": "idle", "output": {"records": [{"event": {"data": {"content": [
                    {"type": "text", "text": json.dumps(director_fixture())}
                ]}}}]}}
        self_outer = self
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "attempts" / "step4").mkdir(parents=True)
            state = {"session_id": "same-session", "steps": {"step4": {"attempt": "attempts/step4", "after_seq": 12, "status": "submitted"}}}
            client = FakeClient()
            with patch("run_pipeline.get_history", return_value=[{"type": "turn/end", "data": {"reason": {"kind": "completed"}}}]):
                wait_and_save(client, root, state, "step4", 1)
            self.assertEqual(state["steps"]["step4"]["status"], "completed")
            self.assertTrue(all(request["sessionId"] == "same-session" for _, request in client.calls))

    def test_review_once_repairs_one_writer_field_without_rewriting_initial_reply(self):
        import hashlib
        import run_pipeline as pipeline
        writer = writer_fixture()
        writer["口播字幕与配时"]["说话者"] = "鹿鹿（Z001）"
        original = json.dumps(writer, ensure_ascii=False)
        review_reply = json.dumps({**writer, "口播字幕与配时": {**writer["口播字幕与配时"], "说话者": "鹿鹿"}}, ensure_ascii=False)
        class Client:
            def request(self, method, request, **kwargs):
                if method == "session/wait":
                    self_outer.assertEqual(request["sessionId"], "review-session" if request["afterSeq"] == 28 else "main-session")
                    text = review_reply if request["afterSeq"] == 28 else original
                    return {"reason": "idle", "output": {"records": [{"event": {"data": {"content": [{"type": "text", "text": text}]}}}]}}
                if method == "session/create":
                    return {"sessionId": "review-session"}
                if method == "session/state":
                    return {"running": False, "cursor": 28}
                if method == "session/prompt":
                    self_outer.assertEqual(request["sessionId"], "review-session")
                    return {"accepted": True}
                self_outer.fail("Unexpected request: " + method)
            def rpc(self, method, request, **kwargs):
                if method == "session/modelCatalog":
                    return {"groups": [{"id": "volcengine-ark", "models": [{"id": "deepseek-v4-1-flash-261017", "reasoning": {"efforts": [{"id": "high"}]}}]}]}
                if method == "model":
                    return {"selected": {key: request[key] for key in ("provider", "model", "reasoningEffort")}}
                if method == "stage":
                    return {"promptSha256": hashlib.sha256(request["prompt"].encode()).hexdigest()}
                self_outer.fail("Unexpected RPC: " + method)
        self_outer = self
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "attempts/step2-first").mkdir(parents=True)
            (root / "workspace").mkdir()
            save_json(root / "input.json", {"制作参数": production_fixture()})
            save_json(root / "step0/result.json", {"客户信息整理": {key: [] for key in pipeline.CUSTOMER_SECTIONS}})
            save_json(root / "step1/result.json", product_fixture())
            state = {"run_id": "ads-0123456789abcdef", "session_id": "main-session", "server_cwd": str(root / "workspace"),
                     "workflow_mode": "review-once", "stage_models": {"step2": {"provider": "p", "model": "m", "reasoning_effort": "high"}, "review": {"provider": "volcengine-ark", "model": "deepseek-v4-1-flash-261017", "reasoning_effort": "high"}},
                     "video_settings": video_settings(production_fixture()), "steps": {
                         "step0": {"status": "completed", "attempt": "step0", "result": "step0/result.json"},
                         "step1": {"status": "completed", "result": "step1/result.json"},
                         "step2": {"status": "submitted", "attempt": "attempts/step2-first", "after_seq": 3}}}
            completed = [{"type": "turn/end", "data": {"reason": {"kind": "completed"}}}]
            with patch("run_pipeline.get_history", return_value=completed), patch("builtins.print"):
                wait_and_save(Client(), root, state, "step2", 2)
            step = state["steps"]["step2"]
            self.assertEqual(step["review"]["status"], "completed")
            self.assertEqual(step["review"]["model_selection"], {"provider": "volcengine-ark", "model": "deepseek-v4-1-flash-261017", "reasoningEffort": "high"})
            self.assertEqual(step["initial_issues"], [])
            self.assertEqual(step["issues"], [])
            self.assertEqual(read_json(root / "attempts/step2-first/result.json")["口播字幕与配时"]["说话者"], "鹿鹿（Z001）")
            self.assertEqual(read_json(root / step["result"])["口播字幕与配时"]["说话者"], "鹿鹿")
            self.assertEqual(read_json(root / "attempts/step2-first/review/request.json")["sessionId"], "review-session")
            require_previous(state, "step4")

    def test_malformed_writer_text_and_issues_can_reach_director(self):
        import run_pipeline as pipeline
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "attempts/step2").mkdir(parents=True)
            save_json(root / "input.json", {"制作参数": production_fixture()})
            save_json(root / "step0/result.json", {"客户信息整理": {key: [] for key in pipeline.CUSTOMER_SECTIONS}})
            save_json(root / "step1/result.json", product_fixture())
            state = {"workflow_mode": "review-once", "steps": {
                "step0": {"status": "completed", "result": "step0/result.json"},
                "step1": {"status": "completed", "result": "step1/result.json"},
                "step2": {"status": "completed", "attempt": "attempts/step2", "review": {"status": "completed"}}}}
            adopt_text(root, state, "step2", '{"剧情设计": "先展示使用",}')
            self.assertNotIn("result", state["steps"]["step2"])
            self.assertIn("Invalid JSON", state["steps"]["step2"]["issues"][0])
            state["steps"]["step2"]["review_focus"] = "优先核对实际安装时间"
            self.assertEqual(review_input(root, state, "step2")["已知疑点"], "优先核对实际安装时间")
            require_previous(state, "step4")
            payload = stage_input("step4", read_json(root / "input.json"), {
                "step1": read_json(root / "step1/result.json"),
                "step2": (root / "attempts/step2/adopted.txt").read_text(),
                "编剧稿问题": state["steps"]["step2"]["issues"],
                "有效制作参数": read_json(root / state["steps"]["step2"]["effective_production"])})
            self.assertIsInstance(payload["编剧稿"], str)
            self.assertEqual(payload["编剧稿问题"], state["steps"]["step2"]["issues"])
            self.assertEqual(payload["制作参数"]["视频时长"], 10)

    def test_stage03_submission_uses_unparseable_writer_without_restarting_02(self):
        import hashlib
        import run_pipeline as pipeline
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run = root / "runs/ads-0123456789abcdef"
            (run / "attempts/step2-first").mkdir(parents=True)
            prompt = root / "prompts/anchor/vip/v20261201/step4_导演.md"
            prompt.parent.mkdir(parents=True)
            prompt.write_text("通用导演测试提示词")
            original = {"制作参数": production_fixture()}
            save_json(run / "input.json", original)
            save_json(run / "step0/result.json", {"客户信息整理": {key: [] for key in pipeline.CUSTOMER_SECTIONS}})
            save_json(run / "step1/result.json", product_fixture())
            state = {"run_id": run.name, "session_id": "session", "sessions": {"step4": "session"}, "url": "http://127.0.0.1:63646/",
                     "workflow_mode": "review-once", "stage_models": {"step4": {"provider": "p", "model": "m", "reasoning_effort": "high"}, "review": {"provider": "volcengine-ark", "model": "deepseek-v4-1-flash-261017", "reasoning_effort": "high"}},
                     "video_settings": video_settings(original["制作参数"]), "steps": {
                         "step0": {"status": "completed", "attempt": "step0", "result": "step0/result.json"},
                         "step1": {"status": "completed", "result": "step1/result.json"},
                         "step2": {"status": "completed", "attempt": "attempts/step2-first", "review": {"status": "completed"}}}}
            adopt_text(run, state, "step2", '{"剧情设计": "先展示使用",}')
            save_json(run / "state.json", state)
            requests = []
            class Client:
                base = state["url"]
                def __init__(self, *args): pass
                def request(self, method, request, **kwargs):
                    requests.append((method, request))
                    if method == "session/state":
                        return {"running": False, "cursor": 7}
                    if method == "session/prompt":
                        return {"accepted": True}
                    raise AssertionError(method)
                def rpc(self, method, request, **kwargs):
                    if method == "model":
                        return {"selected": {key: request[key] for key in ("provider", "model", "reasoningEffort")}}
                    if method == "stage":
                        return {"promptSha256": hashlib.sha256(request["prompt"].encode()).hexdigest()}
                    raise AssertionError(method)
            with patch.object(pipeline, "ROOT", root), patch.object(pipeline, "DshWeb", Client), \
                    patch.object(pipeline, "wait_and_save", return_value=None), patch("builtins.print"):
                pipeline.main(["run", run.name, "step4"])
            submitted = next(request for method, request in requests if method == "session/prompt")
            payload = json.loads(submitted["content"][0]["text"])
            self.assertIsInstance(payload["编剧稿"], str)
            self.assertIn("Invalid JSON", payload["编剧稿问题"][0])
            self.assertEqual(payload["制作参数"]["视频时长"], 10)
            self.assertEqual(read_json(run / "state.json")["steps"]["step2"]["status"], "completed")

    def test_one_review_applies_director_edit_and_timeout_keeps_initial(self):
        import run_pipeline as pipeline
        from video_stage import _director
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "attempts/step4/review").mkdir(parents=True)
            save_json(root / "input.json", {"制作参数": production_fixture()})
            save_json(root / "step1/result.json", product_fixture())
            save_json(root / "step2/result.json", writer_fixture())
            original = json.dumps(director_fixture(), ensure_ascii=False)
            (root / "attempts/step4/raw.txt").write_text(original)
            save_json(root / "attempts/step4/result.json", director_fixture())
            state = {"workflow_mode": "review-once", "session_id": "main-session", "steps": {
                "step1": {"status": "completed", "result": "step1/result.json"},
                "step2": {"status": "completed", "result": "step2/result.json"},
                "step4": {"status": "completed", "attempt": "attempts/step4"}}}
            adopt_text(root, state, "step4", original)
            state["steps"]["step4"]["review"] = {"status": "submitted", "attempt": "attempts/step4/review",
                "session_id": "review-session", "after_seq": 14, "submitted_at": time.time()}
            reply = director_fixture()["详细分镜剧本"].replace("片尾不追加对象。", "片尾保持原对象。")
            class Client:
                def request(self, method, request, **kwargs):
                    self_outer.assertEqual(method, "session/wait")
                    self_outer.assertEqual(request["sessionId"], "review-session")
                    return {"reason": "idle", "output": {"records": [{"event": {"data": {"content": [{"type": "text", "text": reply}]}}}]}}
            self_outer = self
            completed = [{"type": "turn/end", "data": {"reason": {"kind": "completed"}}}]
            with patch("run_pipeline.get_history", return_value=completed), patch("builtins.print"):
                wait_review(Client(), root, state, "step4", 2)
            self.assertIn("片尾保持原对象", _director(root, state))
            self.assertIn("片尾不追加对象", read_json(root / "attempts/step4/result.json")["详细分镜剧本"])
            self.assertEqual((root / "attempts/step4/raw.txt").read_text(), original)
            self.assertEqual(state["steps"]["step4"]["review"]["status"], "completed")
            state["steps"]["step4"]["review_focus"] = "检查双手操作时间"
            state["steps"]["step4"]["review"].update(status="submitted", submitted_at=time.time())
            class Waiting:
                def request(self, method, request, **kwargs):
                    self_outer.assertEqual(method, "session/wait")
                    self_outer.assertEqual(request["sessionId"], "review-session")
                    return {"reason": "timeout"}
            with patch("builtins.print"):
                wait_review(Waiting(), root, state, "step4", 0.05)
            self.assertEqual(state["steps"]["step4"]["review"]["status"], "submitted")
            self.assertNotIn("超过时间预算", " ".join(state["steps"]["step4"]["issues"]))
            self.assertIn("片尾保持原对象", (root / "attempts/step4/adopted.txt").read_text())

    def test_unknown_contract_marker_is_rejected(self):
        with self.assertRaisesRegex(DshError, "unsupported contract marker"):
            check({"item": [1]}, {"item": [("unknown-marker",)]})

    def test_resource_fields_require_text_and_exact_keys(self):
        asset = {"资产标识": "product-01", "来源": "商品图", "资源位置": "inputs/product.png",
                 "媒体类型": "图片", "参考用途": "关系参考", "保持内容": ["商品颜色"],
                 "使用限制": "未核验", "核验状态": "未绑定"}
        check(asset, ("resource",))
        asset["使用限制"] = 3
        with self.assertRaisesRegex(DshError, "使用限制 must be text"):
            check(asset, ("resource",))
        del asset["核验状态"]
        with self.assertRaisesRegex(DshError, "exactly the eight resource keys"):
            check(asset, ("resource",))

    def test_writer_action_windows_are_bounded_and_do_not_overlap(self):
        production = production_fixture()
        writer = writer_fixture()
        self.assertEqual(validate_output("step2", writer, production=production), "completed")
        windows = writer["口播字幕与配时"]["配时评估"]["动作与辨认窗口"]
        windows.append({"重点": "安装", "开始秒": 8, "结束秒": 9})
        with self.assertRaisesRegex(DshError, "must not overlap"):
            validate_output("step2", writer, production=production)
        windows[:] = [{"重点": "越界", "开始秒": 9, "结束秒": 11}]
        with self.assertRaisesRegex(DshError, "inside the film length"):
            validate_output("step2", writer, production=production)
        windows[:] = [{"重点": "空值", "开始秒": "", "结束秒": 5}]
        with self.assertRaisesRegex(DshError, "numeric seconds"):
            validate_output("step2", writer, production=production)

    def test_review_requires_a_snapshotted_model(self):
        import run_pipeline as pipeline
        state = {"stage_models": {"step0": {"provider": "p", "model": "m", "reasoning_effort": "high"}},
                 "steps": {"step2": {"attempt": "attempts/step2"}}}
        with self.assertRaisesRegex(DshError, "审修模型快照"):
            pipeline.submit_review(None, Path("/tmp"), state, "step2")

    def test_voice_reference_follows_the_locked_switch(self):
        host = {"assets": {"Z001-C002-original-image": {"kind": "masked_photo"}, "Z001-voice-audio": {}}}
        location = {"assets": {"P001-room-image": {}}}
        writer = {"本片创作基础": {"主播": {"编号": "Z001", "是否启用": "是"},
                                   "基础穿搭": {"编号": "C002", "归属主播编号": "Z001", "是否启用": "是"},
                                   "场地": {"编号": "P001"}}}
        selection = {"主播": "Z001", "穿搭": "C002", "场地": "P001", "出镜": "是"}
        ids = [x["assetId"] for x in selected_creative_assets(host, location, {"主播是否口播": "是"}, selection)]
        self.assertIn("Z001-voice-audio", ids)
        writer["口播字幕与配时"] = {"口播全文": "Hello"}
        ids = [x["assetId"] for x in selected_creative_assets(host, location, {"主播是否口播": "否"}, selection)]
        self.assertNotIn("Z001-voice-audio", ids)


    def test_malformed_stage01_reply_is_kept_as_text(self):
        bad = '{"商品": {"名称": "鞋"} 少了括号'
        class Client:
            def request(self, method, request, **kwargs):
                return {"reason": "idle", "output": {"records": [{"event": {"data": {"content": [{"type": "text", "text": bad}]}}}]}}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "attempts/step1").mkdir(parents=True)
            state = {"session_id": "s", "steps": {"step1": {"attempt": "attempts/step1", "after_seq": 1, "status": "submitted"}}}
            completed = [{"type": "turn/end", "data": {"reason": {"kind": "completed"}}}]
            with patch("run_pipeline.get_history", return_value=completed), patch("builtins.print"):
                wait_and_save(Client(), root, state, "step1", 1)
            self.assertEqual(state["steps"]["step1"]["status"], "completed")
            self.assertEqual((root / "attempts/step1/result.txt").read_text(), bad)
            self.assertEqual((root / "attempts/step1/raw.txt").read_text(), bad)

    def test_best_effort_faces_reads_broken_reply(self):
        text = ('{"images": [{"index": 1, "faces": [[10, 20, 100, 200], [300, 100, 200, 50]]}], '
                '"matching_images": [{"id": "matching-01", "faces": [[0, 0, 500, 500]]}]} 后面是说明')
        faces = best_effort_faces(text, 2, ["matching-01"])
        self.assertEqual(faces["images"][0]["faces"], [[10, 20, 100, 200]])
        self.assertEqual(faces["images"][1]["faces"], [])
        self.assertEqual(faces["matching_images"][0]["faces"], [[0, 0, 500, 500]])
        self.assertEqual(best_effort_faces("没有任何结构", 1, [])["images"][0]["faces"], [])

    def test_malformed_stage00_reply_is_kept_as_text(self):
        bad = '{"images": [{"index": 1, "faces": []}], 缺结尾'
        class Client:
            def request(self, method, request, **kwargs):
                return {"reason": "idle", "output": {"records": [{"event": {"data": {"content": [{"type": "text", "text": bad}]}}}]}}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "attempts/step0").mkdir(parents=True)
            state = {"session_id": "s", "steps": {"step0": {"attempt": "attempts/step0", "after_seq": 1, "status": "submitted"}},
                     "images": [], "matching_images": []}
            completed = [{"type": "turn/end", "data": {"reason": {"kind": "completed"}}}]
            with patch("run_pipeline.get_history", return_value=completed), patch("builtins.print"):
                wait_and_save(Client(), root, state, "step0", 1)
            self.assertEqual(state["steps"]["step0"]["status"], "completed")
            self.assertEqual((root / "attempts/step0/result.txt").read_text(), bad)

    def test_review_once_accepts_abnormal_writer_without_resubmission(self):
        abnormal = {"状态": "不正常", "阻断原因": ["核心商品事实缺失"]}
        class Client:
            def request(self, method, request, **kwargs):
                return {"reason": "idle", "output": {"records": [{"event": {"data": {"content": [
                    {"type": "text", "text": json.dumps(abnormal, ensure_ascii=False)}]}}}]}}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "attempts/step2").mkdir(parents=True)
            save_json(root / "input.json", {"制作参数": production_fixture()})
            state = {"session_id": "s", "stage_models": {"review": {"provider": "p", "model": "m", "reasoning_effort": "high"}},
                     "workflow_mode": "review-once",
                     "steps": {"step2": {"attempt": "attempts/step2", "after_seq": 1, "status": "submitted"}}}
            completed = [{"type": "turn/end", "data": {"reason": {"kind": "completed"}}}]
            with patch("run_pipeline.get_history", return_value=completed), patch("builtins.print"), \
                 patch("run_pipeline.submit_review") as submit, patch("run_pipeline.wait_review") as wait:
                wait_and_save(Client(), root, state, "step2", 1)
            self.assertEqual(state["steps"]["step2"]["status"], "completed")
            submit.assert_called_once()
            wait.assert_called_once()
            self.assertNotIn("review", state["steps"]["step2"])

    def test_review_stages_default_and_override(self):
        self.assertFalse(review_enabled({"workflow_mode": "review-once"}, "step4"))
        self.assertTrue(review_enabled({"workflow_mode": "review-once", "review_stages": ["step2"]}, "step2"))
        self.assertFalse(review_enabled({"workflow_mode": "review-once", "review_stages": ["step2"]}, "step4"))
        self.assertFalse(review_enabled({"workflow_mode": "legacy"}, "step2"))

    def test_prompt_sets_resolve_and_reject_escape(self):
        self.assertEqual(prompt_dir_for({}), resolve_prompt_set("anchor/vip/v20261201"))
        self.assertEqual(prompt_dir_for({"prompt_set": "lean_20261201"}), resolve_prompt_set("anchor/lean/v20261201"))
        with self.assertRaises(DshError):
            resolve_prompt_set("../vip_20261201")


if __name__ == "__main__":
    unittest.main()
