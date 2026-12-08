"""Direct text backend: step0 must produce the same artifacts as the DSH path."""
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import direct_llm
import direct_stage
import run_pipeline
from dsh_web import DshError

FIXTURE = ROOT / "runs" / "ads-f62fd1b7397f42b5"

STEP0_REPLY = {
    "状态": "正常",
    "问题": [],
    "images": [{"index": 1, "文字": "", "置信度": "高"}],
    "matching_images": [],
    "客户信息整理": {"商品资料": [], "创作要求": []},
}


class FakeClient:
    def __init__(self, reply=None):
        self.reply = reply or json.dumps(STEP0_REPLY, ensure_ascii=False)
        self.calls = []

    def generate(self, **kwargs):
        self.calls.append(kwargs)
        return {
            "text": self.reply,
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            "model": kwargs["model"],
            "finish_reason": "stop",
        }

    def close(self):
        pass


class DirectStageTests(unittest.TestCase):
    def prepare(self, folder: str) -> tuple[Path, dict]:
        run = Path(folder) / "run"
        shutil.copytree(FIXTURE, run)
        state = run_pipeline.read_json(run / "state.json")
        state["prompt_set"] = "anchor/lean/v20261201"
        state["stage_chain"] = None
        state["steps"] = {}
        state.pop("effective_images", None)
        run_pipeline.save_json(run / "state.json", state)
        return run, state

    def test_step0_writes_attempt_artifacts_and_state(self):
        with tempfile.TemporaryDirectory() as folder:
            run, state = self.prepare(folder)
            client = FakeClient()
            with patch.object(direct_stage, "create_direct_client", return_value=client):
                direct_stage.run_direct_stage(run, state, "step0")

            step = state["steps"]["step0"]
            self.assertEqual(step["status"], "completed")
            attempt = run / step["attempt"]
            for name in ("system.md", "input.json", "model.json", "raw.txt", "result.json", "image-manifest.json"):
                self.assertTrue((attempt / name).is_file(), name)

            saved = json.loads((attempt / "result.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["状态"], "正常")
            self.assertEqual(state["effective_images"], state["images"])

            sent = client.calls[0]
            self.assertEqual(sent["reasoning_effort"], state["stage_models"]["step0"]["reasoning_effort"])
            self.assertEqual(sent["model"], state["stage_models"]["step0"]["model"])
            expected_images = len(state["images"]) + len(state.get("matching_images") or [])
            self.assertEqual(len(sent["images"]), expected_images)
            self.assertEqual((attempt / "user-prompt.txt").read_text(encoding="utf-8"), sent["user_text"])

    def test_missing_credentials_does_not_mark_request_as_sent(self):
        with tempfile.TemporaryDirectory() as folder:
            run, state = self.prepare(folder)
            with patch.object(direct_stage, "create_direct_client", side_effect=direct_llm.DirectError("missing key")):
                with self.assertRaises(direct_llm.DirectError):
                    direct_stage.run_direct_stage(run, state, "step0")
            self.assertNotIn("step0", state["steps"])
            self.assertNotIn("step0", run_pipeline.read_json(run / "state.json")["steps"])

    def test_writer_draft_exists_before_automatic_review(self):
        with tempfile.TemporaryDirectory() as folder:
            run, state = self.prepare(folder)
            for stage in ("step0", "step1"):
                attempt = run / "attempts" / stage
                attempt.mkdir(parents=True, exist_ok=True)
                run_pipeline.save_json(attempt / "result.json", {})
                state["steps"][stage] = {"status": "completed", "attempt": str(attempt.relative_to(run)),
                                          "result": str((attempt / "result.json").relative_to(run))}
            state["review_stages"] = ["step2"]
            state["workflow_mode"] = "review-once"
            writer, review = FakeClient('{"制作参数调整":{}}'), FakeClient('{"制作参数调整":{}}')
            with patch.object(direct_stage, "create_direct_client", side_effect=[writer, review]):
                direct_stage.run_direct_stage(run, state, "step2")
            self.assertEqual(state["steps"]["step2"]["review"]["status"], "completed")
            self.assertIn("稿件文本", review.calls[0]["user_text"])
            self.assertIn("制作参数调整", review.calls[0]["user_text"])

    def test_unsupported_stage_is_refused_explicitly(self):
        with tempfile.TemporaryDirectory() as folder:
            run, state = self.prepare(folder)
            with self.assertRaises(DshError) as caught:
                direct_stage.run_direct_stage(run, state, "step_final")
            self.assertIn("direct", str(caught.exception))

    def test_second_submission_is_refused(self):
        with tempfile.TemporaryDirectory() as folder:
            run, state = self.prepare(folder)
            with patch.object(direct_stage, "create_direct_client", return_value=FakeClient()):
                direct_stage.run_direct_stage(run, state, "step0")
                with self.assertRaises(DshError):
                    direct_stage.run_direct_stage(run, state, "step0")


class SkillContextTests(unittest.TestCase):
    """Direct runs inject the profiles DSH would have opened with tools."""

    def state(self):
        return {
            "prompt_set": "anchor/lean/v20261201",
            "stage_chain": {"mode": "anchor"},
            "selection": {"主播": "Z001", "穿搭": "C002", "场地": "P001"},
        }

    def test_step2_injects_host_outfit_location_and_writer_skill(self):
        text = direct_stage._skill_context(self.state(), "step2")
        self.assertIn("主播档案（Z001）", text)
        self.assertIn("主播基础穿搭档案（Z001/C002）", text)
        self.assertIn("拍摄场地档案（P001）", text)
        self.assertIn("编剧 Skill", text)
        self.assertIn("已预加载的 Skill 与档案正文", text)

    def test_step4_injects_director_skill_methods_and_example(self):
        text = direct_stage._skill_context(self.state(), "step4")
        self.assertIn("导演 Skill", text)
        self.assertIn("director-methods.md", text)
        self.assertIn("director-examples.md", text)
        self.assertIn("已预加载的导演 Skill 正文", text)
        self.assertIn("无法再读取任何其他文件", text)
        self.assertNotIn("主播档案", text)
        self.assertNotIn("拍摄场地档案", text)

    def test_enhance_mode_skips_host_profiles(self):
        state = self.state()
        state["prompt_set"] = "anchor/enhance/v20261201"
        state["stage_chain"] = {"mode": "enhance"}
        text = direct_stage._skill_context(state, "step2")
        self.assertNotIn("主播档案", text)
        self.assertIn("编剧 Skill", text)

    def test_step0_has_no_skill_context(self):
        self.assertEqual(direct_stage._skill_context(self.state(), "step0"), "")

    def test_user_text_puts_skill_context_before_payload(self):
        text = direct_stage._compose_user_text({"a": 1}, "### 档案\n正文", "step2")
        self.assertLess(text.index("### 档案"), text.index("本阶段业务输入"))
        self.assertIn("直接输出本阶段要求的 JSON", text)

    def test_step4_closing_forbids_extra_keys(self):
        text = direct_stage._compose_user_text({"a": 1}, "", "step4")
        self.assertIn("详细分镜剧本", text)
        self.assertIn("创作资产补充建议", text)
        self.assertIn("严禁输出", text)


class V1208ContextTests(unittest.TestCase):
    def state(self, outfit="C003", location="P001"):
        return {"prompt_set": "anchor/lean/v20261208", "stage_chain": {"mode": "anchor"},
                "selection": {"主播": "Z001", "穿搭": outfit, "场地": location}}

    def test_selected_descriptions_and_methods_without_cases(self):
        text = direct_stage._skill_context(self.state(), "step2")
        for expected in ("Z001/C003", "蓝灰色细横纹短袖连衣裙", "裸粉色后带细跟鞋", "P001",
                         "室内灯具处于关闭状态", "未试听", "goal-to-choice", "process-to-result",
                         "information-sharing", "没有文件工具"):
            self.assertIn(expected, text)
        for omitted in ("细腻的局部例子", "table-color-choice", "定妆参考图构图", "SKILL.md",
                        "资产标识", "## 二、整套匹配参考"):
            self.assertNotIn(omitted, text)
        self.assertLess(len(text), 8000)

    def test_all_profile_combinations_resolve(self):
        for outfit in ("C001", "C002", "C003"):
            for location in ("P001", "P002"):
                with self.subTest(outfit=outfit, location=location):
                    text = direct_stage._skill_context(self.state(outfit, location), "step2")
                    self.assertIn(f"Z001/{outfit}", text)
                    self.assertIn(f"场地档案（{location}）", text)

    def test_director_and_other_stages_have_no_external_context(self):
        for stage in ("step0", "step1", "step4", "step5"):
            self.assertEqual(direct_stage._skill_context(self.state(), stage), "")

    def test_unknown_or_missing_profile_is_explicit(self):
        with self.assertRaisesRegex(DshError, "没有所选档案映射"):
            direct_stage._skill_context(self.state("C999"), "step2")
        with tempfile.TemporaryDirectory() as folder, patch.object(run_pipeline, "ROOT", Path(folder)):
            with self.assertRaisesRegex(DshError, "缺少正文"):
                direct_stage._skill_context(self.state(), "step2")

    def test_profile_section_changes_are_not_silent(self):
        from skill_loader import _extract_sections
        with self.assertRaisesRegex(ValueError, "缺少章节"):
            _extract_sections("## 新标题\n正文", ("## 原标题",), Path("profile.md"))
        with self.assertRaisesRegex(ValueError, "章节为空"):
            _extract_sections("## 标题\n\n## 后文\n正文", ("## 标题",), Path("profile.md"))


class VideoClientRoutingTests(unittest.TestCase):
    """Direct backend must not need a DSH client for the YY video route."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "config").mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def write_config(self, provider):
        run_pipeline.save_json(self.root / "config/video_stage.json", {"provider": provider, "video_profile": provider})

    def test_direct_mode_drops_client_for_yy(self):
        self.write_config("yy")
        with patch.object(run_pipeline, "ROOT", self.root), patch.dict(os.environ, {"TEXT_BACKEND": "direct"}):
            self.assertEqual(run_pipeline.video_provider(), "yy")
            self.assertIsNone(run_pipeline.video_client("dsh-client"))

    def test_direct_mode_refuses_ark_video(self):
        self.write_config("volcengine-ark")
        with patch.object(run_pipeline, "ROOT", self.root), patch.dict(os.environ, {"TEXT_BACKEND": "direct"}):
            with self.assertRaises(DshError):
                run_pipeline.video_client("dsh-client")

    def test_dsh_mode_keeps_client(self):
        self.write_config("yy")
        with patch.object(run_pipeline, "ROOT", self.root), patch.dict(os.environ, {"TEXT_BACKEND": "dsh"}):
            self.assertEqual(run_pipeline.video_client("dsh-client"), "dsh-client")


class InitGuardTests(unittest.TestCase):
    """A direct run must be refused at init when the video route needs DSH."""

    def test_init_refuses_ark_video(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "config").mkdir()
            run_pipeline.save_json(root / "config/video_stage.json", {"provider": "volcengine-ark"})
            with patch.object(run_pipeline, "ROOT", root), patch.dict(os.environ, {"TEXT_BACKEND": "direct"}):
                with self.assertRaises(DshError) as caught:
                    run_pipeline.main(["init", "--input", "missing.json"])
                self.assertIn("YY", str(caught.exception))


class DirectRequestTests(unittest.TestCase):
    def test_ark_serializes_effort_and_keeps_system_separate(self):
        response = {"choices": [{"message": {"content": '{"ok":true}'}, "finish_reason": "stop"}]}
        with patch.object(direct_llm, "_client"), patch.object(direct_llm.ArkClient, "_post", return_value=response) as post:
            client = direct_llm.ArkClient(api_key="test-only")
            self.assertGreaterEqual(client.timeout, 600)
            for effort in ("high", "off"):
                client.generate(model="deepseek-v4-1-flash-261017", system_instruction="系统", user_text="输入",
                                reasoning_effort=effort)
                body = post.call_args.args[2]
                self.assertEqual(body["messages"][0], {"role": "system", "content": "系统"})
                self.assertEqual(body["thinking"]["type"], "enabled" if effort == "high" else "disabled")
                if effort == "high":
                    self.assertEqual(body["reasoning_effort"], "high")
                else:
                    self.assertNotIn("reasoning_effort", body)

    def test_gemini_serializes_effort_and_excludes_thought_parts(self):
        response = {"candidates": [{"content": {"parts": [
            {"text": "摘要", "thought": True}, {"text": '{"ok":true}'}]}, "finishReason": "STOP"}]}
        with patch.object(direct_llm, "_client"), patch.object(direct_llm.GeminiClient, "_post", return_value=response) as post:
            client = direct_llm.GeminiClient(api_key="test-only")
            for model, requested, expected in (("gemini-3.1-pro-preview", "high", "high"),
                                                ("gemini-3.8-flash", "medium", "medium"),
                                                ("gemini-3.8-flash", "off", "low")):
                with self.subTest(model=model, requested=requested):
                    reply = client.generate(model=model, system_instruction="系统", user_text="输入",
                                            reasoning_effort=requested)
                    body = post.call_args.args[2]
                    self.assertEqual(body["generationConfig"]["thinkingConfig"], {"thinkingLevel": expected.upper()})
                    self.assertEqual(body["systemInstruction"]["parts"], [{"text": "系统"}])
                    self.assertEqual(reply["effective_reasoning_effort"], expected)
                    self.assertEqual(reply["text"], '{"ok":true}')

    def test_unknown_provider_does_not_fall_through_to_google(self):
        with self.assertRaisesRegex(direct_llm.DirectError, "Unsupported direct provider"):
            direct_llm.create_direct_client("unknown-provider")


class ModelScheduleTests(unittest.TestCase):
    """Direct runs must pick model ids that match the provider they call."""

    def test_direct_google_uses_google_schedule(self):
        with patch.dict(os.environ, {"TEXT_BACKEND": "direct", "DIRECT_PROVIDER": "google"}):
            name = run_pipeline.default_model_file("anchor/lean/v20261201").name
            self.assertEqual(name, "stage_models_lean_google.json")

    def test_direct_ark_uses_ark_schedule(self):
        with patch.dict(os.environ, {"TEXT_BACKEND": "direct", "DIRECT_PROVIDER": "volcengine-ark"}):
            self.assertEqual(run_pipeline.default_model_file("anchor/lean/v20261201").name, "stage_models_lean.json")

    def test_dsh_keeps_shared_schedule(self):
        with patch.dict(os.environ, {"TEXT_BACKEND": "dsh", "DIRECT_PROVIDER": "google"}):
            self.assertEqual(run_pipeline.default_model_file("anchor/lean/v20261201").name, "stage_models_lean.json")

    def test_google_schedule_names_google_models(self):
        import json as _json
        schedule = _json.loads((ROOT / "config/stage_models_lean_google.json").read_text(encoding="utf-8"))
        self.assertEqual({row["provider"] for row in schedule.values()}, {"google"})
        self.assertTrue(all("gemini" in row["model"] for row in schedule.values()))


class ReviewResilienceTests(unittest.TestCase):
    """A broken review must keep the draft, like the DSH path does."""

    def make_run(self, folder):
        run = Path(folder) / "run"
        (run / "attempts" / "step2-x").mkdir(parents=True)
        run_pipeline.save_json(run / "attempts/step2-x/result.json", {"状态": "正常"})
        state = {"run_id": "ads-test", "prompt_set": "anchor/lean/v20261201",
                 "stage_models": {"review": {"provider": "volcengine-ark", "model": "m", "reasoning_effort": "off"}},
                 "steps": {"step2": {"status": "completed", "attempt": "attempts/step2-x",
                                     "result": "attempts/step2-x/result.json"}}}
        run_pipeline.save_json(run / "state.json", state)
        return run, state

    def test_network_failure_keeps_draft(self):
        class Broken:
            def generate(self, **kwargs):
                raise direct_llm.DirectError("boom")

            def close(self):
                pass

        with tempfile.TemporaryDirectory() as folder:
            run, state = self.make_run(folder)
            with patch.object(direct_stage, "create_direct_client", return_value=Broken()), \
                    patch.object(direct_stage.rp, "prompt_dir_for", return_value=ROOT / "prompts/anchor/lean/v20261201"), \
                    patch.object(direct_stage.rp, "review_input", return_value={}):
                direct_stage.run_direct_review(run, state, "step2")
            review = state["steps"]["step2"]["review"]
            self.assertEqual(review["status"], "completed")
            self.assertIn("保留初稿", review["error"])
            self.assertEqual(state["steps"]["step2"]["result"], "attempts/step2-x/result.json")

    def test_non_json_review_keeps_draft(self):
        class Garbage:
            def generate(self, **kwargs):
                return {"text": "这不是 JSON", "model": "m", "usage": {}, "finish_reason": "stop"}

            def close(self):
                pass

        with tempfile.TemporaryDirectory() as folder:
            run, state = self.make_run(folder)
            with patch.object(direct_stage, "create_direct_client", return_value=Garbage()), \
                    patch.object(direct_stage.rp, "prompt_dir_for", return_value=ROOT / "prompts/anchor/lean/v20261201"), \
                    patch.object(direct_stage.rp, "review_input", return_value={}):
                direct_stage.run_direct_review(run, state, "step2")
            review = state["steps"]["step2"]["review"]
            self.assertIn("保留初稿", review["error"])
            self.assertEqual(state["steps"]["step2"]["result"], "attempts/step2-x/result.json")


class DirectInitTests(unittest.TestCase):
    """Direct mode must be able to initialize without any DSH server."""

    def test_init_writes_google_schedule_and_local_skills(self):
        import contextlib
        import io

        with tempfile.TemporaryDirectory() as folder:
            runs = Path(folder) / "runs"
            env = {
                "TEXT_BACKEND": "direct",
                "DIRECT_PROVIDER": "google",
                "RUNS_DIR": str(runs),
                "ASSETS_CACHE_DIR": str(Path(folder) / "cache"),
            }
            with patch.dict(os.environ, env), contextlib.redirect_stdout(io.StringIO()):
                run_pipeline.main(["init", "--case", str(ROOT / "cases/cushion-1/case.json"),
                                   "--prompt-set", "anchor/lean/v20261201"])
            run = next(runs.iterdir())
            state = json.loads((run / "state.json").read_text(encoding="utf-8"))
            providers = {row["provider"] for row in state["stage_models"].values()}
            self.assertEqual(providers, {"google"})
            skills = json.loads((run / "skills.json").read_text(encoding="utf-8"))
            self.assertEqual(skills["source"], "repository")


class NoNestedLockTests(unittest.TestCase):
    """main() already holds the run lock; the direct stage must not take a second one."""

    def test_stage_does_not_touch_run_lock(self):
        source = (ROOT / "scripts/direct_stage.py").read_text(encoding="utf-8")
        self.assertNotIn("file_lock", source)
        self.assertNotIn('run_dir / ".lock"', source)


class DirectFaceMaskTests(unittest.TestCase):
    """The direct backend masks faces locally instead of calling the DSH plugin."""

    def make_run(self, folder):
        import io

        from PIL import Image

        run = Path(folder) / "run"
        (run / "inputs").mkdir(parents=True)
        buffer = io.BytesIO()
        Image.new("RGB", (200, 200), (200, 200, 200)).save(buffer, format="JPEG")
        (run / "inputs/01.jpg").write_bytes(buffer.getvalue())
        attempt = run / "attempts/step0-x"
        attempt.mkdir(parents=True)
        return run, attempt

    def test_step0_masks_faces_and_keeps_run_checks_valid(self):
        from PIL import Image

        from input_stage import checked_product_files

        with tempfile.TemporaryDirectory() as folder:
            run, attempt = self.make_run(folder)
            state = {"run_id": "ads-" + "a" * 16, "images": ["inputs/01.jpg"], "face_masking": True}
            issues = direct_stage._materialize_images_local(
                run, state, attempt, {"images": [{"index": 1, "faces": [[100, 100, 400, 400]]}]})
            self.assertEqual(issues, [])
            record = state["effective_product_images"][0]
            self.assertTrue(record["changed"])
            self.assertEqual(state["effective_images"], [record["effective"]])
            with Image.open(run / record["effective"]) as masked:
                pixels = masked.convert("RGB")
                self.assertEqual(pixels.getpixel((50, 50)), (32, 32, 32))
                self.assertEqual(pixels.getpixel((150, 150)), (200, 200, 200))
            checked_product_files(run, state, require_effective=True)

    def test_no_masking_without_the_flag_or_without_faces(self):
        with tempfile.TemporaryDirectory() as folder:
            run, attempt = self.make_run(folder)
            state = {"run_id": "ads-" + "a" * 16, "images": ["inputs/01.jpg"], "face_masking": False}
            direct_stage._materialize_images_local(
                run, state, attempt, {"images": [{"index": 1, "faces": [[100, 100, 400, 400]]}]})
            self.assertEqual(state["effective_images"], ["inputs/01.jpg"])
            state["face_masking"] = True
            direct_stage._materialize_images_local(run, state, attempt, {"images": [{"index": 1, "faces": []}]})
            self.assertEqual(state["effective_images"], ["inputs/01.jpg"])


class DirectV2InitTests(unittest.TestCase):
    def test_v2_init_requires_a_product_name(self):
        self.assertEqual(run_pipeline.require_product_name({"商品名称": " 椅子坐垫 "}), "椅子坐垫")
        for value in ({}, {"商品名称": ""}, {"商品名称": "  "}, {"商品名称": 3}):
            with self.subTest(value=value), self.assertRaises(DshError):
                run_pipeline.require_product_name(value)

    def test_v2_init_ignores_separate_matching_images(self):
        import contextlib
        import io

        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            case = base / "case"
            (case / "images").mkdir(parents=True)
            (case / "matching").mkdir()
            shutil.copyfile(ROOT / "cases/cushion-1/images/商品图1.jpg", case / "images/p1.jpg")
            shutil.copyfile(ROOT / "cases/cushion-1/images/搭配图1.jpg", case / "matching/m1.jpg")
            shutil.copyfile(ROOT / "cases/cushion-1/input.json", case / "input.json")
            (case / "case.json").write_text(json.dumps({
                "input": "input.json", "images": ["images/p1.jpg"],
                "matching_images": [{"id": "matching-01", "file": "matching/m1.jpg"}]}), encoding="utf-8")
            runs = base / "runs"
            env = {"TEXT_BACKEND": "direct", "DIRECT_PROVIDER": "google", "RUNS_DIR": str(runs),
                   "ASSETS_CACHE_DIR": str(base / "cache")}
            with patch.dict(os.environ, env), contextlib.redirect_stdout(io.StringIO()):
                run_pipeline.main(["init", "--case", str(case / "case.json"),
                                   "--prompt-set", "anchor/lean/v20261206"])
            state = json.loads((next(runs.iterdir()) / "state.json").read_text(encoding="utf-8"))
            self.assertEqual(state["stage_chain"]["spec"], "v2")
            self.assertEqual(len(state["images"]), 1)
            self.assertNotIn("matching_images", state)
            self.assertEqual(state["matching_images_ignored"], ["matching-01"])


if __name__ == "__main__":
    unittest.main()
