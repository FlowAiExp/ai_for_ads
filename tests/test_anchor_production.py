"""Exercise the four page settings through writer, review and director handoffs."""
import json
import sys
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from errors import PipelineError as DshError
from production import (FIXED_FIELDS, LOCKED_FIELDS, PRODUCTION_RULES, effective_production,
                        locked_production, normalize_production, video_settings)
from run_pipeline import (adopt_text, ensure_effective_production, ensure_locked_snapshot,
                          review_input, stage_input)
from video_stage import required_creative_asset_ids


PAGE = {"视频时长": 15, "清晰度": "720p", "画幅": "9:16", "语音语言": "英文"}


class AnchorProductionTests(unittest.TestCase):
    def test_four_fields_fill_defaults_without_mutating_customer_input(self):
        source = deepcopy(PAGE)
        value = normalize_production(source)
        self.assertEqual(source, PAGE)
        self.assertEqual(locked_production(source), PAGE)
        self.assertEqual({key: value[key] for key in FIXED_FIELDS}, FIXED_FIELDS)
        self.assertEqual(value["主播是否穿戴"], "自动")
        self.assertEqual(value["主播是否口播"], "是")
        for key in LOCKED_FIELDS:
            with self.subTest(key=key), self.assertRaises(DshError):
                normalize_production({k: v for k, v in PAGE.items() if k != key})

    def test_page_and_mode_fields_cannot_be_changed(self):
        for key, value in {**PAGE, **FIXED_FIELDS}.items():
            with self.subTest(key=key), self.assertRaises(DshError):
                effective_production(PAGE, {key: value})
        for key in FIXED_FIELDS:
            for value in ("否", "自动", True, None):
                with self.subTest(key=key, value=value), self.assertRaises(DshError):
                    normalize_production({**PAGE, key: value})

    def test_adjustable_fields_and_audio_reference_follow_effective_settings(self):
        value = effective_production(PAGE, {"主播是否口播": "否", "主播是否穿戴": "否",
                                            "全片听感": "广告片听感", "画风": "定格动画",
                                            "是否加音乐": "是"})
        self.assertTrue(video_settings(value)["generate_audio"])
        assets = required_creative_asset_ids(value, {"主播": "Z001", "穿搭": "C002", "场地": "P002"})
        self.assertTrue(any(row[2] == "host" for row in assets))
        self.assertFalse(any(row[2] == "voice" for row in assets))
        for change in ({"主播是否口播": "自动"}, {"全片听感": "任意"}, {"未知参数": "是"}):
            with self.subTest(change=change), self.assertRaises(DshError):
                effective_production(PAGE, change)

    def test_review_and_director_keep_cumulative_adjustments(self):
        for family in ("lean", "vip"):
            with self.subTest(family=family), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                original = {"制作参数": PAGE, "创作要求": "不要口播，使用广告片听感"}
                (root / "input.json").write_text(json.dumps(original))
                (root / "step0.json").write_text(json.dumps({"客户信息整理": {}}))
                (root / "step2").mkdir()
                state = {"production_rules": PRODUCTION_RULES,
                         "prompt_set": f"anchor/{family}/v20261201",
                         "video_settings": video_settings(PAGE), "locked_production": PAGE,
                         "steps": {"step0": {"result": "step0.json"},
                                   "step2": {"attempt": "step2", "status": "completed"}}}
                draft = {"制作参数调整": {"主播是否口播": "否", "全片听感": "广告片听感"}}
                adopt_text(root, state, "step2", json.dumps(draft))
                review = review_input(root, state, "step2")
                self.assertEqual(review["制作参数"]["主播是否口播"], "否")
                self.assertEqual(review["制作参数"]["全片听感"], "广告片听感")
                revised = deepcopy(draft)
                revised["制作参数调整"]["是否加音乐"] = "是"
                adopt_text(root, state, "step2", json.dumps(revised))
                effective = ensure_effective_production(root, state)
                director = stage_input("step4", original, {"step2": revised, "有效制作参数": effective})
                self.assertEqual(director["制作参数"]["主播是否口播"], "否")
                self.assertEqual(director["制作参数"]["是否加音乐"], "是")
                ensure_locked_snapshot(state, original)

    def test_illegal_adjustment_is_logged_and_does_not_change_fixed_values(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "input.json").write_text(json.dumps({"制作参数": PAGE}))
            (root / "step2").mkdir()
            state = {"production_rules": PRODUCTION_RULES, "steps": {"step2": {"attempt": "step2"}}}
            adopt_text(root, state, "step2", json.dumps({"制作参数调整": {"主播是否出镜": "否"}}))
            self.assertTrue(state["steps"]["step2"]["issues"])
            self.assertEqual(ensure_effective_production(root, state)["主播是否出镜"], "是")

    def test_step0_identifies_mode_and_supplies_only_its_settings(self):
        anchor = stage_input("step0", {"制作参数": PAGE}, {})
        self.assertEqual(anchor["创作模式"], "主播模式")
        self.assertEqual(anchor["制作参数"], {**PAGE, **FIXED_FIELDS})
        specs = {key: PAGE[key] for key in ("视频时长", "清晰度", "画幅")}
        enhance = stage_input("step0", {"制作参数": specs}, {}, mode="enhance")
        self.assertEqual(enhance["创作模式"], "增强模式")
        self.assertEqual(enhance["制作参数"], specs)

    def test_legacy_ten_field_run_keeps_its_original_locks(self):
        original = {**PAGE, "是否生成音频": "否", "主播是否出镜": "否", "主播是否口播": "否",
                    "主播是否穿戴": "自动", "画风": "真人感", "全片听感": "现场听感"}
        fixed = locked_production(original, "legacy-ten")
        self.assertEqual(len(fixed), 10)
        ensure_locked_snapshot({"locked_production": fixed}, {"制作参数": original})
        old = stage_input("step0", {"制作参数": original}, {}, rules="legacy-ten")
        self.assertEqual(old["制作参数"], fixed)
        with self.assertRaises(DshError):
            effective_production(original, {"画风": "定格动画"}, "legacy-ten")
        self.assertEqual(normalize_production(original, "legacy-ten")["是否生成音频"], "否")


if __name__ == "__main__":
    unittest.main()
