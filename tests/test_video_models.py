import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from dsh_web import DshError
from video_models import profile_for, reference_token, resolve_profile

ROOT = Path(__file__).resolve().parents[1]


class VideoModelsTests(unittest.TestCase):
    def test_profiles_fix_magi_resolution_and_keep_seedance_range(self):
        magi = profile_for(ROOT, "magi-2-libtv")
        self.assertEqual(magi.provider, "libtv")
        self.assertEqual(magi.settings({"ratio": "16:9", "duration": 5, "resolution": "720p"})["resolution"], "1080p")
        with self.assertRaises(DshError):
            magi.settings({"ratio": "16:9", "duration": 3, "resolution": "1080p"})
        seed = profile_for(ROOT, "seedance-fast-ark")
        self.assertEqual(seed.settings({"ratio": "16:9", "duration": 5, "resolution": "480p"})["resolution"], "480p")

    def test_profile_can_resolve_from_provider_and_model(self):
        profile = resolve_profile(ROOT, {"provider": "libtv", "model": "magi-2"})
        self.assertEqual(profile.name, "magi-2-libtv")
        self.assertEqual(resolve_profile(ROOT, {}).name, "seedance-fast-ark")

    def test_reference_tokens_are_provider_specific(self):
        seed = profile_for(ROOT, "seedance-fast-ark")
        magi = profile_for(ROOT, "magi-2-libtv")
        item = {"assetId": "product-01", "medium": "图片", "number": 1}
        self.assertEqual(reference_token(seed, item), "图片1")
        self.assertEqual(reference_token(magi, item, {"product-01": "i-abc"}), "{{Node i-abc}}")
        with self.assertRaises(DshError):
            reference_token(magi, item, {})

    def test_common_04_is_outside_prompt_sets(self):
        import run_pipeline as pipeline
        self.assertTrue(pipeline.COMMON_FINAL_PROMPT.is_file())
        for name in ("vip_20261201", "lean_20261201"):
            directory = pipeline.resolve_prompt_set(name)
            self.assertFalse((directory / "04_视频生成用户提示词.md").exists())



    def test_node_style_renders_placeholders_instead_of_image_numbers(self):
        from video_stage import render_user_prompt
        from video_models import profile_for
        template = "# 本次参考素材\n\n{参考素材清单}\n\n主播参考：{主播参考说明}"
        assets = [
            {"assetId": "host-1", "label": "host", "role": "reference_image"},
            {"assetId": "room-1", "label": "room", "role": "reference_image"},
        ]
        prompt, references = render_user_prompt(
            template, assets, ["product-01"], profile=profile_for(ROOT, "magi-2-libtv"),
            node_ids={"host-1": "i-host", "room-1": "i-room", "product-01": "i-product"})
        self.assertIn("- {{Node i-host}}：主播身份与基础造型参考", prompt)
        self.assertIn("- {{Node i-product}}：商品参考", prompt)
        self.assertIn("主播参考为{{Node i-host}}", prompt)
        self.assertNotIn("图片1", prompt)
        self.assertEqual([item["assetId"] for item in references], ["host-1", "room-1", "product-01"])
        with self.assertRaises(DshError):
            render_user_prompt(template, assets, ["product-01"], profile=profile_for(ROOT, "magi-2-libtv"))


if __name__ == "__main__":
    unittest.main()
