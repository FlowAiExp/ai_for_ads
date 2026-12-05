import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from video_stage import public_reference_text


class PublicReferenceTextTests(unittest.TestCase):
    def test_removes_codes_followed_by_space_or_ascii(self):
        self.assertEqual(public_reference_text("主播 Z001 鹿鹿站在窗前"), "主播鹿鹿站在窗前")
        self.assertEqual(public_reference_text("以客户指定的 C002 基础穿搭为底"), "以客户指定的基础穿搭为底")
        self.assertEqual(public_reference_text("她在 P001 美式客厅活动"), "她在美式客厅活动")
        self.assertEqual(public_reference_text("Z001鹿鹿"), "鹿鹿")

    def test_drops_attributive_de_after_a_code(self):
        self.assertEqual(public_reference_text("替代 C002 的白色蕾丝小腿袜"), "替代白色蕾丝小腿袜")

    def test_cleans_leftover_space_before_fullwidth_punctuation(self):
        self.assertEqual(public_reference_text("整套 C003：蓝灰色连衣裙"), "整套：蓝灰色连衣裙")

    def test_keeps_spoken_lines_and_hyphenated_asset_ids(self):
        line = "Start with these jeans — high waist, long line."
        self.assertEqual(public_reference_text(line), line)
        asset = "参考 Z001-C002-original-image 定妆图"
        self.assertEqual(public_reference_text(asset), asset)

    def test_does_not_touch_codes_inside_longer_tokens(self):
        self.assertEqual(public_reference_text("型号 AZ1234 与批次 XC002"), "型号 AZ1234 与批次 XC002")


if __name__ == "__main__":
    unittest.main()
