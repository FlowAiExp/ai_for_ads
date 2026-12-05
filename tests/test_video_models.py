import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from errors import PipelineError as DshError
from video_models import profile_for, reference_token, resolve_profile

ROOT = Path(__file__).resolve().parents[1]


class VideoModelsTests(unittest.TestCase):
    def test_profiles_keep_seedance_range_and_yy_profile(self):
        seed = profile_for(ROOT, "seedance-fast-ark")
        self.assertEqual(seed.settings({"ratio": "16:9", "duration": 5, "resolution": "480p"})["resolution"], "480p")
        yy = profile_for(ROOT, "seedance-2.5-yy")
        self.assertEqual(yy.provider, "yy")
        self.assertEqual(yy.settings({"ratio": "9:16", "duration": 15, "resolution": "720p"})["resolution"], "720p")
        with self.assertRaises(DshError):
            yy.settings({"ratio": "3:4", "duration": 15, "resolution": "720p"})

    def test_profile_can_resolve_from_provider_and_model(self):
        profile = resolve_profile(ROOT, {"provider": "yy", "model": "seedance-2.5"})
        self.assertEqual(profile.name, "seedance-2.5-yy")
        self.assertEqual(resolve_profile(ROOT, {}).name, "seedance-fast-ark")

    def test_reference_tokens_are_numbered(self):
        item = {"assetId": "product-01", "medium": "图片", "number": 1}
        self.assertEqual(reference_token(None, item), "图片1")

    def test_common_04_is_outside_prompt_sets(self):
        import run_pipeline as pipeline
        self.assertTrue(pipeline.COMMON_FINAL_PROMPT.is_file())
        text = pipeline.COMMON_FINAL_PROMPT.read_text(encoding="utf-8")
        self.assertNotIn("# 生成任务", text)
        self.assertIn("# 本次参考素材", text)
        self.assertIn("{参考素材清单}", text)
        for heading in ("# 影片执行", "# 主播", "# 声音", "# 场地", "# 商品"):
            self.assertNotIn(heading, text)
        for name in ("vip/v20261201", "lean/v20261201"):
            directory = pipeline.resolve_prompt_set(name)
            self.assertFalse((directory / "04_视频生成用户提示词.md").exists())





if __name__ == "__main__":
    unittest.main()
