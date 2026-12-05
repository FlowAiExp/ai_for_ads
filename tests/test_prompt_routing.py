"""Regression checks for the four current prompt routes and their handoffs."""
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from errors import PipelineError as DshError
from production import enhance_production, video_settings
from video_stage import _director
from run_pipeline import (inspect_text, load_chain, normalize_prompt_set, resolve_prompt_set,
                          stage_input, stage_prompt_file)


class PromptRoutingTests(unittest.TestCase):
    def test_current_chains_resolve_and_enhance_reuses_lean_sources(self):
        for name, mode, stages in (
            ("anchor/lean/v20261201", "anchor", 4),
            ("anchor/vip/v20261201", "anchor", 4),
            ("easy/v20261201", "easy", 0),
            ("enhance/v20261201", "enhance", 4),
        ):
            with self.subTest(name=name):
                chain = load_chain(resolve_prompt_set(name), name)
                self.assertEqual(chain["mode"], mode)
                self.assertEqual(len(chain["stages"]), stages)
                for stage in chain["stages"]:
                    self.assertTrue(stage_prompt_file({"prompt_set": name, "stage_chain": chain}, stage).is_file())
        chain = load_chain(resolve_prompt_set("enhance/v20261201"), "enhance/v20261201")
        self.assertEqual(stage_prompt_file({"prompt_set": "enhance/v20261201", "stage_chain": chain}, "step0"),
                         ROOT / "prompts/anchor/lean/v20261201/step0_客户资料整理.md")
        self.assertEqual(normalize_prompt_set("lean_20261201"), "anchor/lean/v20261201")
        self.assertEqual(normalize_prompt_set("vip/v20261201"), "anchor/vip/v20261201")
        bad = {"prompt_set": "enhance/v20261201", "stage_chain": {
            **chain, "prompts": {**chain["prompts"], "step0": "../../outside/step0_客户资料整理.md"}}}
        with self.assertRaises(DshError):
            stage_prompt_file(bad, "step0")

    def test_enhance_handoff_uses_storyboard_without_host_identity(self):
        original = {"分镜剧本": "镜头一：商品在桌上。", "制作参数": {"视频时长": 10, "清晰度": "720p", "画幅": "9:16"},
                    "商品详情": "商品资料", "重做反馈": "把动作写清楚"}
        self.assertTrue(video_settings(enhance_production(original["制作参数"]))["generate_audio"])
        step0 = stage_input("step0", original, {}, mode="enhance")
        self.assertEqual(set(step0["制作参数"]), {"视频时长", "清晰度", "画幅"})
        step2 = stage_input("step2", original, {"step1": {"商品": "资料"}}, mode="enhance")
        self.assertEqual(step2["分镜剧本"], original["分镜剧本"])
        self.assertEqual(step2["重做反馈"], original["重做反馈"])
        self.assertNotIn("客户指定主播", step2)
        step4 = stage_input("step4", original, {"step2": "编剧稿", "有效制作参数": original["制作参数"]}, mode="enhance")
        self.assertNotIn("主播编号", step4)
        self.assertNotIn("场地编号", step4)
        with self.assertRaises(DshError):
            enhance_production(original["制作参数"], {"画幅": "16:9"})

    def test_abnormal_text_is_archived_without_stage_contract_gate(self):
        value, issues = inspect_text(None, {}, "step2", '{"状态":"不正常","阻断原因":["资料不足"]}')
        self.assertEqual(value["状态"], "不正常")
        self.assertEqual(issues, [])

    def test_director_uses_nonempty_raw_reply_when_json_has_no_script(self):
        with tempfile.TemporaryDirectory() as folder:
            run = Path(folder)
            attempt = run / "attempts/step4-one"
            attempt.mkdir(parents=True)
            raw = '{"状态":"不正常","阻断原因":["资料不足"]}'
            (attempt / "raw.txt").write_text(raw, encoding="utf-8")
            state = {"steps": {"step4": {"status": "completed", "attempt": "attempts/step4-one"}}}
            self.assertEqual(_director(run, state), raw)


if __name__ == "__main__":
    unittest.main()
