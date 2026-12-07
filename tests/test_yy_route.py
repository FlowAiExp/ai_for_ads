import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import video_stage
import yy_video


def png_bytes():
    output = io.BytesIO()
    Image.new("RGB", (48, 48), (80, 80, 80)).save(output, format="PNG")
    return output.getvalue()


class YYRouteTests(unittest.TestCase):
    def test_prepare_helper_writes_yy_attempt_with_tos_default(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "config/yy").mkdir(parents=True)
            (root / "config/yy/models.json").write_bytes((ROOT / "config/yy/models.json").read_bytes())
            run = root / "runs/ads-00000000000000aa"
            for name in ("p.png", "m.png", "room.png"):
                (run / "inputs").mkdir(parents=True, exist_ok=True)
                (run / "inputs" / name).write_bytes(png_bytes())
            (root / ".agents/skills/ecommerce-hosts").mkdir(parents=True)
            (root / ".agents/skills/ecommerce-hosts/assets.json").write_text('{"assets": {}}')
            (root / ".agents/skills/ecommerce-locations").mkdir(parents=True)
            (root / ".agents/skills/ecommerce-locations/assets.json").write_text(json.dumps({
                "assets": {"P001": {"file": "room.png", "sha256": "x", "bytes": 1}}
            }))
            (root / ".agents/skills/ecommerce-locations/room.png").write_bytes(png_bytes())
            state = {"run_id": run.name, "steps": {}}
            with mock.patch.object(yy_video, "_tos_for", return_value=None):
                video_stage._prepare_yy_attempt(
                    root, run, state,
                    SimpleNamespace(name="seedance-2.5-yy", provider="yy"),
                    [{"skill": "ecommerce-locations", "assetId": "P001", "role": "reference_image", "label": "room"}],
                    [{"index": 1, "file": "inputs/p.png"}], [1],
                    [{"file": "inputs/m.png"}], "### 全片设定\n测试", "# 本次参考素材\n测试",
                    {"duration": 5, "ratio": "9:16", "resolution": "720p"},
                    lambda path, value: path.write_text(json.dumps(value)),
                    False,
                )
            step = state["steps"]["step_final"]
            self.assertEqual(step["provider"], "yy")
            self.assertEqual(step["model"], "yy-v-z02g")
            self.assertEqual(step["settings"], {"duration": 5, "ratio": "9:16", "resolution": "720p"})
            request = json.loads((run / step["attempt"] / "prepare-request.json").read_text())
            self.assertEqual(request["transport"], "tos")
            self.assertEqual(request["images"], 3)
            body = json.loads((run / step["attempt"] / "yy/request.json").read_text())["request"]
            self.assertEqual(body["model"], "yy-v-z02g")
            self.assertEqual(len(body["images"]), 3)

    def test_submit_and_collect_use_the_yy_task_identity(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            run = root / "runs/ads-00000000000000ab"
            attempt = run / "attempts/step_final-yy-test"
            (attempt / "yy").mkdir(parents=True)
            (attempt / "yy/result.json").write_text("{}")
            state = {"run_id": run.name, "steps": {"step_final": {
                "provider": "yy", "status": "prepared", "attempt": "attempts/step_final-yy-test"}}}
            saved = []
            with mock.patch.object(video_stage, "_yy_client", return_value=object()), \
                 mock.patch.object(yy_video, "submit_attempt", return_value={"id": "task-1", "status": "queued"}) as submit:
                video_stage.submit_video(None, run, state, lambda path, value: saved.append((path, value)))
            self.assertEqual(submit.call_args.args[2:], (run.name, "step_final-yy-test"))
            self.assertEqual(state["steps"]["step_final"]["task_id"], "task-1")
            with mock.patch.object(video_stage, "_yy_client", return_value=object()), \
                 mock.patch.object(yy_video, "status_attempt", return_value={"id": "task-1", "status": "completed"}), \
                 mock.patch.object(yy_video, "collect_attempt", return_value={"task_id": "task-1", "file": "/tmp/video.mp4", "sha256": "abc"}):
                video_stage.collect_video(None, run, state, lambda path, value: saved.append((path, value)))
            self.assertEqual(state["steps"]["step_final"]["status"], "completed")
            self.assertEqual(state["steps"]["step_final"]["result"], "attempts/step_final-yy-test/yy/result.json")

    def test_prepare_records_the_plan_and_honours_the_preferred_model(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "config/yy").mkdir(parents=True)
            (root / "config/yy/models.json").write_bytes((ROOT / "config/yy/models.json").read_bytes())
            run = root / "runs/ads-00000000000000ac"
            for name in ("p.png", "m.png"):
                (run / "inputs").mkdir(parents=True, exist_ok=True)
                (run / "inputs" / name).write_bytes(png_bytes())
            (root / ".agents/skills/ecommerce-hosts").mkdir(parents=True)
            (root / ".agents/skills/ecommerce-hosts/assets.json").write_text('{"assets": {}}')
            (root / ".agents/skills/ecommerce-locations").mkdir(parents=True)
            (root / ".agents/skills/ecommerce-locations/assets.json").write_text(json.dumps({
                "assets": {"P001": {"file": "room.png", "sha256": "x", "bytes": 1}}
            }))
            (root / ".agents/skills/ecommerce-locations/room.png").write_bytes(png_bytes())
            state = {"run_id": run.name, "steps": {}}
            with mock.patch.object(yy_video, "_tos_for", return_value=None):
                video_stage._prepare_yy_attempt(
                    root, run, state,
                    SimpleNamespace(name="seedance-2.5-yy", provider="yy"),
                    [{"skill": "ecommerce-locations", "assetId": "P001", "role": "reference_image", "label": "room"}],
                    [{"index": 1, "file": "inputs/p.png"}], [1],
                    [{"file": "inputs/m.png"}], "### 全片设定\n测试", "# 本次参考素材\n测试",
                    {"duration": 15, "ratio": "9:16", "resolution": "720p"},
                    lambda path, value: path.write_text(json.dumps(value)),
                    False, None, "yy-v-l15t",
                )
            step = state["steps"]["step_final"]
            self.assertEqual(step["model"], "yy-v-l15t")
            self.assertEqual(step["model_source"], "preferred")
            self.assertEqual(step["preferred_model"], "yy-v-l15t")
            self.assertEqual([row["model_id"] for row in step["model_plan"]],
                         ["yy-v-l15t", "yy-v-z02g", "yy-v-s72d"])
            self.assertTrue(any(row["model_id"] == "yy-v-n82b" for row in step["model_rejected"]))

    def test_prepare_rejects_settings_no_model_supports(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "config/yy").mkdir(parents=True)
            (root / "config/yy/models.json").write_bytes((ROOT / "config/yy/models.json").read_bytes())
            run = root / "runs/ads-00000000000000ad"
            (run / "inputs").mkdir(parents=True)
            (run / "inputs" / "p.png").write_bytes(png_bytes())
            (root / ".agents/skills/ecommerce-hosts").mkdir(parents=True)
            (root / ".agents/skills/ecommerce-hosts/assets.json").write_text('{"assets": {}}')
            (root / ".agents/skills/ecommerce-locations").mkdir(parents=True)
            (root / ".agents/skills/ecommerce-locations/assets.json").write_text(json.dumps({
                "assets": {"P001": {"file": "room.png", "sha256": "x", "bytes": 1}}
            }))
            (root / ".agents/skills/ecommerce-locations/room.png").write_bytes(png_bytes())
            state = {"run_id": run.name, "steps": {}}
            with mock.patch.object(yy_video, "_tos_for", return_value=None), \
                 self.assertRaises(video_stage.DshError) as caught:
                video_stage._prepare_yy_attempt(
                    root, run, state,
                    SimpleNamespace(name="seedance-2.5-yy", provider="yy"),
                    [{"skill": "ecommerce-locations", "assetId": "P001", "role": "reference_image", "label": "room"}],
                    [{"index": 1, "file": "inputs/p.png"}], [1],
                    [], "### 全片设定\n测试", "# 本次参考素材\n测试",
                    {"duration": 15, "ratio": "9:16", "resolution": "480p"},
                    lambda path, value: path.write_text(json.dumps(value)),
                    False,
                )
            self.assertIn("480p", str(caught.exception))
            self.assertNotIn("step_final", state["steps"])


class InitModelCheckTests(unittest.TestCase):
    def test_init_rejects_locked_settings_no_yy_model_supports(self):
        import run_pipeline

        run_pipeline.require_yy_model_for({"duration": 15, "ratio": "9:16", "resolution": "720p"})
        with self.assertRaises(run_pipeline.DshError) as caught:
            run_pipeline.require_yy_model_for({"duration": 15, "ratio": "9:16", "resolution": "480p"})
        self.assertIn("480p", str(caught.exception))

    def test_preferred_video_model_reads_the_customer_field(self):
        import run_pipeline

        self.assertIsNone(run_pipeline.preferred_video_model({}))
        self.assertEqual(run_pipeline.preferred_video_model({"视频模型id": " yy-v-l15t "}), "yy-v-l15t")
        with self.assertRaises(run_pipeline.DshError):
            run_pipeline.preferred_video_model({"视频模型id": "  "})


if __name__ == "__main__":
    unittest.main()
