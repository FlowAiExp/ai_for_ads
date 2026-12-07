import base64
import hashlib
import copy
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
import yy_video
from yy_video import (TosStore, YYClient, YYError, attempt_dir, build_body, collect_attempt,
                      load_config, prepare_attempt, resolve_model, status_attempt,
                      submit_attempt)

ROOT = Path(__file__).resolve().parents[1]


class FakeResponse:
    def __init__(self, body=b"{}", status=200, headers=None):
        self._body = body
        self.status = status
        self.headers = headers or {"Content-Type": "application/json"}

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class FakeClient:
    def __init__(self):
        self.created = []
        self.status_reply = {"id": "cmx-test", "status": "completed", "model": "yy-v-n82b"}
        self.downloaded = []

    def create(self, body, idempotency_key):
        self.created.append((body, idempotency_key))
        return {"id": "cmx-test", "status": "queued", "model": body["model"]}

    def status(self, task_id):
        return {**self.status_reply, "id": task_id}

    def download(self, task_id, target):
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"x" * 32)
        self.downloaded.append((task_id, target))
        return {"file": str(target), "bytes": target.stat().st_size, "sha256": "abc"}


class YYVideoTests(unittest.TestCase):
    def setUp(self):
        self.config = load_config(ROOT)
        self.magi = resolve_model(self.config, "magi-2")
        self.fast = resolve_model(self.config, "yy-v-n93c")
        enabled = copy.deepcopy(self.config)
        for variant in enabled["models"]["seedance-2.0"]["variants"]:
            if variant["id"] == "yy-v-j933":
                variant["status"] = "available"
        self.j933 = resolve_model(enabled, "yy-v-j933")
        self.full = resolve_model(self.config, "seedance-2.0")
        self.default25 = resolve_model(self.config)
        self.live = resolve_model(self.config, "yy-v-z01f")

    def test_model_catalog_matches_provider_rules(self):
        self.assertEqual(self.magi.model_id, "yy-v-k1mg")
        self.assertEqual(self.magi.resolution, "1080p")
        self.assertEqual(self.magi.max_prompt_chars, 15000)
        self.assertEqual(self.magi.max_images, 10)
        self.assertEqual(self.magi.durations, tuple(range(4, 13)))
        self.assertEqual(self.fast.model_id, "yy-v-n93c")
        self.assertEqual(self.fast.max_prompt_chars, 5000)
        self.assertEqual(self.fast.durations, tuple(range(4, 16)))
        self.assertEqual(self.fast.max_videos, 3)
        self.assertEqual(self.full.model_id, "yy-v-n93c")
        self.assertEqual(self.full.max_prompt_chars, 5000)
        self.assertEqual(self.j933.max_prompt_chars, 20000)
        self.assertEqual(self.j933.price_yuan, 3.0)
        self.assertEqual(self.full.credits, 35)
        self.assertEqual(resolve_model(self.config, "yy-v-z07g").price_yuan, 9.4)
        self.assertEqual(resolve_model(self.config, "seedance-2.0").model_id, "yy-v-n93c")
        self.assertEqual(resolve_model(self.config, "magi-2").model_id, "yy-v-k1mg")
        j933 = next(v for v in self.config["models"]["seedance-2.0"]["variants"] if v["id"] == "yy-v-j933")
        self.assertEqual(j933["status"], "unavailable")
        self.assertEqual(self.default25.model_id, "yy-v-z02g")
        self.assertEqual(self.default25.max_prompt_chars, 45000)
        self.assertEqual(self.live.model_id, "yy-v-z01f")
        self.assertEqual(self.live.max_prompt_chars, 20000)
        self.assertEqual(self.live.max_images, 30)
        self.assertEqual(self.j933.key, "seedance-2.0")
        self.assertEqual(resolve_model(self.config, "yy-v-n93c").key, "seedance-2.0")
        self.assertEqual(resolve_model(self.config, "seedance-2.5").model_id, "yy-v-z02g")
        self.assertEqual(resolve_model(self.config).model_id, "yy-v-z02g")
        disabled = copy.deepcopy(self.config)
        for variant in disabled["models"]["magi-2"]["variants"]:
            variant["status"] = "unavailable"
        with self.assertRaises(YYError):
            resolve_model(disabled, "magi-2")

    def test_prompt_limit_is_enforced_per_variant(self):
        with self.assertRaises(YYError):
            build_body(self.full, "x" * 5001, 5, "9:16")
        body = build_body(self.j933, "x" * 15000, 5, "9:16")
        self.assertEqual(len(body["prompt"]), 15000)

    def test_settings_enforce_model_duration_resolution_and_ratio(self):
        self.assertEqual(self.magi.settings(10, "9:16")["resolution"], "1080p")
        with self.assertRaises(YYError):
            self.magi.settings(3, "9:16")
        with self.assertRaises(YYError):
            self.magi.settings(15, "9:16")
        with self.assertRaises(YYError):
            self.magi.settings(10, "2:1")
        with self.assertRaises(YYError):
            self.magi.settings(10, "9:16", "720p")
        with self.assertRaises(YYError):
            self.fast.settings(16, "9:16")
        with self.assertRaises(YYError):
            self.live.settings(4, "9:16")
        self.assertEqual(self.live.settings(30, "9:16")["resolution"], "720p")

    def test_build_body_uses_images_and_optional_service_tier(self):
        body = build_body(self.fast, "test", 15, "9:16", service_tier="turbo",
                          images=["https://example.com/a.jpg"],
                          videos=["https://example.com/a.mp4"],
                          audios=["https://example.com/a.mp3"])
        self.assertEqual(body["model"], "yy-v-n93c")
        self.assertEqual(body["duration"], 15)
        self.assertEqual(body["ratio"], "9:16")
        self.assertEqual(body["resolution"], "720p")
        self.assertEqual(body["service_tier"], "turbo")
        self.assertEqual(body["images"], ["https://example.com/a.jpg"])
        self.assertEqual(body["videos"], ["https://example.com/a.mp4"])
        self.assertEqual(body["audios"], ["https://example.com/a.mp3"])
        self.assertNotIn("seconds", body)
        with self.assertRaises(YYError):
            build_body(self.fast, "test", 5, "9:16", images=["https://x"] * 10)

    @staticmethod
    def _png_bytes(size=(10, 10), mode="RGB"):
        output = io.BytesIO()
        Image.new(mode, size, 0).save(output, format="PNG")
        return output.getvalue()

    def test_local_reference_preserves_original_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ref.png"
            original = self._png_bytes((3000, 1200), "RGBA")
            path.write_bytes(original)
            body = build_body(self.magi, "test", 5, "9:16", images=[str(path)])
            prefix = "data:image/png;base64,"
            self.assertTrue(body["images"][0].startswith(prefix))
            self.assertEqual(base64.b64decode(body["images"][0][len(prefix):]), original)
        with self.assertRaises(YYError):
            build_body(self.magi, "", 5, "9:16")

    def test_wav_reference_uses_audio_wav_mime(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "voice.wav"
            path.write_bytes(b"RIFF" + b"\x00" * 12)
            body = build_body(self.magi, "test", 5, "9:16",
                              images=["https://example.com/a.jpg"], audios=[str(path)])
            self.assertTrue(body["audios"][0].startswith("data:audio/wav;base64,"))

    def test_tos_mode_uploads_once_and_records_the_index(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ref.png"
            path.write_bytes(self._png_bytes((20, 20), "RGB"))
            original = path.read_bytes()
            digest = __import__("hashlib").sha256(original).hexdigest()
            index_file = Path(tmp) / "index.json"
            with mock.patch.object(yy_video._tos, "load_credentials", return_value=("ak", "sk")), \
                 mock.patch.object(yy_video._tos, "head_meta", return_value=None), \
                 mock.patch.object(yy_video._tos, "signed_request") as put, \
                 mock.patch.object(yy_video._tos, "presign_get_url",
                                   return_value="https://bucket.example/obj?X-Tos-Expires=86400") as sign:
                put.return_value.__enter__.return_value = None
                store = TosStore("bucket", 86400, index_file=index_file)
                body = build_body(self.magi, "test", 5, "9:16", images=[str(path)], tos=store)
                self.assertEqual(body["images"], ["https://bucket.example/obj?X-Tos-Expires=86400"])
                put.assert_called_once()
                args = put.call_args.args
                self.assertEqual(args[2], "PUT")
                self.assertEqual(args[3], "bucket")
                self.assertEqual(args[4], f"ai-for-ads/assets/{digest}/ref.png")
                self.assertEqual(args[5], original)
                self.assertEqual(args[6], "image/png")
                sign.assert_called_once_with("ak", "sk", "bucket", f"ai-for-ads/assets/{digest}/ref.png", expires=86400)
            recorded = json.loads(index_file.read_text(encoding="utf-8"))
            row = recorded["objects"][digest]
            self.assertEqual(row["bytes"], len(original))
            self.assertEqual(row["tos_uri"], f"tos://bucket/ai-for-ads/assets/{digest}/ref.png")

    def test_tos_reuses_a_manifest_key_without_uploading(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ref.png"
            data = self._png_bytes((20, 20), "RGB")
            path.write_bytes(data)
            key = "ai-for-ads/assets/" + "a" * 64 + "/01.png"
            with mock.patch.object(yy_video._tos, "load_credentials", return_value=("ak", "sk")), \
                 mock.patch.object(yy_video._tos, "head_meta", return_value={"bytes": len(data), "content_type": "image/png"}) as head, \
                 mock.patch.object(yy_video._tos, "signed_request") as put, \
                 mock.patch.object(yy_video._tos, "presign_get_url", return_value="https://signed") as sign:
                store = TosStore("bucket", 86400, index_file=Path(tmp) / "index.json")
                self.assertEqual(store.url(str(path), "image", tos_key=key), "https://signed")
                head.assert_called_once_with("ak", "sk", "bucket", key)
                put.assert_not_called()
                sign.assert_called_once_with("ak", "sk", "bucket", key, expires=86400)

    def test_tos_reuses_an_indexed_object_without_uploading(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ref.png"
            data = self._png_bytes((20, 20), "RGB")
            path.write_bytes(data)
            digest = __import__("hashlib").sha256(data).hexdigest()
            key = f"ai-for-ads/assets/{digest}/ref.png"
            index_file = Path(tmp) / "index.json"
            index_file.write_text(json.dumps({"schema_version": 1, "objects": {
                digest: {"sha256": digest, "tos_uri": f"tos://bucket/{key}", "bytes": len(data)}}}), encoding="utf-8")
            with mock.patch.object(yy_video._tos, "load_credentials", return_value=("ak", "sk")), \
                 mock.patch.object(yy_video._tos, "head_meta", return_value={"bytes": len(data), "content_type": "image/png"}), \
                 mock.patch.object(yy_video._tos, "signed_request") as put, \
                 mock.patch.object(yy_video._tos, "presign_get_url", return_value="https://signed"):
                store = TosStore("bucket", 86400, index_file=index_file)
                self.assertEqual(store.url(str(path), "image"), "https://signed")
                put.assert_not_called()

    def test_tos_refuses_a_mismatched_manifest_object(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ref.png"
            data = self._png_bytes((20, 20), "RGB")
            path.write_bytes(data)
            key = "ai-for-ads/assets/" + "b" * 64 + "/01.png"
            with mock.patch.object(yy_video._tos, "load_credentials", return_value=("ak", "sk")), \
                 mock.patch.object(yy_video._tos, "head_meta", return_value={"bytes": len(data) + 1, "content_type": "image/png"}), \
                 mock.patch.object(yy_video._tos, "signed_request") as put:
                store = TosStore("bucket", 86400, index_file=Path(tmp) / "index.json")
                with self.assertRaises(YYError):
                    store.url(str(path), "image", tos_key=key)
                put.assert_not_called()

    def test_tos_body_accepts_manifest_items(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ref.png"
            data = self._png_bytes((20, 20), "RGB")
            path.write_bytes(data)
            key = "ai-for-ads/assets/" + "c" * 64 + "/01.png"
            with mock.patch.object(yy_video._tos, "load_credentials", return_value=("ak", "sk")), \
                 mock.patch.object(yy_video._tos, "head_meta", return_value={"bytes": len(data), "content_type": "image/png"}), \
                 mock.patch.object(yy_video._tos, "signed_request") as put, \
                 mock.patch.object(yy_video._tos, "presign_get_url", return_value="https://signed"):
                store = TosStore("bucket", 86400, index_file=Path(tmp) / "index.json")
                body = build_body(self.magi, "test", 5, "9:16",
                                  images=[{"path": str(path), "tos_key": key}], tos=store)
                self.assertEqual(body["images"], ["https://signed"])
                put.assert_not_called()

    def test_default_transport_is_tos_and_inline_is_explicit(self):
        store = yy_video._tos_for(SimpleNamespace(inline=False, tos_expires=None), self.config)
        self.assertEqual(store.bucket, self.config["tos"]["bucket"])
        self.assertEqual(store.expires, 86400)
        self.assertIsNone(yy_video._tos_for(SimpleNamespace(inline=True, tos_expires=None), self.config))

    def test_api_key_can_come_from_dsh_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = Path(tmp) / ".env"
            env.write_text("YINGYUE_API_KEY=from-dotenv\n", encoding="utf-8")
            with mock.patch.object(yy_video, "DSH_ENV", env), mock.patch.dict("os.environ", {}, clear=False):
                import os
                os.environ.pop("YINGYUE_API_KEY", None)
                self.assertEqual(yy_video._api_key(SimpleNamespace(api_key=None), self.config), "from-dotenv")

    def test_png_bytes_named_jpg_upload_as_png(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ref.jpg"
            data = self._png_bytes((20, 20), "RGB")
            path.write_bytes(data)
            digest = __import__("hashlib").sha256(data).hexdigest()
            with mock.patch.object(yy_video._tos, "load_credentials", return_value=("ak", "sk")), \
                 mock.patch.object(yy_video._tos, "head_meta", return_value=None), \
                 mock.patch.object(yy_video._tos, "signed_request") as put, \
                 mock.patch.object(yy_video._tos, "presign_get_url", return_value="https://signed"):
                put.return_value.__enter__.return_value = None
                store = TosStore("bucket", 86400, index_file=Path(tmp) / "index.json")
                store.url(str(path), "image")
                args = put.call_args.args
                self.assertEqual(args[4], f"ai-for-ads/assets/{digest}/ref.png")
                self.assertEqual(args[6], "image/png")

    def test_tos_replaces_a_stored_object_with_the_wrong_media_type(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ref.png"
            data = self._png_bytes((20, 20), "RGB")
            path.write_bytes(data)
            digest = __import__("hashlib").sha256(data).hexdigest()
            old_key = f"ai-for-ads/assets/{digest}/01.jpg"
            with mock.patch.object(yy_video._tos, "load_credentials", return_value=("ak", "sk")), \
                 mock.patch.object(yy_video._tos, "head_meta",
                                   return_value={"bytes": len(data), "content_type": "image/jpeg"}), \
                 mock.patch.object(yy_video._tos, "signed_request") as put, \
                 mock.patch.object(yy_video._tos, "presign_get_url", return_value="https://signed") as sign:
                put.return_value.__enter__.return_value = None
                store = TosStore("bucket", 86400, index_file=Path(tmp) / "index.json")
                self.assertEqual(store.url(str(path), "image", tos_key=old_key), "https://signed")
                put.assert_called_once()
                self.assertEqual(put.call_args.args[4], f"ai-for-ads/assets/{digest}/ref.png")
                self.assertEqual(put.call_args.args[6], "image/png")
                sign.assert_called_once_with("ak", "sk", "bucket", f"ai-for-ads/assets/{digest}/ref.png", expires=86400)

    def test_tos_public_read_returns_an_unsigned_link(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ref.png"
            data = self._png_bytes((20, 20), "RGB")
            path.write_bytes(data)
            key = "ai-for-ads/assets/" + "d" * 64 + "/01.png"
            with mock.patch.object(yy_video._tos, "load_credentials", return_value=("ak", "sk")), \
                 mock.patch.object(yy_video._tos, "head_meta",
                                   return_value={"bytes": len(data), "content_type": "image/png"}), \
                 mock.patch.object(yy_video._tos, "presign_get_url") as sign, \
                 mock.patch.object(yy_video._tos, "signed_request") as put:
                store = TosStore("bucket", 86400, index_file=Path(tmp) / "index.json", public_read=True)
                url = store.url(str(path), "image", tos_key=key)
                self.assertEqual(url, "https://bucket.tos-cn-beijing.volces.com/" + key)
                sign.assert_not_called()
                put.assert_not_called()

    def test_clean_image_strips_exif_and_keeps_clean_bytes(self):
        exif = Image.Exif()
        exif[0x0112] = 3
        buffer = io.BytesIO()
        Image.new("RGB", (800, 600), (10, 20, 30)).save(buffer, format="JPEG", exif=exif)
        dirty = buffer.getvalue()
        cleaned = yy_video._clean_image(dirty)
        self.assertFalse(bool(Image.open(io.BytesIO(cleaned)).getexif()))
        self.assertEqual(Image.open(io.BytesIO(cleaned)).size, (800, 600))
        clean = self._png_bytes((800, 600), "RGB")
        self.assertIs(yy_video._clean_image(clean), clean)

    def test_clean_cache_skips_reencoding_on_later_prepares(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ref.jpg"
            exif = Image.Exif()
            exif[0x0112] = 3
            buffer = io.BytesIO()
            Image.new("RGB", (40, 30), (10, 20, 30)).save(buffer, format="JPEG", exif=exif)
            path.write_bytes(buffer.getvalue())
            index_file = Path(tmp) / "index.json"
            calls = []
            real = yy_video._clean_image

            def counting(data, quality=95, max_edge=4096, min_edge=512):
                calls.append(quality)
                return real(data, quality, max_edge, min_edge)

            cleaned = real(path.read_bytes(), 95, 4096, 512)
            with mock.patch.object(yy_video, "_clean_image", side_effect=counting), \
                 mock.patch.object(yy_video._tos, "load_credentials", return_value=("ak", "sk")), \
                 mock.patch.object(yy_video._tos, "signed_request") as put, \
                 mock.patch.object(yy_video._tos, "presign_get_url", return_value="https://signed"):
                put.return_value.__enter__.return_value = None
                store = TosStore("bucket", 86400, index_file=index_file, clean_metadata=True)
                with mock.patch.object(yy_video._tos, "head_meta", return_value=None):
                    store.url(str(path), "image")
                self.assertEqual(len(calls), 1)
                with mock.patch.object(yy_video._tos, "head_meta",
                                       return_value={"bytes": len(cleaned), "content_type": "image/jpeg"}):
                    store.url(str(path), "image")
                self.assertEqual(len(calls), 1)
                self.assertEqual(calls[0], 95)

    def test_clean_image_applies_exif_orientation(self):
        exif = Image.Exif()
        exif[0x0112] = 6
        buffer = io.BytesIO()
        Image.new("RGB", (800, 600), (10, 20, 30)).save(buffer, format="JPEG", exif=exif)
        cleaned = yy_video._clean_image(buffer.getvalue())
        image = Image.open(io.BytesIO(cleaned))
        self.assertEqual(image.size, (600, 800))
        self.assertFalse(bool(image.getexif()))

    def test_tos_expiry_is_bounded(self):
        with self.assertRaises(YYError):
            TosStore("bucket", 0)
        with self.assertRaises(YYError):
            TosStore("bucket", 7 * 86400 + 1)
        with self.assertRaises(YYError):
            TosStore("", 86400)

    def test_client_sends_bearer_and_idempotency_key(self):
        calls = []

        def opener(req, timeout=60):
            calls.append(req)
            return FakeResponse(b'{"id":"cmx-test","status":"queued"}')

        client = YYClient("https://yingyue.video", "secret", opener=opener)
        reply = client.create({"model": "m"}, "11111111-1111-1111-1111-111111111111")
        self.assertEqual(reply["id"], "cmx-test")
        req = calls[0]
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(req.headers["Authorization"], "Bearer secret")
        self.assertEqual(req.headers["Idempotency-key"], "11111111-1111-1111-1111-111111111111")
        self.assertEqual(json.loads(req.data), {"model": "m"})

    def test_prepare_submit_status_collect_and_replay(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            body = build_body(self.magi, "test", 5, "9:16")
            prepared = prepare_attempt(root, "ads-0000000000000001", "step_final-yy-test",
                                       self.magi, "test", body)
            self.assertEqual(prepared["status"], "prepared")
            fake = FakeClient()
            task = submit_attempt(fake, root, "ads-0000000000000001", "step_final-yy-test")
            self.assertEqual(task["id"], "cmx-test")
            self.assertEqual(len(fake.created), 1)
            self.assertEqual(fake.created[0][1], prepared["idempotency_key"])
            self.assertEqual(submit_attempt(fake, root, "ads-0000000000000001", "step_final-yy-test")["id"], "cmx-test")
            self.assertEqual(len(fake.created), 1)
            current = status_attempt(fake, root, "ads-0000000000000001", "step_final-yy-test")
            self.assertEqual(current["status"], "completed")
            result = collect_attempt(fake, root, "ads-0000000000000001", "step_final-yy-test")
            self.assertEqual(result["status"], "completed")
            self.assertTrue((attempt_dir(root, "ads-0000000000000001", "step_final-yy-test") / "video.mp4").is_file())

    def test_prepare_rejects_changed_request_for_same_attempt(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            body = build_body(self.magi, "one", 5, "9:16")
            prepare_attempt(root, "ads-0000000000000002", "step_final-yy-test", self.magi, "one", body)
            with self.assertRaises(YYError):
                prepare_attempt(root, "ads-0000000000000002", "step_final-yy-test",
                                self.magi, "two", build_body(self.magi, "two", 5, "9:16"))


if __name__ == "__main__":
    unittest.main()
