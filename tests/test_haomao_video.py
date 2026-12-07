"""Unit tests for the Haomao (好猫) video route used by ai_for_ads."""
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import haomao_video
import video_stage
from haomao_video import (HaomaoClient, HaomaoError, attempt_dir, build_body, collect_attempt,
                          load_config, prepare_attempt, resolve_model, status_attempt, submit_attempt)

ROOT = Path(__file__).resolve().parents[1]


class FakeResponse:
    def __init__(self, body=b"{}", status=200):
        self._body = body
        self.status = status

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class FakeClient:
    """Shares the attempt helpers with HaomaoClient but never touches the network."""

    def __init__(self):
        self.created = []
        self.status_reply = {"id": "cgt-test", "status": "succeeded", "model": "seedance-2.5-flash",
                             "duration": 5, "resolution": "720p", "ratio": "9:16",
                             "content": {"video_url": "https://cdn.example/v.mp4"}}
        self.downloaded = []

    def create(self, body, idempotency_key=None):
        self.created.append(body)
        return {"id": "cgt-test", "status": "queued", "model": body["model"]}

    def status(self, task_id):
        return {**self.status_reply, "id": task_id}

    def download(self, task_id, target):
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"x" * 32)
        self.downloaded.append((task_id, target))
        return {"file": str(target), "bytes": target.stat().st_size, "sha256": "abc"}


class HaomaoConfigTests(unittest.TestCase):
    def test_catalog_declares_only_supported_resolutions(self):
        config = load_config(ROOT)
        rows = {row["id"]: row for row in config["models"]}
        self.assertEqual(rows["seedance-2.0"]["resolutions"], ["480p", "720p"])
        self.assertEqual(rows["seedance-2.5-flash"]["resolutions"], ["720p"])
        for row in rows.values():
            self.assertIn(row["default_resolution"], row["resolutions"])

    def test_resolve_model_by_id_and_alias(self):
        config = load_config(ROOT)
        self.assertEqual(resolve_model(config, "seedance-2.0").model_id, "seedance-2.0")
        self.assertEqual(resolve_model(config, "极速版").model_id, "seedance-2.0")
        self.assertEqual(resolve_model(config, "高质版").model_id, "seedance-2.5-flash")
        self.assertEqual(resolve_model(config, None).model_id, config["default_model"])

    def test_resolve_model_rejects_unknown(self):
        with self.assertRaises(HaomaoError):
            resolve_model(load_config(ROOT), "yy-v-z02g")

    def test_settings_enforce_resolution_and_duration(self):
        spec = resolve_model(load_config(ROOT), "seedance-2.0")
        self.assertEqual(spec.settings(5, "9:16")["resolution"], "480p")
        self.assertEqual(spec.settings(15, "9:16", "720p")["resolution"], "720p")
        with self.assertRaises(HaomaoError):
            spec.settings(7, "9:16")
        with self.assertRaises(HaomaoError):
            spec.settings(5, "3:5")
        with self.assertRaises(HaomaoError):
            spec.settings(5, "9:16", "1080p")


class HaomaoBodyTests(unittest.TestCase):
    def test_body_is_volc_content_with_roles(self):
        spec = resolve_model(load_config(ROOT), "seedance-2.0-fast")
        body = build_body(spec, "提示词", 5, "9:16",
                          images=["https://x/1.jpg", "https://x/2.jpg"], audios=["https://x/a.wav"])
        self.assertEqual(body["model"], "seedance-2.0-fast")
        self.assertEqual(body["duration"], 5)
        self.assertEqual(body["ratio"], "9:16")
        self.assertEqual(body["resolution"], "720p")
        self.assertTrue(body["generate_audio"])
        self.assertFalse(body["watermark"])
        kinds = [item["type"] for item in body["content"]]
        self.assertEqual(kinds, ["text", "image_url", "image_url", "audio_url"])
        self.assertEqual(body["content"][1]["role"], "reference_image")
        self.assertEqual(body["content"][1]["image_url"]["url"], "https://x/1.jpg")
        self.assertEqual(body["content"][3]["role"], "reference_audio")

    def test_body_rejects_oversized_prompt_and_references(self):
        spec = resolve_model(load_config(ROOT), "seedance-2.0-fast")
        with self.assertRaises(HaomaoError):
            build_body(spec, "x" * (spec.max_prompt_chars + 1), 5, "9:16")
        with self.assertRaises(HaomaoError):
            build_body(spec, "p", 5, "9:16", images=["https://x/i.jpg"] * (spec.max_images + 1))


class HaomaoClientTests(unittest.TestCase):
    def test_status_normalizes_relay_states_and_video_url(self):
        replies = [
            FakeResponse(json.dumps({"id": "cgt-1", "status": "pending"}).encode()),
            FakeResponse(json.dumps({"id": "cgt-1", "status": "processing"}).encode()),
            FakeResponse(json.dumps({"id": "cgt-1", "status": "succeeded",
                                     "content": {"video_url": "https://cdn/v.mp4"}}).encode()),
        ]
        client = HaomaoClient("https://haomao.pro", "secret", opener=lambda req, timeout=60: replies.pop(0))
        self.assertEqual(client.status("cgt-1")["status"], "queued")
        self.assertEqual(client.status("cgt-1")["status"], "running")
        done = client.status("cgt-1")
        self.assertEqual(done["status"], "succeeded")
        self.assertEqual(done["video_url"], "https://cdn/v.mp4")

    def test_create_posts_to_volc_route_with_bearer(self):
        seen = {}

        def opener(req, timeout=60):
            seen["url"] = req.full_url
            seen["auth"] = req.get_header("Authorization")
            seen["body"] = json.loads(req.data.decode())
            return FakeResponse(json.dumps({"id": "cgt-9", "status": "queued"}).encode())

        client = HaomaoClient("https://haomao.pro", "secret", opener=opener)
        reply = client.create({"model": "seedance-2.0", "content": []})
        self.assertEqual(seen["url"], "https://haomao.pro/api/v3/contents/generations/tasks")
        self.assertEqual(seen["auth"], "Bearer secret")
        self.assertEqual(reply["id"], "cgt-9")

    def test_error_body_is_reported_compactly(self):
        class _Body:
            def read(self):
                return json.dumps({"error": {"message": "Invalid token"}}).encode()

            def close(self):
                return None

        def opener2(req, timeout=60):
            import urllib.error
            raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, _Body())

        client = HaomaoClient("https://haomao.pro", "secret", opener=opener2)
        with self.assertRaises(HaomaoError) as ctx:
            client.create({"model": "seedance-2.0", "content": []})
        self.assertIn("HTTP 401", str(ctx.exception))
        self.assertIn("Invalid token", str(ctx.exception))
        self.assertEqual(ctx.exception.status, 401)


class HaomaoAttemptTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.config = load_config(ROOT)
        self.spec = resolve_model(self.config, "seedance-2.0-fast")
        self.body = build_body(self.spec, "p", 5, "9:16")

    def tearDown(self):
        self.tmp.cleanup()

    def test_prepare_submit_status_collect(self):
        prepared = prepare_attempt(self.root, "ads-test", "step_final-haomao-1", self.spec, "p", self.body)
        self.assertEqual(prepared["status"], "prepared")
        self.assertEqual(prepared["provider"], "haomao")
        directory = attempt_dir(self.root, "ads-test", "step_final-haomao-1")
        self.assertEqual(directory.name, "haomao")
        self.assertTrue((directory / "prompt.txt").is_file())

        client = FakeClient()
        task = submit_attempt(client, self.root, "ads-test", "step_final-haomao-1")
        self.assertEqual(task["id"], "cgt-test")
        self.assertEqual(len(client.created), 1)
        self.assertEqual(client.created[0]["content"][0]["text"], "p")

        current = status_attempt(client, self.root, "ads-test", "step_final-haomao-1")
        self.assertEqual(current["status"], "succeeded")
        result = collect_attempt(client, self.root, "ads-test", "step_final-haomao-1")
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["task_id"], "cgt-test")
        self.assertTrue(Path(result["file"]).is_file())

    def test_second_submit_is_refused(self):
        prepare_attempt(self.root, "ads-test", "a-1", self.spec, "p", self.body)
        client = FakeClient()
        submit_attempt(client, self.root, "ads-test", "a-1")
        submit_attempt(client, self.root, "ads-test", "a-1")  # idempotent: returns recorded task
        self.assertEqual(len(client.created), 1)
        # A different request on the same attempt must not silently replace it.
        with self.assertRaises(HaomaoError):
            prepare_attempt(self.root, "ads-test", "a-1", self.spec, "other", build_body(self.spec, "other", 5, "9:16"))

    def test_prepare_requires_same_body_for_replay(self):
        prepare_attempt(self.root, "ads-test", "a-2", self.spec, "p", self.body)
        again = prepare_attempt(self.root, "ads-test", "a-2", self.spec, "p", self.body)
        self.assertEqual(again["request_hash"], haomao_video.base.request_hash(self.body))


def _png_bytes(size=(48, 48)):
    output = io.BytesIO()
    Image.new("RGB", size, (120, 120, 120)).save(output, format="PNG")
    return output.getvalue()


class HaomaoStageTests(unittest.TestCase):
    """The stage must prepare and submit a Haomao attempt exactly like it does for YY."""

    def _root(self, folder: Path) -> Path:
        root = folder
        (root / "config/haomao").mkdir(parents=True)
        (root / "config/haomao/models.json").write_bytes((ROOT / "config/haomao/models.json").read_bytes())
        run = root / "runs/ads-00000000000000aa"
        for name in ("p.png", "m.png", "room.png"):
            (run / "inputs").mkdir(parents=True, exist_ok=True)
            (run / "inputs" / name).write_bytes(_png_bytes())
        (root / ".agents/skills/ecommerce-hosts").mkdir(parents=True)
        (root / ".agents/skills/ecommerce-hosts/assets.json").write_text('{"assets": {}}')
        (root / ".agents/skills/ecommerce-locations").mkdir(parents=True)
        (root / ".agents/skills/ecommerce-locations/assets.json").write_text(json.dumps({
            "assets": {"P001": {"file": "room.png", "sha256": "x", "bytes": 1}}
        }))
        (root / ".agents/skills/ecommerce-locations/room.png").write_bytes(_png_bytes())
        return run

    def test_prepare_writes_haomao_attempt_with_content_body(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            run = self._root(root)
            state = {"run_id": run.name, "steps": {}}
            saves = []
            with mock.patch.object(haomao_video, "_tos_for", return_value=None):
                video_stage._prepare_haomao_attempt(
                    root, run, state,
                    SimpleNamespace(name="seedance-2.0-haomao", provider="haomao"),
                    [{"skill": "ecommerce-locations", "assetId": "P001", "role": "reference_image", "label": "room"}],
                    [{"index": 1, "file": "inputs/p.png"}], [1],
                    [{"file": "inputs/m.png"}], "### 全片设定\n测试", "# 本次参考素材\n测试",
                    {"duration": 5, "ratio": "9:16", "resolution": "480p", "generate_audio": True},
                    lambda path, value: (path.parent.mkdir(parents=True, exist_ok=True),
                                         path.write_text(json.dumps(value, ensure_ascii=False))),
                    False, model_id="seedance-2.0",
                )
            step = state["steps"]["step_final"]
            self.assertEqual(step["provider"], "haomao")
            self.assertEqual(step["model"], "seedance-2.0")
            self.assertEqual(step["settings"]["resolution"], "480p")
            request_file = run / step["attempt"] / "haomao" / "request.json"
            body = json.loads(request_file.read_text())["request"]
            self.assertEqual(body["model"], "seedance-2.0")
            self.assertEqual(body["resolution"], "480p")
            self.assertEqual(body["content"][0]["type"], "text")
            self.assertEqual([c["type"] for c in body["content"]].count("image_url"), 3)
            self.assertTrue(body["generate_audio"])
            prepare_request = json.loads((run / step["attempt"] / "prepare-request.json").read_text())
            self.assertEqual(prepare_request["provider"], "haomao")
            self.assertEqual(prepare_request["transport"], "tos")

    def test_submit_and_collect_use_the_haomao_task_identity(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            run = root / "runs/ads-00000000000000ab"
            attempt = run / "attempts/step_final-haomao-test"
            (attempt / "haomao").mkdir(parents=True)
            state = {"run_id": run.name, "steps": {"step_final": {
                "provider": "haomao", "status": "prepared", "attempt": "attempts/step_final-haomao-test"}}}
            saved = []
            with mock.patch.object(video_stage, "_local_client", return_value=object()), \
                 mock.patch.object(haomao_video, "submit_attempt", return_value={"id": "cgt-1", "status": "queued"}) as submit:
                video_stage.submit_video(None, run, state, lambda path, value: saved.append((path, value)))
            self.assertEqual(submit.call_args.args[2:], (run.name, "step_final-haomao-test"))
            self.assertEqual(state["steps"]["step_final"]["task_id"], "cgt-1")
            attempt.joinpath("haomao/result.json").write_text("{}")
            with mock.patch.object(video_stage, "_local_client", return_value=object()), \
                 mock.patch.object(haomao_video, "status_attempt", return_value={"id": "cgt-1", "status": "succeeded"}), \
                 mock.patch.object(haomao_video, "collect_attempt", return_value={"task_id": "cgt-1", "file": "video.mp4", "sha256": "abc"}):
                video_stage.collect_video(None, run, state, lambda path, value: saved.append((path, value)))
            self.assertEqual(state["steps"]["step_final"]["status"], "completed")
            self.assertEqual(state["steps"]["step_final"]["result"], "attempts/step_final-haomao-test/haomao/result.json")


if __name__ == "__main__":
    unittest.main()
