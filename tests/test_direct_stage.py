"""Direct text backend: step0 must produce the same artifacts as the DSH path."""
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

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

    def test_unsupported_stage_is_refused_explicitly(self):
        with tempfile.TemporaryDirectory() as folder:
            run, state = self.prepare(folder)
            with self.assertRaises(DshError) as caught:
                direct_stage.run_direct_stage(run, state, "step2")
            self.assertIn("direct", str(caught.exception))

    def test_second_submission_is_refused(self):
        with tempfile.TemporaryDirectory() as folder:
            run, state = self.prepare(folder)
            with patch.object(direct_stage, "create_direct_client", return_value=FakeClient()):
                direct_stage.run_direct_stage(run, state, "step0")
                with self.assertRaises(DshError):
                    direct_stage.run_direct_stage(run, state, "step0")


if __name__ == "__main__":
    unittest.main()
