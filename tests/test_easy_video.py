import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import easy_video
from easy_video import EasyError
from PIL import Image


def png_bytes(size=(64, 64), color=(120, 140, 160)):
    buffer = io.BytesIO()
    Image.new("RGB", size, color).save(buffer, format="PNG")
    return buffer.getvalue()


def input_fixture(prompt="产品在浅色桌面上缓慢推近，细节清晰。"):
    return {
        "商品详情": "商品名称：蓝灰色细横纹针织连衣裙\n材质柔软，修身版型。",
        "搭配要求": "裸粉色漆皮细高跟",
        "视频提示词": prompt,
        "补充文件": [],
        "制作参数": {"视频时长": 15, "清晰度": "720p", "画幅": "9:16"},
    }


class EasyValidationTests(unittest.TestCase):
    def test_prompt_longer_than_4000_is_rejected(self):
        original = input_fixture("字" * 4001)
        with self.assertRaises(EasyError) as caught:
            easy_video.validate_input(original)
        self.assertIn("4000", str(caught.exception))

    def test_only_three_production_fields_are_allowed(self):
        original = input_fixture()
        original["制作参数"]["主播是否出镜"] = "否"
        with self.assertRaises(EasyError):
            easy_video.validate_input(original)

    def test_host_fields_are_rejected(self):
        original = input_fixture()
        original["客户指定主播"] = "Z001"
        with self.assertRaises(EasyError):
            easy_video.validate_input(original)

    def test_more_than_eight_images_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            paths = []
            for index in range(9):
                path = root / f"{index}.png"
                path.write_bytes(png_bytes())
                paths.append(path)
            with self.assertRaises(EasyError) as caught:
                easy_video.validate_images(paths)
            self.assertIn("8", str(caught.exception))

    def test_oversized_image_is_rejected_before_upload(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "large.png"
            with path.open("wb") as handle:
                handle.truncate(easy_video.MAX_IMAGE_BYTES + 1)
            with self.assertRaises(EasyError) as caught:
                easy_video.validate_images([path])
            self.assertIn("19MB", str(caught.exception))


class EasyPromptTests(unittest.TestCase):
    def test_reference_list_numbers_products_then_matching(self):
        text = easy_video.render_easy_prompt(
            "用户原文", 3, [{"说明": "裸粉色漆皮细高跟"}, {"说明": "白色手提包"}])
        self.assertIn("@图片1、@图片2、@图片3", text)
        self.assertIn("@图片4 ：搭配参考，参考对象：裸粉色漆皮细高跟", text)
        self.assertIn("@图片5 ：搭配参考，参考对象：白色手提包", text)
        self.assertTrue(text.endswith("# 视频提示词\n用户原文\n"))

    def test_user_prompt_is_not_rewritten(self):
        prompt = "镜头1：商品出现。镜头2：特写。"
        text = easy_video.render_easy_prompt(prompt, 1, [])
        self.assertIn(prompt, text)


class EasyRunTests(unittest.TestCase):
    def test_run_lock_prevents_concurrent_preparation(self):
        with tempfile.TemporaryDirectory() as directory:
            run = Path(directory)
            with easy_video.yy_video.file_lock(run / ".lock"):
                with self.assertRaises(easy_video.yy_video.YYError):
                    easy_video.prepare(run)

    def test_custom_runs_root_keeps_prepare_submit_status_and_result_together(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "input.json"
            source.write_text(json.dumps(input_fixture()))
            image = root / "product.png"
            image.write_bytes(png_bytes())
            run = easy_video.init_run(source, [image], [], "easy-custom", root / "separate-runs")
            config = easy_video.yy_video.load_config(easy_video.ROOT)
            class FakeTos:
                def url(self, value, kind, tos_key=None):
                    return "https://example.invalid/product.png"
            class Client:
                calls = 0
                def create(self, body, key):
                    self.calls += 1
                    return {"id": "task-custom", "status": "queued"}
                def status(self, task_id):
                    return {"id": task_id, "status": "completed"}
                def download(self, task_id, target):
                    target.write_bytes(b"test-video")
                    return {"file": str(target), "bytes": 10, "sha256": "abc"}
            client = Client()
            with mock.patch.object(easy_video.yy_video, "load_config", return_value=config), \
                 mock.patch.object(easy_video.yy_video, "_tos_for", return_value=FakeTos()), \
                 mock.patch.object(easy_video, "_client", return_value=client):
                step = easy_video.prepare(run, root)
                easy_video.submit(run, root)
                easy_video.status(run, root)
                result = easy_video.collect(run, root)
                with self.assertRaises(EasyError):
                    easy_video.prepare(run, root)
            self.assertEqual(client.calls, 1)
            self.assertTrue((run / step["attempt"] / "yy/request.json").is_file())
            self.assertTrue(Path(result["file"]).is_relative_to(run))
            self.assertFalse((root / "runs/easy-custom").exists())

    def test_init_writes_minimal_snapshot_and_copies_images(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "input.json"
            source.write_text(json.dumps(input_fixture(), ensure_ascii=False), encoding="utf-8")
            image = root / "product.png"
            image.write_bytes(png_bytes())
            matching = root / "matching.png"
            matching.write_bytes(png_bytes())
            run_dir = easy_video.init_run(source, [image], [matching], "easy-test", root / "runs")
            state = json.loads((run_dir / "state.json").read_text())
            self.assertEqual(state["mode"], "easy")
            self.assertEqual(state["prompt_set"], "easy/v20261201")
            self.assertEqual(len(state["images"]), 1)
            self.assertEqual(len(state["matching_images"]), 1)
            self.assertTrue((run_dir / "inputs" / "product-01.png").is_file())
            saved = json.loads((run_dir / "input.json").read_text())
            self.assertEqual(set(saved["制作参数"]), {"视频时长", "清晰度", "画幅"})

    def test_prepare_builds_reference_request_without_host_or_location(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "input.json"
            source.write_text(json.dumps(input_fixture(), ensure_ascii=False), encoding="utf-8")
            image = root / "product.png"
            image.write_bytes(png_bytes())
            matching = root / "matching.png"
            matching.write_bytes(png_bytes())
            runs_root = root / "runs"
            run_dir = easy_video.init_run(source, [image], [matching], "easy-test", runs_root)
            real_config = easy_video.yy_video.load_config(easy_video.ROOT)

            class FakeTos:
                def url(self, value, kind, tos_key=None):
                    return f"https://example.invalid/{Path(value).name}"

            with mock.patch.object(easy_video.yy_video, "load_config", return_value=real_config), \
                 mock.patch.object(easy_video.yy_video, "_tos_for", return_value=FakeTos()):
                step = easy_video.prepare(run_dir, root)
            request = json.loads((run_dir / step["attempt"] / "yy" / "request.json").read_text())
            body = request["request"]
            self.assertEqual(len(body["images"]), 2)
            self.assertTrue(body["images"][0].endswith("product-01.png"))
            self.assertTrue(body["images"][1].endswith("matching-01.png"))
            self.assertIn("图片1 ：商品参考", body["prompt"])
            self.assertIn("图片2 ：搭配参考", body["prompt"])
            self.assertNotIn("场地", body["prompt"])
            self.assertNotIn("主播", body["prompt"])


if __name__ == "__main__":
    unittest.main()
