"""Lean's compact output must survive the 02 -> 03 -> 04 handoff."""
import copy
from functools import partial
import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from dsh_web import DshError
from run_pipeline import inspect_text, load_stage_models, read_json, save_json, validate_output, wait_review
from production import locked_production, normalize_production, video_settings
from video_stage import prepare_video, render_user_prompt

# Existing run snapshots use the original ten-field rules.
locked_production = partial(locked_production, rules="legacy-ten")
normalize_production = partial(normalize_production, rules="legacy-ten")

ROOT = Path(__file__).resolve().parents[1]
PRODUCTION = {"视频时长": 10, "画幅": "9:16", "清晰度": "480p", "是否生成音频": "是",
              "主播是否出镜": "是", "主播是否穿戴": "否", "语音语言": "英文",
              "主播是否口播": "是", "画风": "真人感", "全片听感": "现场听感"}


def writer_fixture():
    return {"状态": "正常", "制作参数调整": {},
            "本片设定": {"商品与版本": "深灰坐垫和独立腰枕从成品态开场",
                     "人物与造型": "鹿鹿穿同一整套基础穿搭",
                     "场地与光线": "P002 木栈桥，明亮白天自然光",
                     "全片保持": ["同一原木椅、商品颜色、主播和光线"],
                     "客户要求落点": [{"要求": "腰枕贴腰", "镜号": [2]}],
                     "配时预算": {"准备步骤镜号": [], "客户结果窗口": [
                         {"要求": "腰枕贴腰", "镜号": 2, "开始秒": 5, "结束秒": 10}]}},
            "本片展示搭配": [],
            "镜头": [
                {"镜号": 1, "开始秒": 0, "结束秒": 5, "作用": "看清成品关系",
                 "画面": "鹿鹿坐在椅中，双脚支撑在板面，双手扶着扶手。腰枕夹在腰与椅背之间。",
                 "口播": [{"文本": "See how it fits right here.", "开始秒": 0.5, "结束秒": 3,
                          "声画方式": "出镜同步"}], "其他声画": "",
                 "拍摄": "固定中全景，保留人物、椅子和栈桥，白天自然光。",
                 "接续": "切出时双手仍在扶手，下一镜同一坐姿接入。"},
                {"镜号": 2, "开始秒": 5, "结束秒": 10, "作用": "展示腰枕贴腰",
                 "画面": "鹿鹿仍坐在椅中，双脚踩地，左手移向腰枕，右手留在扶手。腰枕贴腰不漂移。",
                 "口播": [], "其他声画": "",
                 "拍摄": "固定中景，腰部与椅背同框，白天自然光不变。",
                 "接续": "腰枕保持在腰后直到片尾。"}],
            "创作资产补充建议": []}


def director_fixture(writer):
    text = "### 全片设定\n\n10 秒，9:16，480p；同一鹿鹿、深灰坐垫、原木椅和白天自然光。\n\n"
    for shot in writer["镜头"]:
        spoken = "; ".join(f"{row['开始秒']}–{row['结束秒']} 秒：{row['文本']}" for row in shot["口播"])
        text += (f"### 镜头{shot['镜号']:02d}｜{shot['开始秒']:.2f}–{shot['结束秒']:.2f}秒｜{shot['作用']}\n\n"
                 f"- 画面：{shot['画面']} {shot['接续']}\n"
                 f"- 台词：{spoken or '无台词'}。{shot['其他声画']}\n"
                 f"- 拍摄：{shot['拍摄']}\n\n")
    return {"详细分镜剧本": text, "创作资产补充建议": []}


class LeanContractTests(unittest.TestCase):
    def test_compact_writer_and_director_handoff(self):
        writer = writer_fixture()
        director = director_fixture(writer)
        self.assertEqual(validate_output("step2", writer, production=PRODUCTION,
                                         prompt_set="lean_20261201"), "completed")
        self.assertEqual(validate_output("step4", director, production=PRODUCTION, writer=writer,
                                         prompt_set="lean_20261201"), "completed")
        with tempfile.TemporaryDirectory() as folder:
            run = Path(folder)
            save_json(run / "input.json", {"制作参数": PRODUCTION})
            save_json(run / "step2/result.json", writer)
            save_json(run / "step2/effective.json", PRODUCTION)
            state = {"prompt_set": "lean_20261201", "steps": {"step2": {
                "result": "step2/result.json", "effective_production": "step2/effective.json"}}}
            self.assertEqual(inspect_text(run, state, "step2", json.dumps(writer, ensure_ascii=False))[1], [])
            self.assertEqual(inspect_text(run, state, "step4", json.dumps(director, ensure_ascii=False))[1], [])

    def test_each_spoken_segment_is_recomputed(self):
        writer = writer_fixture()
        writer["镜头"][0]["口播"][0].update({"文本": "One two three four five six seven eight nine ten.",
                                              "开始秒": 0.5, "结束秒": 3.35})
        with self.assertRaisesRegex(DshError, "3.3"):
            validate_output("step2", writer, production=PRODUCTION, prompt_set="lean_20261201")

    def test_timeline_and_director_cannot_drift(self):
        writer = writer_fixture()
        bad = copy.deepcopy(writer)
        bad["镜头"][1]["开始秒"] = 5.1
        with self.assertRaisesRegex(DshError, "空隙"):
            validate_output("step2", bad, production=PRODUCTION, prompt_set="lean_20261201")
        director = director_fixture(writer)
        director["详细分镜剧本"] = director["详细分镜剧本"].replace("5.00–10.00秒", "5.10–10.00秒")
        with self.assertRaisesRegex(DshError, "不一致"):
            validate_output("step4", director, production=PRODUCTION, writer=writer,
                            prompt_set="lean_20261201")
        director = director_fixture(writer)
        director["详细分镜剧本"] = director["详细分镜剧本"].replace("0.5–3 秒：", "0.5–2.9 秒：")
        with self.assertRaisesRegex(DshError, "台词及时间"):
            validate_output("step4", director, production=PRODUCTION, writer=writer,
                            prompt_set="lean_20261201")

    def test_both_presets_use_full_matching_notes_and_compact_stays_available(self):
        assets = [{"assetId": "P002-room-image", "label": "room", "role": "reference_image"}]
        matching = [{"id": "matching-01", "说明": "参考对象：原木椅。本片用法：腰枕夹在腰与椅背之间。保持要求：左右固定点可见。"}]
        template = "{参考素材清单}"
        compact, _ = render_user_prompt(template, assets, ["product-01"], matching)
        full, _ = render_user_prompt(template, assets, ["product-01"], matching, matching_details=True)
        self.assertIn("参考对象：原木椅", compact)
        self.assertNotIn("本片用法", compact)
        self.assertNotIn("左右固定点可见", compact)
        self.assertIn("左右固定点可见", full)
        for preset in ("anchor/lean/v20261201", "anchor/vip/v20261201"):
            policy = read_json(ROOT / "prompts" / preset / "step_final_policy.json")
            self.assertEqual(policy["matching_detail"], "full", preset)

    def test_lean_review_default_is_off_without_changing_vip(self):
        lean = load_stage_models(ROOT / "config/stage_models_lean.json")
        vip = load_stage_models(ROOT / "config/stage_models.json")
        self.assertEqual(lean["review"]["reasoning_effort"], "off")
        self.assertEqual(vip["review"]["reasoning_effort"], "high")

    def test_failed_review_keeps_draft_without_content_gate(self):
        class EmptyReview:
            def request(self, method, args, **kwargs):
                if method == "session/wait":
                    return {"reason": "idle", "output": {"records": []}}
                if method == "session/events":
                    return {"records": [], "hasMore": False}
                raise AssertionError(method)

        with tempfile.TemporaryDirectory() as folder:
            run = Path(folder)
            state = {"prompt_set": "lean_20261201", "steps": {"step2": {
                "status": "completed", "initial_issues": ["口播超过 3.3 词/秒"],
                "review": {"attempt": "step2/review", "session_id": "review", "after_seq": 0}}}}
            (run / "step2/review").mkdir(parents=True)
            with contextlib.redirect_stdout(io.StringIO()):
                finished = wait_review(EmptyReview(), run, state, "step2", 1)
            self.assertTrue(finished)
            self.assertEqual(state["steps"]["step2"]["status"], "completed")
            self.assertEqual(state["steps"]["step2"]["review"]["status"], "completed")

    def test_wait_review_reports_timeout_instead_of_silent_success(self):
        class StillRunning:
            def request(self, method, args, **kwargs):
                if method == "session/wait":
                    return {"reason": "timeout", "state": {"running": True}}
                raise AssertionError(method)

        with tempfile.TemporaryDirectory() as folder:
            run = Path(folder)
            (run / "step2/review").mkdir(parents=True)
            state = {"prompt_set": "lean_20261201", "steps": {"step2": {
                "status": "completed",
                "review": {"attempt": "step2/review", "session_id": "review", "after_seq": 0}}}}
            with contextlib.redirect_stdout(io.StringIO()):
                finished = wait_review(StillRunning(), run, state, "step2", 0.2)
            self.assertFalse(finished)
            self.assertNotEqual(state["steps"]["step2"]["review"].get("status"), "completed")

    def test_director_review_updates_structured_result_and_video_snapshot(self):
        from video_stage import _director

        writer = writer_fixture()
        suggestion = {"补充编号": "B01", "类别": "关键组合状态", "名称": "成品关系",
                      "内容要求": "坐垫与腰枕装在同一椅子上", "沿用依据与限制": "沿用已选商品和椅子",
                      "关联镜号": [1]}
        writer["创作资产补充建议"] = [suggestion]
        director = director_fixture(writer)
        expanded_suggestion = {**suggestion, "生图提示词": "展示已装好的坐垫与腰枕", "可用参考资产": []}
        director["创作资产补充建议"] = [expanded_suggestion]
        revised = director["详细分镜剧本"].replace("腰枕保持在腰后直到片尾", "腰枕始终贴在腰后直到片尾")

        class Reviewed:
            def request(self, method, args, **kwargs):
                if method == "session/wait":
                    return {"reason": "idle", "output": {"records": [
                        {"event": {"data": {"content": [{"type": "text", "text": revised}]}}}]}}
                raise AssertionError(method)

        with tempfile.TemporaryDirectory() as folder:
            run = Path(folder)
            (run / "attempts/step4/review").mkdir(parents=True)
            save_json(run / "input.json", {"制作参数": PRODUCTION, "补充素材生图提示词": "是"})
            save_json(run / "step2/result.json", writer)
            save_json(run / "step2/effective.json", normalize_production(PRODUCTION))
            save_json(run / "attempts/step4/result.json", director)
            state = {"prompt_set": "lean_20261201", "steps": {
                "step2": {"status": "completed", "result": "step2/result.json", "effective_production": "step2/effective.json"},
                "step4": {"status": "completed", "attempt": "attempts/step4", "result": "attempts/step4/result.json",
                       "review": {"status": "submitted", "attempt": "attempts/step4/review",
                                  "session_id": "review", "after_seq": 0}}}}
            completed = [{"type": "turn/end", "data": {"reason": {"kind": "completed"}}}]
            with patch("run_pipeline.get_history", return_value=completed), contextlib.redirect_stdout(io.StringIO()):
                wait_review(Reviewed(), run, state, "step4", 2)
            adopted = read_json(run / state["steps"]["step4"]["result"])
            self.assertEqual(adopted["详细分镜剧本"], revised)
            self.assertEqual(adopted["创作资产补充建议"], [expanded_suggestion])
            self.assertEqual(_director(run, state), revised)
            self.assertEqual(state["steps"]["step4"]["review"]["status"], "completed")

    def test_step5_redo_updates_revision_and_director(self):
        import run_pipeline as pipeline
        from video_stage import _director, attempt_blocks_new_prepare
        with tempfile.TemporaryDirectory() as folder:
            run = Path(folder)
            (run / "attempts/step4").mkdir(parents=True)
            (run / "attempts/step4/director.md").write_text("旧导演稿", encoding="utf-8")
            attempt = run / "attempts/step5-x"
            attempt.mkdir()
            save_json(run / "input.json", {"制作参数": dict(PRODUCTION)})
            state = {"run_id": "ads-00000000000000ff",
                     "steps": {"step4": {"status": "completed", "attempt": "attempts/step4"},
                               "step5": {"status": "completed", "attempt": "attempts/step5-x"}},
                     "stage_chain": {"spec": "v2", "redo": "step5"}}
            pipeline.adopt_text(run, state, "step5", json.dumps(
                {"详细分镜剧本": "新导演稿", "重做反馈落实情况": []}, ensure_ascii=False))
            self.assertEqual(state["redo_revision"], 1)
            self.assertEqual(state["steps"]["step5"]["revision"], 1)
            self.assertEqual((attempt / "director.md").read_text(encoding="utf-8"), "新导演稿")
            self.assertEqual(_director(run, state), "新导演稿")
            self.assertTrue(attempt_blocks_new_prepare({"status": "completed", "revision": 0}, 0))
            self.assertFalse(attempt_blocks_new_prepare({"status": "completed", "revision": 0}, 1))
            self.assertFalse(attempt_blocks_new_prepare({"status": "submitted"}, 5))

    def test_v2_interface_payloads(self):
        import run_pipeline as pipeline
        original = {"商品名称": "连体坐垫", "商品详情": "连体坐垫", "创作要求": "演示安装",
                    "搭配要求": "搭配木椅", "制作参数": dict(PRODUCTION)}
        brief = {"客户要求": [{"内容": "演示安装", "类型": "要求", "原文": "演示安装", "来源": "创作要求"}],
                 "搭配要求": [{"内容": "搭配木椅", "来源": "搭配要求"}],
                 "商品事实": [{"内容": "连体坐垫", "原文": "连体坐垫", "来源": "商品详情"}],
                 "图片清单": [{"index": 1, "可见内容": "垫子", "颜色": "深灰", "暂定角色": "商品主体", "置信度": "高"}]}
        product = {"商品": {"名称": "连体坐垫"}, "图片角色": {"搭配参考": [{"对象": "木椅", "图片序号": [2]}]}}
        step0 = pipeline.stage_input("step0", original, {}, spec="v2")
        self.assertEqual(set(step0), {"商品名称", "商品详情", "创作要求", "搭配要求", "是否人脸遮盖"})
        self.assertEqual(step0["商品名称"], "连体坐垫")
        self.assertEqual(step0["是否人脸遮盖"], "否")
        step1 = pipeline.stage_input("step1", original, {"step0": brief}, spec="v2")
        self.assertEqual(step1["客户要求"], brief["客户要求"])
        self.assertEqual(step1["搭配要求"], brief["搭配要求"])
        self.assertEqual(step1["商品名称"], "连体坐垫")
        step2 = pipeline.stage_input("step2", original, {"step0": brief, "step1": product}, spec="v2")
        self.assertEqual(step2["商品事实"], product["商品"])
        self.assertEqual(step2["图片角色"], product["图片角色"])
        self.assertEqual(step2["搭配要求"], brief["搭配要求"])
        self.assertEqual(step2["制作参数"]["视频时长"], PRODUCTION["视频时长"])
        self.assertEqual(pipeline.validate_output("step2", {"本片设定": {}, "本片展示搭配": [], "镜头": [],
                                                          "创作资产补充建议": []},
                                                 prompt_set="anchor/lean/v20261206"), "completed")

    def test_lean_writer_reaches_480p_video_preparation(self):
        from test_matching import MatchingTests, PreparedVideoClient, arrangement
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            run, state, _ = MatchingTests().make_video_fixture(root)
            source = read_json(run / "input.json")
            source["制作参数"]["清晰度"] = "480p"
            save_json(run / "input.json", source)
            production = source["制作参数"]
            production["是否生成音频"] = "是"
            production["主播是否出镜"] = "是"
            save_json(run / "input.json", source)
            host_assets = root / ".agents/skills/ecommerce-hosts/assets.json"
            save_json(host_assets, {"assets": {"Z001-C002-original-image": {"sha256": "a" * 64, "bytes": 1, "kind": "original"}}})
            state["selection"] = {"主播": "Z001", "穿搭": "C002", "场地": "P001"}
            state["production_rules"] = "anchor-four-v1"
            state["prompt_set"] = "lean_20261201"
            state["prompt_policy"] = read_json(ROOT / "prompts/anchor/lean/v20261201/step_final_policy.json")
            state["video_settings"] = video_settings(production)
            state["locked_production"] = {key: production[key] for key in ("视频时长", "清晰度", "画幅", "语音语言")}
            writer = writer_fixture()
            writer["本片设定"]["人物与造型"] = "无人物，商品与搭配物始终同框"
            writer["本片设定"]["场地与光线"] = "P001 明亮房间，窗侧自然光"
            writer["本片设定"]["客户要求落点"] = []
            writer["本片设定"]["配时预算"] = {"准备步骤镜号": [], "客户结果窗口": [
                {"要求": "看清商品与搭配物的组合", "镜号": 1, "开始秒": 10, "结束秒": 15}]}
            writer["本片展示搭配"] = [arrangement()]
            writer["镜头"] = [{"镜号": 1, "开始秒": 0, "结束秒": 15, "作用": "看清组合",
                            "画面": "商品与搭配物从开场即组合好，同一支撑关系保持到片尾。",
                            "口播": [], "其他声画": "",
                            "拍摄": "固定中景保留两物关系，窗侧自然光。",
                            "接续": "组合关系保持至片尾。"}]
            script = ("### 全片设定\n\n15 秒，9:16，480p；P001 房间和窗侧自然光。\n\n"
                      "### 镜头01｜0.00–15.00秒｜看清组合\n\n"
                      "- 画面：商品与搭配物从开场即组合好，同一支撑关系保持到片尾。\n"
                      "- 台词：无台词，无其他声音。\n"
                      "- 拍摄：固定中景保留两物关系，窗侧自然光；组合关系保持至片尾。\n")
            director = {"详细分镜剧本": script, "创作资产补充建议": []}
            self.assertEqual(validate_output("step2", writer, production=production,
                                             prompt_set="lean_20261201"), "completed")
            self.assertEqual(validate_output("step4", director, production=production, writer=writer,
                                             prompt_set="lean_20261201"), "completed")
            save_json(run / "step2/result.json", writer)
            save_json(run / "step2/effective.json", normalize_production(production))
            save_json(run / "step4/result.json", director)
            (run / "step4/director.md").write_text(script, encoding="utf-8")
            config = read_json(root / "config/video_stage.json")
            with contextlib.redirect_stdout(io.StringIO()):
                prepare_video(PreparedVideoClient(config), root, run, state, [1],
                              ROOT / "prompts/common/step_final_视频生成.md", save_json)
            request = read_json(run / state["steps"]["step_final"]["attempt"] / "prepare-request.json")
            self.assertEqual(request["settings"]["resolution"], "480p")
            self.assertIn("参考对象：搭配物", request["userPrompt"])
            self.assertIn("本片用法", request["userPrompt"])
            self.assertIn("本片用法：与目标商品组合展示", request["matching"][0]["说明"])
            self.assertIn("### 镜头01", request["director"])


class V2ChainTests(unittest.TestCase):
    """anchor/lean/v20261206: one mixed pool, grouped references, findings without gates."""

    def context(self):
        return {"images": 3,
                "production": {"视频时长": 10, "清晰度": "480p", "画幅": "9:16", "语音语言": "英文"},
                "product_name": "连体椅子坐垫",
                "rules": "anchor-four-v1",
                "step1": {"图片角色": {"商品参考图": [1, 2],
                                     "搭配参考": [{"对象": "木椅", "用途": "承托商品", "图片序号": [2]}],
                                     "其他": [3]}}}

    def writer(self):
        return {"制作参数调整": {},
                "本片设定": {"主参考图片序号": [1], "参考图说明": [],
                          "配时预算": {"准备步骤镜号": [], "完整流程依据": "",
                                     "客户结果窗口": [{"要求": "看清结果", "镜号": 2,
                                                       "开始秒": 5, "结束秒": 9}]}},
                "本片展示搭配": [{"对象": "木椅", "选择来源": "客户指定", "外观": "原木色",
                               "使用关系": "承托商品", "初始状态": "已就位", "变化安排": "不变",
                               "参考素材": [2], "保持要求": ["全片同一把椅子"]}],
                "镜头": [{"镜号": 1, "开始秒": 0, "结束秒": 4, "作用": "看全貌",
                        "画面": "商品在椅子上", "口播": [], "其他声画": "", "拍摄": "中景", "接续": "保持"},
                       {"镜号": 2, "开始秒": 4, "结束秒": 10, "作用": "看结果",
                        "画面": "商品保持", "口播": [], "其他声画": "", "拍摄": "近景", "接续": "片尾"}],
                "创作资产补充建议": []}

    def test_v2_payloads_carry_only_declared_fields(self):
        import run_pipeline as pipeline
        original = {"商品名称": "连体坐垫", "商品详情": "连体坐垫", "创作要求": "演示安装",
                    "搭配要求": "搭配木椅", "重做反馈": "第二镜太快", "编剧名字": "x",
                    "剧情构想数量": 3, "补充素材生图提示词": "是", "制作参数": dict(PRODUCTION)}
        brief = {"客户要求": [], "搭配要求": [], "商品事实": [], "图片清单": []}
        product = {"商品": {"名称": "连体坐垫"}, "图片角色": {"商品参考图": [1], "搭配参考": [], "其他": []}}
        step0 = pipeline.stage_input("step0", original, {}, spec="v2", matching_refs=[{"素材编号": "matching-01"}])
        self.assertEqual(set(step0), {"商品名称", "商品详情", "创作要求", "搭配要求", "是否人脸遮盖"})
        step1 = pipeline.stage_input("step1", original, {"step0": brief}, spec="v2")
        self.assertEqual(step1["商品名称"], "连体坐垫")
        step2 = pipeline.stage_input("step2", original, {"step0": brief, "step1": product}, spec="v2")
        self.assertEqual(set(step2), {"客户要求", "搭配要求", "商品事实", "图片角色", "主播", "主播基础穿搭",
                                      "拍摄场地", "主播 skill", "场地 skill", "编剧 skill", "制作参数"})
        step4 = pipeline.stage_input("step4", original,
                                     {"step0": brief, "step1": product, "step2": {"本片设定": {}},
                                      "有效制作参数": dict(PRODUCTION)}, spec="v2")
        self.assertEqual(set(step4), {"编剧稿", "商品事实", "制作参数", "导演 skill"})

    def test_review_draft_without_adjustments_keeps_the_adopted_ones(self):
        import run_pipeline as pipeline
        with tempfile.TemporaryDirectory() as folder:
            run = Path(folder)
            (run / "attempts/step2-x").mkdir(parents=True)
            save_json(run / "input.json", {"制作参数": dict(PRODUCTION)})
            state = {"run_id": "ads-00000000000000aa", "stage_chain": {"spec": "v2", "mode": "anchor"},
                     "production_rules": "anchor-four-v1", "video_settings": video_settings(PRODUCTION),
                     "steps": {"step2": {"status": "completed", "attempt": "attempts/step2-x"}}}
            draft = dict(self.writer(), 制作参数调整={"口播量": "适中"})
            pipeline.adopt_text(run, state, "step2", json.dumps(draft, ensure_ascii=False))
            self.assertEqual(read_json(run / state["steps"]["step2"]["effective_production"])["口播量"], "适中")
            revised = {key: value for key, value in self.writer().items() if key != "制作参数调整"}
            pipeline.adopt_text(run, state, "step2", json.dumps(revised, ensure_ascii=False))
            self.assertEqual(read_json(run / state["steps"]["step2"]["effective_production"])["口播量"], "适中")
            self.assertEqual(pipeline.ensure_effective_production(run, state)["口播量"], "适中")

    def test_v2_findings_are_reported_without_blocking(self):
        from lean_contracts import lean_v2_issues
        self.assertEqual(lean_v2_issues("step2", self.writer(), self.context()), [])
        broken = self.writer()
        broken["本片设定"]["主参考图片序号"] = [3]
        broken["本片展示搭配"][0]["参考素材"] = [9]
        broken["镜头"][1]["开始秒"] = 5
        issues = lean_v2_issues("step2", broken, self.context())
        self.assertTrue(any("主参考图片序号 3" in issue for issue in issues))
        self.assertTrue(any("无效图片序号 9" in issue for issue in issues))
        self.assertTrue(any("不连续" in issue for issue in issues))
        locked = self.writer()
        locked["制作参数调整"] = {"清晰度": "720p"}
        self.assertTrue(any("制作参数调整未通过校验" in issue
                            for issue in lean_v2_issues("step2", locked, self.context())))
        step0 = {"商品名称": "改写过的名字", "images": [{"index": 1, "faces": []}, {"index": 2, "faces": []},
                                            {"index": 3, "faces": []}],
                 "客户要求": [], "商品事实": [], "卖点与声明": [], "操作流程": [],
                 "图片清单": [], "搭配要求": [], "疑点": []}
        self.assertTrue(any("商品名称 与客户输入不一致" in issue
                            for issue in lean_v2_issues("step0", step0, self.context())))
        step1 = {"商品": {"名称": ""}, "图片角色": {}, "疑点": []}
        self.assertTrue(any("商品.名称 为空" in issue for issue in lean_v2_issues("step1", step1, self.context())))

    def test_step0_operation_flow_needs_sequence_and_source(self):
        from lean_contracts import lean_v2_issues
        context = {"images": 2, "production": {"视频时长": 10, "清晰度": "480p", "画幅": "9:16", "语音语言": "英文"},
                   "product_name": "连体椅子坐垫", "rules": "anchor-four-v1"}
        good = {"商品名称": "连体椅子坐垫",
                "images": [{"index": 1, "faces": []}, {"index": 2, "faces": []}],
                "客户要求": [{"内容": "演示安装", "类型": "要求", "原文": "演示安装", "来源": "创作要求"}],
                "商品事实": [{"内容": "连体", "原文": "连体", "来源": "商品图:1"}],
                "卖点与声明": [], "操作流程": [
                    {"步骤序号": 1, "操作对象": "弹力带", "动作与路径": "从顶部套过", "操作位置": "靠背",
                     "完成状态": "收紧", "原文": "套过靠背", "来源": "商品详情", "资料缺口": []}],
                "图片清单": [
                    {"index": 1, "可见内容": "坐垫", "颜色": "深灰", "文字": "", "文字置信度": "低",
                     "暂定角色": "商品主体", "置信度": "高"},
                    {"index": 2, "可见内容": "木椅", "颜色": "原木", "文字": "", "文字置信度": "低",
                     "暂定角色": "搭配物", "置信度": "高"}],
                "搭配要求": [{"内容": "木椅", "来源": "创作要求"}], "疑点": []}
        self.assertEqual(lean_v2_issues("step0", good, context), [])
        bad = json.loads(json.dumps(good))
        bad["操作流程"][0]["步骤序号"] = 2
        bad["操作流程"][0]["来源"] = "创作要求"
        bad["商品事实"][0]["来源"] = "商品图:x"
        bad["搭配要求"][0]["来源"] = "商品详情"
        issues = lean_v2_issues("step0", bad, context)
        self.assertTrue(any("步骤序号应为 1" in issue for issue in issues))
        self.assertTrue(any("操作流程 第1项的来源无效" in issue for issue in issues))
        self.assertTrue(any("商品事实 第1项的来源无效" in issue for issue in issues))
        self.assertTrue(any("搭配要求 第1项的来源无效" in issue for issue in issues))

    def test_pool_roles_and_grouped_prompt(self):
        from video_stage import render_user_prompt, v2_pool_roles
        with tempfile.TemporaryDirectory() as folder:
            run = Path(folder)
            for name in ("step0", "step1", "step2"):
                (run / name).mkdir()
            save_json(run / "step0/result.json", {"图片清单": [
                {"index": 1, "可见内容": "深灰坐垫"}, {"index": 2, "可见内容": "坐垫在木椅上"},
                {"index": 3, "可见内容": "一张促销海报"}]})
            save_json(run / "step1/result.json", self.context()["step1"])
            save_json(run / "step2/result.json", self.writer())
            state = {"images": ["inputs/1.jpg", "inputs/2.jpg", "inputs/3.jpg"],
                     "steps": {name: {"status": "completed", "result": f"{name}/result.json"}
                               for name in ("step0", "step1", "step2")}}
            pool, issues = v2_pool_roles(run, state)
            self.assertEqual(issues, [])
            self.assertEqual({row["index"]: row["roles"] for row in pool},
                             {1: ["primary"], 2: ["supplement", "matching"], 3: ["other"]})
            prompt, references = render_user_prompt(
                "{参考素材清单}",
                [{"assetId": "Z001-C002-original-image", "label": "host", "role": "reference_image"},
                 {"assetId": "P002-room-image", "label": "room", "role": "reference_image"}],
                [], pool=pool)
            self.assertIn("@图片2 ：商品主参考。", prompt)
            self.assertIn("@图片3 ：商品补充参考；图里的木椅是本片搭配物。", prompt)
            self.assertIn("@图片4 ：环境参考，不作为商品或搭配依据。", prompt)
            self.assertNotIn("颜色与外观以此为准", prompt)
            self.assertNotIn("原始序号", prompt)
            self.assertEqual([item["label"] for item in references], ["host", "pool", "pool", "pool", "room"])

    def test_primary_image_that_is_also_matching_keeps_the_matching_object(self):
        from video_stage import render_user_prompt
        pool = [{"index": 1, "roles": ["primary", "matching"], "note": "参考对象：木椅。本片用法：承托商品。",
                 "visible": "坐垫在木椅上", "usage": ""}]
        prompt, _ = render_user_prompt(
            "{参考素材清单}",
            [{"assetId": "P002-room-image", "label": "room", "role": "reference_image"}],
            [], pool=pool)
        self.assertIn("商品主参考", prompt)
        self.assertIn("图里的木椅是本片搭配物", prompt)

    def test_back_view_note_does_not_become_front_appearance_reference(self):
        from video_stage import render_user_prompt, v2_pool_roles
        with tempfile.TemporaryDirectory() as folder:
            run = Path(folder)
            for name in ("step0", "step1", "step2"):
                (run / name).mkdir()
            save_json(run / "step0/result.json", {"图片清单": [
                {"index": 1, "可见内容": "坐垫装在木椅上的正面"},
                {"index": 2, "可见内容": "坐垫背面有横带"}]})
            product = self.context()["step1"]
            product["图片角色"]["其他"] = []
            product["图片角色"]["搭配参考"] = []
            product["图片角色"]["商品图说明"] = [
                {"图片序号": 1, "用途": "装椅完成态与正面外观", "限制": ""},
                {"图片序号": 2, "用途": "背面固定结构", "限制": "横带只在背面，正面不出现"}]
            save_json(run / "step1/result.json", product)
            writer = self.writer()
            writer["本片展示搭配"] = []
            writer["本片设定"]["参考图说明"] = [
                {"图片序号": 2, "用途": "重复的背面说明", "限制": "无需再写一次"}]
            save_json(run / "step2/result.json", writer)
            state = {"images": ["inputs/1.jpg", "inputs/2.jpg"],
                     "steps": {name: {"status": "completed", "result": f"{name}/result.json"}
                               for name in ("step0", "step1", "step2")}}
            pool, issues = v2_pool_roles(run, state)
            self.assertEqual(issues, [])
            prompt, _ = render_user_prompt("{参考素材清单}", [], [], pool=pool, require_room=False)
            self.assertIn("@图片1 ：商品主参考；装椅完成态与正面外观。", prompt)
            self.assertIn("@图片2 ：商品补充参考；背面固定结构；横带只在背面，正面不出现。", prompt)
            self.assertNotIn("重复的背面说明", prompt)
            self.assertNotIn("@图片1、@图片2", prompt)

    def test_director_with_speech_in_every_shot_passes_the_three_item_check(self):
        """口播变量曾覆盖导演稿变量，导致第 2 镜起误报缺三项。"""
        from lean_contracts import lean_v2_issues
        writer = self.writer()
        for number, shot in enumerate(writer["镜头"], 1):
            shot["口播"] = [{"文本": f"Line {number}.", "开始秒": shot["开始秒"] + 0.5,
                           "结束秒": shot["结束秒"] - 0.5, "声画方式": "出镜同步"}]
        text = "### 全片设定\n\n测试。\n\n"
        for shot in writer["镜头"]:
            spoken = "；".join(f"{row['开始秒']:.2f}–{row['结束秒']:.2f}秒：{row['文本']}" for row in shot["口播"])
            text += (f"### 镜头{shot['镜号']:02d}｜{shot['开始秒']:.2f}–{shot['结束秒']:.2f}秒｜{shot['作用']}\n\n"
                     f"- 画面：{shot['画面']}\n- 台词：{spoken}\n- 拍摄：{shot['拍摄']}\n\n")
        director = {"详细分镜剧本": text, "创作资产补充建议": []}
        self.assertEqual(lean_v2_issues("step4", director, dict(self.context(), step2=writer)), [])

    def test_budget_findings_are_reported_without_blocking(self):
        from lean_contracts import lean_v2_issues
        writer = self.writer()
        self.assertEqual(lean_v2_issues("step2", writer, self.context()), [])
        broken = self.writer()
        broken["本片设定"]["配时预算"] = {
            "准备步骤镜号": [1, 9],
            "完整流程依据": "",
            "客户结果窗口": [{"要求": "看清结果", "镜号": 1, "开始秒": 1, "结束秒": 99}],
        }
        issues = lean_v2_issues("step2", broken, self.context())
        self.assertTrue(any("无效镜号 9" in issue for issue in issues))
        self.assertTrue(any("超过片长四分之一" in issue for issue in issues))
        self.assertTrue(any("没有落在对应镜头内" in issue for issue in issues))
        self.assertTrue(any("落在准备步骤镜头上" in issue for issue in issues))
        missing = self.writer()
        missing["本片设定"].pop("配时预算")
        self.assertTrue(any("配时预算 不是对象" in issue
                            for issue in lean_v2_issues("step2", missing, self.context())))

    def test_findings_never_raise_on_malformed_replies(self):
        from lean_contracts import lean_v2_issues
        context = self.context()
        broken = self.writer()
        broken["镜头"][0]["口播"] = "不是数组"
        broken["镜头"][1]["口播"] = [{"文本": 123, "开始秒": None, "结束秒": None}]
        self.assertTrue(lean_v2_issues("step2", broken, context))
        director = {"详细分镜剧本": "### 全片设定\n\nx\n\n### 镜头01｜0.00–10.00 秒｜y\n\n"
                                   "- 画面：a\n- 台词：b\n- 拍摄：c\n",
                    "创作资产补充建议": []}
        writer = self.writer()
        writer["镜头"][0]["口播"] = [{"文本": 5, "开始秒": None, "结束秒": "x"}]
        self.assertTrue(lean_v2_issues("step4", director, dict(context, step2=writer)))
        self.assertTrue(lean_v2_issues("step0", {"images": [1, 2], "图片清单": "x"}, context))
        self.assertTrue(lean_v2_issues("step2", None, context))

    def test_pool_roles_report_unusable_references(self):
        from video_stage import v2_pool_roles
        with tempfile.TemporaryDirectory() as folder:
            run = Path(folder)
            for name in ("step0", "step1", "step2"):
                (run / name).mkdir()
            save_json(run / "step0/result.json", {"图片清单": []})
            save_json(run / "step1/result.json", self.context()["step1"])
            writer = self.writer()
            writer["本片设定"]["主参考图片序号"] = []
            writer["本片展示搭配"][0]["参考素材"] = [3, "x"]
            save_json(run / "step2/result.json", writer)
            state = {"images": ["inputs/1.jpg", "inputs/2.jpg", "inputs/3.jpg"],
                     "steps": {name: {"status": "completed", "result": f"{name}/result.json"}
                               for name in ("step0", "step1", "step2")}}
            pool, issues = v2_pool_roles(run, state)
            self.assertTrue(any("主参考图片序号" in issue for issue in issues))
            self.assertTrue(any("不在 step1 图片角色.搭配参考" in issue for issue in issues))
            self.assertTrue(any("无效图片序号" in issue for issue in issues))
            self.assertEqual(pool[0]["roles"], ["primary"])


if __name__ == "__main__":
    unittest.main()
