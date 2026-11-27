import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from dsh_web import DshError, DshWeb
from input_stage import validate_face_result
from video_stage import prepare_video, render_user_prompt, selected_creative_assets
from production import LOCKED_FIELDS, effective_production, locked_production, validate_writer_speech, video_settings
from run_pipeline import (latest_text, read_json, require_previous, save_json,
                          stage_input, strict_json, validate_output, wait_and_save,
                          load_stage_models, model_for_stage, require_available_models,
                          select_stage_model, load_case, prepare_workspace, write_run_index,
                          customer_sources, validate_customer_provenance, ensure_locked_snapshot,
                          input_fingerprint)


class PipelineTests(unittest.TestCase):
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
                if method == "model":
                    return {"selected": {k: v for k, v in args.items() if k != "sessionId"}}
                raise AssertionError(method)
            def request(self, method, request):
                calls.append(method)
                if method == "session/create":
                    self_outer.assertEqual(Path(request["cwd"]).parent.name, request["sessionId"])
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
            case = base / "cases/example"
            case.mkdir(parents=True)
            save_json(case / "input.json", {"制作参数": {"视频时长": 15, "画幅": "9:16", "清晰度": "720p", "是否生成音频": True, "主播是否穿戴": "是", "语音语言": "英文", "主播是否口播": "是", "画风": "真人感", "全片听感": "现场听感"}, "创作要求": "", "商品详情": "", "补充文件": []})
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
            self.assertFalse((base / ".tmp").exists())
            self.assertNotIn("session/prompt", calls)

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
        for stage in ["00", "01", "02", "03"]:
            select_stage_model(Client(), state, stage)
        self.assertEqual([args["sessionId"] for _, args, _ in calls], ["same-session"] * 4)
        self.assertEqual([args["reasoningEffort"] for _, args, _ in calls], ["high", "high", "high", "high"])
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
        host = {"assets": {"Z001-C001-look-image": {"kind": "lineart"},
                           "Z001-C002-look-image": {"kind": "masked_photo"}, "Z001-voice-audio": {}}}
        location = {"assets": {"P001-room-image": {}}}
        writer = {"本片创作基础": {"主播": {"编号": "Z001", "是否启用": "是"},
                                   "基础穿搭": {"编号": "C001", "归属主播编号": "Z001", "是否启用": "是"},
                                   "场地": {"编号": "P001"}},
                  "口播字幕与配时": {"口播全文": "Hello"}}
        self.assertEqual([x["assetId"] for x in selected_creative_assets(writer, host, location)],
                         ["Z001-C001-look-image", "P001-room-image", "Z001-voice-audio"])
        writer["本片创作基础"]["基础穿搭"]["编号"] = "C002"
        self.assertEqual([x["assetId"] for x in selected_creative_assets(writer, host, location)],
                         ["Z001-C002-look-image", "P001-room-image", "Z001-voice-audio"])
        writer["本片创作基础"]["基础穿搭"]["归属主播编号"] = "Z002"
        with self.assertRaises(DshError):
            selected_creative_assets(writer, host, location)

    def test_locked_video_settings_and_effective_production(self):
        original = {"视频时长": 15, "画幅": "9:16", "清晰度": "720p", "是否生成音频": True, "主播是否穿戴": "是", "语音语言": "英文", "主播是否口播": "是", "画风": "真人感", "全片听感": "现场听感", "语言": "英文"}
        self.assertEqual(video_settings(original)["generate_audio"], True)
        effective = effective_production(original, {"语言": "中文"})
        self.assertEqual(effective["语言"], "中文")
        self.assertEqual(original["语言"], "英文")
        ensure_locked_snapshot({"locked_production": locked_production(original)}, {"制作参数": original})
        with self.assertRaises(DshError):
            ensure_locked_snapshot({"locked_production": locked_production(original)},
                                   {"制作参数": {**original, "画风": "卡通"}})
        snapshot = {"制作参数": original, "创作要求": "先整体后细节"}
        ensure_locked_snapshot({"input_sha256": input_fingerprint(snapshot)}, snapshot)
        with self.assertRaises(DshError):
            ensure_locked_snapshot({"input_sha256": input_fingerprint(snapshot)},
                                   {**snapshot, "创作要求": "改为先细节后整体"})
        for changes in ({key: "changed"} for key in LOCKED_FIELDS):
            with self.assertRaises(DshError):
                effective_production(original, changes)
        for changes in ({"新字段": "值"}, {"语言": 1}):
            with self.assertRaises(DshError):
                effective_production(original, changes)
        for broken in ({**original, "画幅": []}, {**original, "清晰度": []}, {**original, "视频时长": True}):
            with self.assertRaises(DshError):
                video_settings(broken)
        for broken in ({**original, "主播是否穿戴": []}, {**original, "主播是否口播": []},
                       {**original, "全片听感": []}):
            with self.assertRaises(DshError):
                locked_production(broken)
        with self.assertRaises(DshError):
            locked_production({**original, "是否生成音频": False})
        validate_writer_speech(original, {"口播字幕与配时": {"口播全文": "Look at the shoes."}})
        with self.assertRaises(DshError):
            validate_writer_speech(original, {"口播字幕与配时": {"口播全文": ""}})
        with self.assertRaises(DshError):
            validate_writer_speech({**original, "主播是否口播": "否"},
                                   {"口播字幕与配时": {"口播全文": "Look at the shoes."}})
        with self.assertRaises(DshError):
            validate_writer_speech({**original, "声音模式": "全静音"},
                                   {"口播字幕与配时": {"口播全文": "Look at the shoes."}})
        with self.assertRaises(DshError):
            validate_writer_speech({**original, "主播是否口播": "否", "是否生成音频": False},
                                   {"口播字幕与配时": {"口播全文": "", "其他声音": [{"类型": "动作音"}]}})

    def test_00_conflict_and_stage_handoff(self):
        production = {"视频时长": 10, "画幅": "9:16", "清晰度": "720p", "是否生成音频": True, "主播是否穿戴": "是", "语音语言": "英文", "主播是否口播": "是", "画风": "真人感", "全片听感": "现场听感", "语言": "英文"}
        original = {"创作要求": "15秒，但参考脚本只借节奏", "商品详情": "深棕色鞋面", "补充文件": [{"来源": "说明书", "文本": "牛皮鞋面"}], "制作参数": production}
        brief = {"图片文字": [{"index": 1, "文本": "深棕色", "读取置信度": "高"}],
                 "商品资料": [{"内容": "牛皮鞋面", "来源": "补充文件:说明书"}],
                 "创作要求": [{"内容": "做15秒视频", "来源": "创作要求"}],
                 "客户表达重点": [],
                 "创作参考": [{"来源": "创作要求", "原文": "先看整体再看细节", "借鉴范围": "只借节奏", "固定内容": []}],
                 "疑点与冲突": []}
        self.assertEqual(stage_input("00", original, {})["制作参数"], locked_production(production))
        self.assertEqual(validate_output("00", {"状态": "不正常", "问题": ["已选10秒，客户要求15秒"], "images": [], "客户信息整理": brief}), "blocked")
        self.assertEqual(validate_output("00", {"状态": "正常", "问题": [], "images": [{"index": 1, "faces": []}], "客户信息整理": brief}), "completed")
        with self.assertRaises(DshError):
            validate_output("00", {"状态": "不正常", "问题": [], "images": [], "客户信息整理": brief})
        results = {"00": {"客户信息整理": brief}, "01": {"商品": "资料"}, "02": {"编剧": "正文"}, "有效制作参数": effective_production(production, {"语言": "中文"})}
        self.assertEqual(stage_input("01", original, results)["补充文件"], original["补充文件"])
        self.assertEqual(stage_input("01", original, results)["客户信息整理"], brief)
        self.assertNotIn("创作要求", stage_input("02", original, results))
        self.assertNotIn("补充文件", stage_input("02", original, results))
        self.assertEqual(stage_input("02", original, results)["客户信息整理"], brief)
        self.assertEqual(stage_input("03", original, results)["制作参数"]["语言"], "中文")
        self.assertEqual(stage_input("03", original, results)["主播 skill"], "ecommerce-hosts")
        self.assertEqual(stage_input("03", original, results)["场地 skill"], "ecommerce-locations")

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
        self.assertEqual(stage_input("02", {"制作参数": {}}, {"00": {"客户信息整理": brief}, "01": {}})["客户信息整理"]["创作参考"][0]["原文"], "先整体再细节")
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
        self.assertIn("图片2、图片3：拍摄场地", prompt)
        self.assertIn("图片4、图片5：选中商品", prompt)
        self.assertIn("音频1：对应主播", prompt)
        self.assertEqual([x["assetId"] for x in references], [x["assetId"] for x in assets] + ["product-02", "product-03"])
        self.assertNotIn(".png", prompt)

    def test_04_prepare_uses_run_settings_and_records_numbered_media(self):
        import hashlib
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run = root / "runs" / "ads-0123456789abcdef"
            (run / "attempts" / "02").mkdir(parents=True)
            (run / "attempts" / "03").mkdir(parents=True)
            (run / "inputs").mkdir()
            (root / "config").mkdir()
            save_json(root / "config" / "video_stage.json", {"provider": "volcengine-ark", "model": "seedance-test", "tosBucket": "test-bucket"})
            for name, asset_id in (("ecommerce-hosts", "Z001-C002-look-image"), ("ecommerce-locations", "P001-room-image")):
                directory_path = root / ".agents" / "skills" / name
                directory_path.mkdir(parents=True)
                kind = "masked_photo" if name == "ecommerce-hosts" else "room"
                save_json(directory_path / "assets.json", {"assets": {asset_id: {"sha256": "a" * 64, "bytes": 1, "kind": kind}}})
            original = {"视频时长": 10, "画幅": "9:16", "清晰度": "480p", "是否生成音频": False}
            save_json(run / "input.json", {"制作参数": original})
            save_json(run / "attempts" / "02" / "effective-production.json", original)
            save_json(run / "attempts" / "02" / "result.json", {
                "本片创作基础": {"主播": {"编号": "Z001", "是否启用": "是"},
                                   "基础穿搭": {"编号": "C002", "归属主播编号": "Z001", "是否启用": "是"},
                                   "场地": {"编号": "P001"}},
                "口播字幕与配时": {"口播全文": ""}})
            (run / "attempts" / "03" / "director.md").write_text("导演正文")
            product = run / "inputs" / "product.png"
            product.write_bytes(b"image")
            prompt_file = root / "04.md"
            prompt_file.write_text("将图片{主播图片编号}转换为真人。\n{参考素材清单}")
            state = {"run_id": run.name, "session_id": "same-session",
                     "video_settings": video_settings(original), "images": ["inputs/product.png"],
                     "effective_images": ["inputs/product.png"], "steps": {
                         "02": {"result": "attempts/02/result.json", "effective_production": "attempts/02/effective-production.json"},
                         "03": {"status": "completed", "attempt": "attempts/03"}}}
            receipt = {"asset_id": "product-01", "sha256": hashlib.sha256(b"image").hexdigest(), "bytes": 5}
            class Client:
                def rpc(self, method, request, **kwargs):
                    if method == "video/health":
                        return {"tosBucket": "test-bucket"}
                    self_outer.assertEqual(method, "video/prepare")
                    self_outer.assertEqual(request["settings"], video_settings(original))
                    self_outer.assertIn("将图片1转换为真人", request["userPrompt"])
                    return {"provider": "volcengine-ark", "model": "seedance-test", "settings": request["settings"],
                            "assets": [{"assetId": "Z001-C002-look-image", "sha256": "a" * 64, "bytes": 1, "source": "dsh-installed-skill"},
                                       {"assetId": "P001-room-image", "sha256": "a" * 64, "bytes": 1, "source": "dsh-installed-skill"},
                                       {"assetId": "product-01", "sha256": receipt["sha256"], "bytes": 5, "source": "client-upload"}]}
            self_outer = self
            with patch("video_stage._upload_product", return_value=receipt), patch("builtins.print"):
                prepare_video(Client(), root, run, state, [1], prompt_file, save_json)
            attempt = run / state["steps"]["04"]["attempt"]
            mapping = read_json(attempt / "media-map.json")["references"]
            self.assertEqual([(x["medium"], x["number"]) for x in mapping], [("图片", 1), ("图片", 2), ("图片", 3)])
            self.assertTrue((attempt / "prompt.txt").read_text().startswith("【完整导演稿；本片创作依据】\n\n导演正文"))
            self.assertEqual(read_json(attempt / "prepare-request.json")["settings"]["duration"], 10)
            save_json(run / "input.json", {"制作参数": original, "主播 skill": "custom-hosts"})
            with self.assertRaises(DshError):
                prepare_video(Client(), root, run, state, [1], prompt_file, save_json)

    def test_unavailable_model_fails_before_any_request(self):
        with self.assertRaises(DshError):
            require_available_models({"groups": []}, {"01": {"provider": "p", "model": "m", "reasoning_effort": "low"}})

    def test_malformed_stage_schedule_fails_before_any_request(self):
        with tempfile.TemporaryDirectory() as directory:
            p = Path(directory) / "models.json"
            save_json(p, {"01": {"model": "only-one"}})
            with self.assertRaises(DshError):
                load_stage_models(p)

    def test_later_stage_consumes_new_result_not_stale_input(self):
        source = {"创作要求": "保持台词", "制作参数": {"视频时长": 15}, "商品理解": {"旧": True}, "编剧稿": {"旧": True}}
        fresh = {"00": {"客户信息整理": {"图片文字": [], "商品资料": [], "创作要求": [], "客户表达重点": [], "创作参考": [], "疑点与冲突": []}},
                 "01": {"商品": "新"}, "02": {"剧情": "新"}}
        writer = stage_input("02", source, fresh)
        director = stage_input("03", source, fresh)
        self.assertEqual(writer["商品理解"], fresh["01"])
        self.assertNotIn("编剧稿", writer)
        self.assertNotIn("创作要求", writer)
        self.assertEqual(director["编剧稿"], fresh["02"])
        self.assertNotIn("创作要求", director)
        self.assertEqual(source["制作参数"], director["制作参数"])

    def test_stage_gate_rejects_failed_or_unrun_previous_step(self):
        for status in ("blocked", "submitted"):
            with self.assertRaises(DshError):
                require_previous({"steps": {"00": {"status": "completed"}, "01": {"status": status}}}, "02")
        with self.assertRaises(DshError):
            require_previous({"steps": {"00": {"status": "completed"}}}, "02")
        require_previous({"steps": {"00": {"status": "completed"}, "01": {"status": "completed"}}}, "02")
        with self.assertRaises(DshError):
            require_previous({"steps": {}}, "01")
        require_previous({"steps": {"00": {"status": "completed"}}}, "01")

    def test_bad_json_is_not_silently_repaired(self):
        for text in ['{"状态":"正常","状态":"不正常"}', '{"value":NaN}', '{"a":1,}']:
            with self.assertRaises(DshError):
                strict_json(text)
        # Fenced JSON is unwrapped but still goes through every strict check.
        self.assertEqual(strict_json('```json\n{"ok": 1}\n```'), {"ok": 1})
        with self.assertRaises(DshError):
            strict_json('```\n{"a":1,"a":2}\n```')

    def test_abnormal_results_block_downstream(self):
        self.assertEqual(validate_output("03", {"状态": "不正常", "阻断原因": ["缺编剧稿"]}), "blocked")
        with self.assertRaises(DshError):
            validate_output("03", {"详细分镜剧本": "", "创作资产补充建议": []})
        with self.assertRaises(DshError):
            validate_output("03", {"详细分镜剧本": "正文", "创作资产补充建议": [None]})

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

    def test_collect_uses_same_session_without_prompt_resubmission(self):
        class FakeClient:
            def __init__(self):
                self.calls = []
            def request(self, method, request, **kwargs):
                self.calls.append((method, request))
                self_outer.assertEqual(method, "session/wait")
                return {"reason": "idle", "output": {"records": [{"event": {"data": {"content": [
                    {"type": "text", "text": json.dumps({"详细分镜剧本": "已完成", "创作资产补充建议": []})}
                ]}}}]}}
        self_outer = self
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "attempts" / "03").mkdir(parents=True)
            state = {"session_id": "same-session", "steps": {"03": {"attempt": "attempts/03", "after_seq": 12, "status": "submitted"}}}
            client = FakeClient()
            with patch("run_pipeline.get_history", return_value=[{"type": "turn/end", "data": {"reason": {"kind": "completed"}}}]):
                wait_and_save(client, root, state, "03", 1)
            self.assertEqual(state["steps"]["03"]["status"], "completed")
            self.assertTrue(all(request["sessionId"] == "same-session" for _, request in client.calls))


if __name__ == "__main__":
    unittest.main()
