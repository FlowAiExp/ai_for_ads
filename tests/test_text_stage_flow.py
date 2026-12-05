"""Model content is handed on once; collecting never submits another draft."""
import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import run_pipeline as pipeline
from dsh_web import DshError
from production import PRODUCTION_RULES


PAGE = {"视频时长": 10, "清晰度": "720p", "画幅": "9:16", "语音语言": "英文"}
END = [{"type": "turn/end", "data": {"reason": {"kind": "completed"}}}]


class WaitOnlyClient:
    def __init__(self, reply, reason="idle"):
        self.reply = reply
        self.reason = reason
        self.calls = []

    def request(self, method, args, **kwargs):
        self.calls.append(method)
        if method != "session/wait":
            raise AssertionError("A collection must not submit a new PE: " + method)
        return {"reason": self.reason, "output": {"records": [
            {"event": {"data": {"content": [{"type": "text", "text": self.reply}]}}}]}}


class TextStageFlowTests(unittest.TestCase):
    def test_bad_json_missing_fields_and_abnormal_status_are_handed_down(self):
        for reply in ("原始文本，不是 JSON", '{"状态":"不正常","阻断原因":["缺资料"]}',
                      '{"口播字幕与配时":"错误类型","制作参数调整":{"视频时长":15}}'):
            with self.subTest(reply=reply), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                original = {"制作参数": PAGE}
                pipeline.save_json(root / "input.json", original)
                state = {"session_id": "session", "production_rules": PRODUCTION_RULES, "steps": {}}
                results = {}
                for stage in ("step0", "step1", "step2", "step4"):
                    attempt = root / stage
                    attempt.mkdir()
                    state["steps"][stage] = {"attempt": stage, "after_seq": 0, "status": "submitted"}
                    client = WaitOnlyClient(reply)
                    with patch.object(pipeline, "get_history", return_value=END), contextlib.redirect_stdout(io.StringIO()):
                        pipeline.wait_and_save(client, root, state, stage, 1)
                    self.assertEqual(state["steps"][stage]["status"], "completed")
                    self.assertEqual((attempt / "raw.txt").read_text(), reply)
                    self.assertEqual(client.calls, ["session/wait"])
                    results[stage] = pipeline.load_result(root, state["steps"][stage])
                    if stage == "step2":
                        results["有效制作参数"] = pipeline.ensure_effective_production(root, state)
                        self.assertEqual(results["有效制作参数"]["视频时长"], 10)
                    next_stage = {"step0": "step1", "step1": "step2", "step2": "step4", "step4": "step_final"}[stage]
                    pipeline.require_previous(state, next_stage)
                    if next_stage != "step_final":
                        pipeline.stage_input(next_stage, original, results)

    def test_empty_writer_skips_review_and_releases_director(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "step2").mkdir()
            pipeline.save_json(root / "input.json", {"制作参数": PAGE})
            state = {"session_id": "session", "production_rules": PRODUCTION_RULES,
                     "workflow_mode": "review-once", "steps": {
                         "step0": {"status": "completed"}, "step1": {"status": "completed"},
                         "step2": {"status": "submitted", "attempt": "step2", "after_seq": 0}}}
            client = WaitOnlyClient("")
            with patch.object(pipeline, "get_history", return_value=END), contextlib.redirect_stdout(io.StringIO()):
                pipeline.wait_and_save(client, root, state, "step2", 1)
            self.assertTrue(state["steps"]["step2"]["review"]["skipped"])
            pipeline.require_previous(state, "step4")
            self.assertEqual(client.calls, ["session/wait"])

    def test_every_existing_text_attempt_is_protected_from_resubmission(self):
        for status in ("submitted", "submission-unknown", "completed", "failed", "blocked"):
            with self.subTest(status=status), self.assertRaises(DshError):
                pipeline.require_unsubmitted_text({"steps": {"step2": {"status": status}}}, "step2")

    def test_cli_retry_flag_cannot_resubmit_a_failed_text_stage(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            run = root / "runs/ads-0123456789abcdef"
            run.mkdir(parents=True)
            pipeline.save_json(run / "input.json", {"制作参数": PAGE})
            pipeline.save_json(run / "state.json", {"url": "http://127.0.0.1:63646/",
                "production_rules": PRODUCTION_RULES, "steps": {"step0": {"status": "failed"}}})
            client = WaitOnlyClient("")
            client.base = "http://127.0.0.1:63646/"
            with patch.object(pipeline, "ROOT", root), patch.object(pipeline, "DshWeb", return_value=client):
                with self.assertRaisesRegex(DshError, "已有提交记录"):
                    pipeline.main(["run", run.name, "step0", "--retry"])
            self.assertEqual(client.calls, [])

    def test_existing_review_is_not_submitted_again(self):
        for status in ("submitted", "submission-unknown", "completed"):
            with self.subTest(status=status), self.assertRaises(DshError):
                pipeline.submit_review(WaitOnlyClient(""), Path("."), {
                    "steps": {"step2": {"review": {"status": status}}}}, "step2")

    def test_running_session_is_waited_on_without_replay(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "step2").mkdir()
            state = {"session_id": "session", "steps": {"step2": {
                "status": "submitted", "attempt": "step2", "after_seq": 0}}}
            client = WaitOnlyClient("", reason="input-required")
            with contextlib.redirect_stdout(io.StringIO()):
                pipeline.wait_and_save(client, root, state, "step2", 1)
            self.assertEqual(state["steps"]["step2"]["status"], "submitted")
            self.assertEqual(client.calls, ["session/wait"])


if __name__ == "__main__":
    unittest.main()
