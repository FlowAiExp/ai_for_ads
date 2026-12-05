"""Recovery must keep existing paid tasks and preserve usable PE handoffs."""
import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import yy_router
import yy_video
import run_pipeline
from dsh_web import DshError
from video_stage import collect_video, matching_for_video, submit_video
import test_matching
from test_lean import writer_fixture, PRODUCTION
from production import normalize_production


def catalog():
    def variant(model, price):
        return {"id": model, "status": "available", "price_yuan": price,
                "max_prompt_chars": 20000, "max_images": 9, "max_audios": 3,
                "max_videos": 3, "resolution": "720p", "durations": [10, 15], "ratios": ["9:16"]}
    return {"models": {"seedance-2.5": {"variants": [variant("first", 2), variant("second", 3)]}}}


class FakeClient:
    def __init__(self, fail_create=False, fail_status=True):
        self.created = []
        self.fail_create = fail_create
        self.fail_status = fail_status

    def create(self, body, key):
        self.created.append((body["model"], key))
        if self.fail_create:
            raise yy_video.YYError("connection lost after submission")
        return {"id": "task-existing", "status": "queued"}

    def status(self, task_id):
        if self.fail_status:
            raise yy_video.YYError("status temporarily unavailable")
        return {"id": task_id, "status": "completed"}

    def download(self, task_id, target):
        target.write_bytes(b"test-video")
        return {"file": str(target), "bytes": 10, "sha256": "abc"}


class VideoRecoveryTests(unittest.TestCase):
    def seed(self, root, explicit=False):
        run_id = "ads-aaaaaaaaaaaaaaaa"
        run = root / "runs" / run_id
        attempt = "prepared-one"
        directory = run / "attempts" / attempt / "yy"
        directory.mkdir(parents=True)
        step = {"status": "prepared", "provider": "yy", "attempt": "attempts/" + attempt,
                "model": "second" if explicit else "first", "model_source": "explicit" if explicit else "policy"}
        yy_video._write_json(run / "state.json", {"run_id": run_id, "steps": {"step_final": step}})
        yy_video._write_json(directory / "request.json", {"request": {
            "prompt": "video prompt", "duration": 10, "ratio": "9:16", "resolution": "720p",
            "images": ["https://example.invalid/image.jpg"]}})
        return run_id, run

    def test_poll_failure_keeps_task_for_collect_and_blocks_a_second_submission(self):
        with tempfile.TemporaryDirectory() as folder, contextlib.redirect_stdout(io.StringIO()):
            root = Path(folder)
            run_id, run = self.seed(root)
            client = FakeClient()
            with patch.object(yy_router, "ROOT", root), patch.object(yy_router, "_CATALOG_CACHE", catalog()):
                for _ in range(2):
                    with self.assertRaises(yy_router.RouterRunError):
                        yy_router.run(run_id, None, None, 3, 1, 1, False, client=client)
            self.assertEqual(len(client.created), 1)
            state = json.loads((run / "state.json").read_text())
            self.assertEqual(state["steps"]["step_final"]["task_id"], "task-existing")
            self.assertEqual(state["steps"]["step_final"]["status"], "queued")
            client.fail_status = False
            with patch("video_stage._yy_client", return_value=client):
                collect_video(None, run, state, run_pipeline.save_json)
            self.assertEqual(state["steps"]["step_final"]["status"], "completed")
            self.assertEqual(len(client.created), 1)

    def test_unknown_submission_is_not_replayed_by_router_or_low_level_client(self):
        with tempfile.TemporaryDirectory() as folder, contextlib.redirect_stdout(io.StringIO()):
            root = Path(folder)
            run_id, run = self.seed(root)
            client = FakeClient(fail_create=True)
            with patch.object(yy_router, "ROOT", root), patch.object(yy_router, "_CATALOG_CACHE", catalog()):
                for _ in range(2):
                    with self.assertRaises(yy_router.RouterRunError):
                        yy_router.run(run_id, None, None, 3, 1, 1, False, client=client)
            step = json.loads((run / "state.json").read_text())["steps"]["step_final"]
            self.assertEqual(step["status"], "submission-unknown")
            with self.assertRaises(yy_video.YYError):
                yy_video.submit_attempt(client, root, run_id, Path(step["attempt"]).name)
            self.assertEqual(len(client.created), 1)

    def test_prepared_explicit_model_is_used_without_repeating_the_flag(self):
        with tempfile.TemporaryDirectory() as folder, contextlib.redirect_stdout(io.StringIO()):
            root = Path(folder)
            run_id, _ = self.seed(root, explicit=True)
            client = FakeClient(fail_status=False)
            with patch.object(yy_router, "ROOT", root), patch.object(yy_router, "_CATALOG_CACHE", catalog()):
                yy_router.run(run_id, None, None, 3, 1, 1, False, client=client)
            self.assertEqual([model for model, _ in client.created], ["second"])

    def test_unreadable_success_timeout_and_conflict_do_not_trigger_fallback(self):
        for status in (200, 408, 409):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as folder, contextlib.redirect_stdout(io.StringIO()):
                root = Path(folder)
                run_id, run = self.seed(root)
                client = FakeClient()
                def ambiguous(body, key):
                    client.created.append((body["model"], key))
                    raise yy_video.YYError("ambiguous response", status=status)
                client.create = ambiguous
                with patch.object(yy_router, "ROOT", root), patch.object(yy_router, "_CATALOG_CACHE", catalog()):
                    with self.assertRaises(yy_router.RouterRunError):
                        yy_router.run(run_id, None, None, 3, 1, 1, False, client=client)
                self.assertEqual(len(client.created), 1)
                step = json.loads((run / "state.json").read_text())["steps"]["step_final"]
                self.assertEqual(step["status"], "submission-unknown")

    def test_router_respects_the_pipeline_run_lock(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            run_id, run = self.seed(root)
            client = FakeClient()
            with yy_video.file_lock(run / ".lock"), patch.object(yy_router, "ROOT", root):
                with self.assertRaises(yy_video.YYError):
                    yy_router.run(run_id, None, None, 3, 1, 1, False, client=client)
            self.assertFalse(client.created)

    def test_collect_recovers_a_legacy_prepared_state_with_an_existing_task(self):
        with tempfile.TemporaryDirectory() as folder, contextlib.redirect_stdout(io.StringIO()):
            root = Path(folder)
            run_id, run = self.seed(root)
            state = json.loads((run / "state.json").read_text())
            task_path = run / state["steps"]["step_final"]["attempt"] / "yy/task.json"
            yy_video._write_json(task_path, {"id": "task-existing", "status": "queued"})
            client = FakeClient(fail_status=False)
            with patch("video_stage._yy_client", return_value=client):
                collect_video(None, run, state, run_pipeline.save_json)
            self.assertEqual(state["steps"]["step_final"]["status"], "completed")
            self.assertEqual(state["steps"]["step_final"]["task_id"], "task-existing")
            self.assertFalse(client.created)

    def test_direct_submit_records_unknown_status_before_the_network_call(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            run_id, run = self.seed(root)
            state = json.loads((run / "state.json").read_text())
            def fail(*args):
                saved = json.loads((run / "state.json").read_text())
                self.assertEqual(saved["steps"]["step_final"]["status"], "submission-unknown")
                raise yy_video.YYError("connection lost")
            with patch("video_stage._yy_client", return_value=FakeClient()), patch("video_stage.yy_route.submit_attempt", side_effect=fail):
                with self.assertRaises(yy_video.YYError):
                    submit_video(None, run, state, run_pipeline.save_json)
            self.assertEqual(state["steps"]["step_final"]["status"], "submission-unknown")


class HandoffRecoveryTests(unittest.TestCase):
    def test_partial_matching_metadata_keeps_known_media_and_logs_unusable_parts(self):
        with tempfile.TemporaryDirectory() as folder:
            run, state, writer = test_matching.MatchingTests().make_video_fixture(Path(folder))
            writer["本片展示搭配"] = ["bad row", {"对象": "椅子", "参考素材": ["matching-01", "matching-99"], "保持要求": "保持原木色"}]
            rows, adopted = matching_for_video(run, state, writer)
            self.assertEqual(adopted, ["matching-01"])
            self.assertEqual(rows[0]["id"], "matching-01")
            self.assertIn("保持原木色", rows[0]["说明"])
            self.assertTrue((run / "reports/content-issues.log").is_file())
            (run / "inputs/m.png").write_bytes(b"tampered")
            with self.assertRaises(DshError):
                matching_for_video(run, state, writer)

    def test_no_customer_requirement_still_has_an_actual_result_window(self):
        writer = writer_fixture()
        writer["本片设定"]["客户要求落点"] = []
        writer["本片设定"]["配时预算"]["客户结果窗口"][0]["要求"] = "展示坐垫与椅子的组合"
        self.assertEqual(run_pipeline.validate_output("step2", writer, production=PRODUCTION, prompt_set="anchor/lean/v20261201"), "completed")

    def test_full_process_exception_and_unfulfilled_feedback_have_legal_fields(self):
        writer = writer_fixture()
        writer["本片设定"]["客户要求落点"].append({"要求": "展示未经证实的承重能力", "镜号": [], "未落实原因": "没有商品依据"})
        budget = writer["本片设定"]["配时预算"]
        budget["准备步骤镜号"] = [1]
        with self.assertRaisesRegex(DshError, "四分之一"):
            run_pipeline.validate_output("step2", writer, production=PRODUCTION, prompt_set="anchor/lean/v20261201")
        budget["完整流程依据"] = "从头到尾演示安装"
        self.assertEqual(run_pipeline.validate_output("step2", writer, production=PRODUCTION, prompt_set="anchor/lean/v20261201"), "completed")

    def test_review_receives_unknowns_and_appearance_constraints(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "step2").mkdir()
            run_pipeline.save_json(root / "input.json", {"制作参数": PRODUCTION})
            run_pipeline.save_json(root / "step0.json", {"客户信息整理": {}})
            product = {"商品": {"名称": "坐垫"}, "外观约束": ["同一靠背结构"], "未经确认应避免": ["不得声称通过承重测试"]}
            run_pipeline.save_json(root / "step1.json", product)
            state = {"production_rules": "anchor-four-v1", "prompt_set": "anchor/lean/v20261201", "steps": {
                "step0": {"result": "step0.json"}, "step1": {"result": "step1.json"}, "step2": {"attempt": "step2"}}}
            run_pipeline.adopt_text(root, state, "step2", json.dumps(writer_fixture()))
            self.assertEqual(run_pipeline.review_input(root, state, "step2")["商品理解"], product)


if __name__ == "__main__":
    unittest.main()
