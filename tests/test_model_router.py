import contextlib
import copy
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import model_router
import yy_router
import yy_video

ROOT = Path(__file__).resolve().parents[1]


class ModelRouterTests(unittest.TestCase):
    def setUp(self):
        self.catalog = model_router.load_catalog()

    def test_default_is_cheapest_eligible_seedance25(self):
        default = model_router.default_candidate(self.catalog)
        self.assertEqual(default.model_id, "yy-v-z02g")
        self.assertEqual(default.family, "seedance-2.5")

    def test_fallback_order_is_primary_then_magi_then_seedance20(self):
        def variant(model_id, family, price, prompt, resolution="720p"):
            return {"id": model_id, "status": "available", "price_yuan": price,
                    "max_prompt_chars": prompt, "max_images": 9, "max_videos": 3,
                    "max_audios": 3, "resolution": resolution, "label": model_id}

        catalog = {"models": {
            "seedance-2.5": {"variants": [
                variant("yy-v-z02g", "seedance-2.5", 3.8, 45000),
                variant("yy-v-h11w", "seedance-2.5", 3.9, 10000),
                variant("yy-v-h12x", "seedance-2.5", 3.9, 15000),
                variant("yy-v-z01f", "seedance-2.5", 5.5, 20000),
                variant("yy-v-yf25", "seedance-2.5", 0.5, 10000),
                variant("yy-v-ys25", "seedance-2.5", 0.8, 10000),
            ]},
            "magi-2": {"variants": [
                variant("yy-v-k1mg", "magi-2", 1.1, 15000, "1080p"),
                variant("yy-v-n82b", "magi-2", 3.2, 20000, "1080p"),
            ]},
            "seedance-2.0": {"variants": [
                variant("yy-v-s72d", "seedance-2.0", 1.3, 10000),
                variant("yy-v-l15t", "seedance-2.0", 2.3, 12000),
                variant("yy-v-n93c", "seedance-2.0", 3.5, 5000),
                variant("yy-v-z07g", "seedance-2.0", 9.4, 4000),
            ]},
        }}
        plan = model_router.candidates(catalog)
        self.assertEqual([item.model_id for item in plan], [
            "yy-v-z02g", "yy-v-h11w", "yy-v-h12x", "yy-v-k1mg", "yy-v-s72d",
        ])

    def test_explicit_model_is_the_only_candidate(self):
        plan = model_router.candidates(self.catalog, explicit_model="yy-v-n93c")
        self.assertEqual([item.model_id for item in plan], ["yy-v-n93c"])

    def test_unavailable_explicit_model_is_rejected(self):
        with self.assertRaises(model_router.RouterError):
            model_router.candidates(self.catalog, explicit_model="yy-v-j933")

    def test_price_and_prompt_filters_are_applied(self):
        catalog = {
            "models": {
                "seedance-2.5": {"variants": [
                    {"id": "a", "status": "available", "price_yuan": 3.8, "max_prompt_chars": 45000,
                     "max_images": 30, "max_videos": 10, "max_audios": 10, "resolution": "720p"},
                    {"id": "b", "status": "available", "price_yuan": 5.5, "max_prompt_chars": 20000,
                     "max_images": 30, "max_videos": 10, "max_audios": 10, "resolution": "720p"},
                    {"id": "c", "status": "available", "price_yuan": 0.5, "max_prompt_chars": 20000,
                     "max_images": 30, "max_videos": 10, "max_audios": 10, "resolution": "720p"},
                    {"id": "d", "status": "available", "price_yuan": 3.9, "max_prompt_chars": 9000,
                     "max_images": 30, "max_videos": 10, "max_audios": 10, "resolution": "720p"},
                ]},
                "magi-2": {"variants": []},
                "seedance-2.0": {"variants": []},
            }
        }
        plan = model_router.candidates(catalog)
        self.assertEqual([item.model_id for item in plan], ["a"])

    def test_three_errors_pause_requests(self):
        state = {}
        self.assertFalse(model_router.record_error(state, model_id="a", error="e1", max_errors=3))
        self.assertFalse(model_router.record_error(state, model_id="a", error="e2", max_errors=3))
        self.assertTrue(model_router.record_error(state, model_id="a", error="e3", max_errors=3))
        self.assertTrue(state["generation_paused"])
        self.assertEqual(state["generation_status"], "queued")
        self.assertFalse(model_router.can_request(state))

    def test_magi_keeps_native_resolution(self):
        item = model_router.find_candidate(self.catalog, "yy-v-n82b")
        self.assertEqual(model_router.resolution_for(item), "1080p")

    def test_request_keeps_only_models_that_can_run_it(self):
        result = model_router.plan(self.catalog, request={
            "duration": 15, "ratio": "9:16", "resolution": "720p",
            "prompt_chars": 5000, "images": 3, "audios": 1,
        })
        self.assertEqual([item.model_id for item in result["candidates"]], ["yy-v-z02g", "yy-v-l15t"])
        rejected = {row["model_id"]: row["reasons"] for row in result["rejected"]}
        self.assertTrue(any("resolution" in reason for reason in rejected["yy-v-n82b"]))
        self.assertTrue(any("price" in reason for reason in rejected["yy-v-z01f"]))

    def test_request_no_model_supports_reports_every_reason(self):
        result = model_router.plan(self.catalog, request={"duration": 15, "ratio": "9:16", "resolution": "480p"})
        self.assertEqual(result["candidates"], [])
        self.assertTrue(result["rejected"])
        self.assertTrue(all(any("resolution" in reason for reason in row["reasons"]) for row in result["rejected"]))
        self.assertIn("resolution", model_router.describe(result))

    def test_prompt_and_reference_counts_are_request_limits(self):
        long_prompt = model_router.plan(self.catalog, request={
            "duration": 15, "ratio": "9:16", "resolution": "720p", "prompt_chars": 30000})
        self.assertEqual([item.model_id for item in long_prompt["candidates"]], ["yy-v-z02g"])
        many_images = model_router.plan(self.catalog, request={
            "duration": 15, "ratio": "9:16", "resolution": "720p", "images": 12})
        self.assertEqual([item.model_id for item in many_images["candidates"]], ["yy-v-z02g"])

    def test_preferred_model_leads_when_eligible_and_is_skipped_otherwise(self):
        request = {"duration": 15, "ratio": "9:16", "resolution": "720p", "prompt_chars": 5000}
        accepted = model_router.plan(self.catalog, preferred_model="yy-v-l15t", request=request)
        self.assertEqual(accepted["candidates"][0].model_id, "yy-v-l15t")
        self.assertTrue(accepted["preferred"]["accepted"])
        self.assertIn("yy-v-z02g", [item.model_id for item in accepted["candidates"]])

        skipped = model_router.plan(self.catalog, preferred_model="yy-v-n82b", request=request)
        self.assertFalse(skipped["preferred"]["accepted"])
        self.assertEqual(skipped["candidates"][0].model_id, "yy-v-z02g")

        unknown = model_router.plan(self.catalog, preferred_model="not-a-model", request=request)
        self.assertFalse(unknown["preferred"]["accepted"])
        self.assertEqual(unknown["candidates"][0].model_id, "yy-v-z02g")

    def test_explicit_model_must_be_able_to_serve_the_request(self):
        with self.assertRaises(model_router.RouterError):
            model_router.plan(self.catalog, explicit_model="yy-v-n82b",
                              request={"duration": 15, "ratio": "9:16", "resolution": "720p"})
        kept = model_router.plan(self.catalog, explicit_model="yy-v-n93c",
                                 request={"duration": 15, "ratio": "9:16", "resolution": "720p"})
        self.assertEqual([item.model_id for item in kept["candidates"]], ["yy-v-n93c"])

    def test_default_candidate_honours_the_request(self):
        self.assertEqual(model_router.default_candidate(self.catalog).model_id, "yy-v-z02g")
        with self.assertRaises(model_router.RouterError):
            model_router.default_candidate(self.catalog, request={"duration": 15, "ratio": "9:16", "resolution": "1080p"})


class RouterRunnerTests(unittest.TestCase):
    def test_three_errors_pause_and_keep_ui_queued(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_id = "ads-aaaaaaaaaaaaaaaa"
            run_dir = Path(tmp) / "runs" / run_id
            run_dir.mkdir(parents=True)
            (run_dir / "state.json").write_text(json.dumps({"steps": {"step_final": {"status": "prepared"}}}) + "\n")
            router = {}
            for index in range(3):
                yy_router._record(run_dir, router, "yy-v-z02g", f"error-{index}", 3)
            state = json.loads((run_dir / "state.json").read_text())
            self.assertEqual(router["status"], "paused")
            self.assertTrue(state["generation_paused"])
            self.assertEqual(state["generation_status"], "queued")
            self.assertTrue((run_dir / "reports" / "model-errors.log").is_file())
            log = (run_dir / "reports" / "model-errors.log").read_text()
            for index in range(3):
                self.assertIn(f"yy-v-z02g: error-{index}", log)

    def test_dry_run_reads_prepared_request(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            run_id = "ads-bbbbbbbbbbbbbbbb"
            attempt = "step_final-yy-test"
            run_dir = root / "runs" / run_id
            (run_dir / "attempts" / attempt / "yy").mkdir(parents=True)
            (run_dir / "state.json").write_text(json.dumps({
                "steps": {"step_final": {"status": "prepared", "attempt": f"attempts/{attempt}"}}
            }) + "\n")
            (run_dir / "attempts" / attempt / "yy" / "request.json").write_text(json.dumps({
                "request": {
                    "prompt": "hello",
                    "duration": 15,
                    "ratio": "9:16",
                    "resolution": "720p",
                    "images": ["https://example.com/a.jpg"],
                    "audios": ["https://example.com/a.wav"],
                }
            }) + "\n")
            with mock.patch.object(yy_router, "ROOT", root), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(yy_router.run(run_id, None, None, 3, 900, 10, True), 0)


class RouterFallbackTests(unittest.TestCase):
    def test_falls_back_after_a_definite_provider_error(self):
        class FakeClient:
            def __init__(self):
                self.models = []

            def create(self, body, key):
                self.models.append(body["model"])
                if body["model"] == "yy-v-z02g":
                    raise yy_video.YYError("rejected", status=400)
                return {"id": "task-ok", "status": "queued", "model": body["model"]}

            def status(self, task_id):
                return {"id": task_id, "status": "completed", "model": "yy-v-h11w"}

            def download(self, task_id, target):
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(b"x")
                return {"file": str(target), "bytes": 1, "sha256": "abc"}

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            run_id = "ads-cccccccccccccccc"
            attempt = "step_final-yy-test"
            run_dir = root / "runs" / run_id
            (run_dir / "attempts" / attempt / "yy").mkdir(parents=True)
            (run_dir / "state.json").write_text(json.dumps({
                "steps": {"step_final": {"status": "prepared", "attempt": f"attempts/{attempt}"}}
            }) + "\n")
            (run_dir / "attempts" / attempt / "yy" / "request.json").write_text(json.dumps({
                "request": {
                    "prompt": "hello",
                    "duration": 15,
                    "ratio": "9:16",
                    "resolution": "720p",
                    "images": ["https://example.com/a.jpg"],
                    "audios": ["https://example.com/a.wav"],
                }
            }) + "\n")
            fake = FakeClient()
            def variant(model_id, price):
                return {"id": model_id, "status": "available", "price_yuan": price,
                        "max_prompt_chars": 20000, "max_images": 9, "max_videos": 3,
                        "max_audios": 3, "resolution": "720p", "label": model_id,
                        "durations": list(range(5, 31)), "ratios": ["9:16", "16:9", "1:1"]}
            catalog = {"models": {"seedance-2.5": {"variants": [
                variant("yy-v-z02g", 3.8), variant("yy-v-h11w", 3.9)]},
                "magi-2": {"variants": []}, "seedance-2.0": {"variants": []}}}
            with mock.patch.object(yy_router, "ROOT", root), \
                 mock.patch.object(yy_router, "_CATALOG_CACHE", catalog), \
                 contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(yy_router.run(run_id, None, None, 3, 60, 1, False, client=fake), 0)
            self.assertEqual(fake.models, ["yy-v-z02g", "yy-v-h11w"])
            router = json.loads((run_dir / "model-router.json").read_text())
            self.assertEqual(router["selected"]["model_id"], "yy-v-h11w")
            self.assertEqual(len(router["errors"]), 1)
            state = json.loads((run_dir / "state.json").read_text())
            self.assertEqual(state["steps"]["step_final"]["status"], "completed")
            self.assertEqual(state["steps"]["step_final"]["model"], "yy-v-h11w")


class RouterBodyTests(unittest.TestCase):
    def setUp(self):
        self.catalog = model_router.load_catalog()
        yy_router._CATALOG_CACHE = self.catalog

    def test_body_uses_candidate_resolution_and_keeps_references(self):
        candidate = model_router.find_candidate(self.catalog, "yy-v-n82b")
        prepared = {"request": {
            "prompt": "hello",
            "duration": 5,
            "ratio": "9:16",
            "resolution": "720p",
            "images": ["https://example.com/a.jpg"],
            "audios": ["https://example.com/a.wav"],
        }}
        body = yy_router._body_for(candidate, prepared, "hello")
        self.assertEqual(body["model"], "yy-v-n82b")
        self.assertEqual(body["resolution"], "1080p")
        self.assertEqual(body["images"], ["https://example.com/a.jpg"])
        self.assertEqual(body["audios"], ["https://example.com/a.wav"])
