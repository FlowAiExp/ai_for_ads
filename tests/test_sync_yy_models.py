import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import sync_yy_models


def video_model(model_id, series, resolution="720p", price=3.8, prompt=20000):
    return {
        "id": model_id,
        "label": model_id,
        "mediaType": "VIDEO",
        "series": series,
        "billing": "按条计费",
        "disabled": "$undefined",
        "disabledReason": "$undefined",
        "resolutions": [resolution],
        "durationByResolution": {resolution: {"min": 5, "max": 30}},
        "durations": list(range(5, 31)),
        "maxImages": 30,
        "maxVideos": 10,
        "maxAudios": 10,
        "maxPromptCodePoints": prompt,
        "aspectRatios": ["16:9", "9:16", "1:1", "21:9"],
        "minYuan": price,
        "tiers": [{"resolution": resolution, "durationSec": 15, "yuan": price}],
    }


class SyncModelsTests(unittest.TestCase):
    def html(self, rows):
        payload = "".join(json.dumps(row, ensure_ascii=False) for row in rows)
        return "<script>self.__next_f.push([1," + json.dumps(payload) + "])</script>"

    def test_parse_and_merge(self):
        html = self.html([
            video_model("yy-v-z02g", "Seedance 2.5", price=3.8),
            video_model("yy-v-n82b", "MAGI 2", resolution="1080p", price=3.2),
        ])
        rows = sync_yy_models.parse_models(html)
        self.assertEqual({row["id"] for row in rows}, {"yy-v-z02g", "yy-v-n82b"})
        previous = {"models": {"seedance-2.0": {"variants": [{"id": "yy-v-old", "label": "old",
                                                               "aliases": ["old"], "status": "available",
                                                               "resolution": "720p", "max_prompt_chars": 10000,
                                                               "price_yuan": 3.0, "durations": [5],
                                                               "ratios": ["9:16"], "max_images": 1,
                                                               "max_videos": 1, "max_audios": 1}]}}}
        catalog = sync_yy_models.build_catalog(html, previous)
        self.assertEqual(catalog["default_variant"], "yy-v-z02g")
        self.assertEqual(catalog["models"]["magi-2"]["variants"][0]["resolution"], "1080p")
        old = catalog["models"]["seedance-2.0"]["variants"][0]
        self.assertEqual(old["id"], "yy-v-old")
        self.assertEqual(old["status"], "unavailable")

    def test_non_video_and_unknown_series_are_ignored(self):
        image = video_model("yy-i-aaaa", "GPT Image")
        image["mediaType"] = "IMAGE"
        html = self.html([video_model("yy-v-z02g", "Seedance 2.5"), image,
                          video_model("yy-v-w48p", "WAN 3.0", resolution="480p")])
        catalog = sync_yy_models.build_catalog(html)
        self.assertIn("seedance-2.5", catalog["models"])
        self.assertNotIn("magi-2", catalog["models"])
        self.assertNotIn("yy-i-aaaa", json.dumps(catalog))
        self.assertNotIn("yy-v-w48p", json.dumps(catalog))


if __name__ == "__main__":
    unittest.main()
