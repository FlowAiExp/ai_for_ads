"""Tests for ECS deployment parameterization, SQLite Store, and FastAPI web service."""
from __future__ import annotations

import io
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import dsh_web
import run_pipeline
from server.config import load_settings
from server.store import Store


class ParameterizationTests(unittest.TestCase):
    def test_runs_root_respects_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"RUNS_DIR": tmp}):
                self.assertEqual(run_pipeline.runs_root(), Path(tmp).resolve())

    def test_default_cookie_file_respects_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "c.txt"
            with mock.patch.dict(os.environ, {"DSH_COOKIE_FILE": str(target)}):
                self.assertEqual(run_pipeline.default_cookie_file(), target.resolve())

    def test_anchor_default_production_passes_validation(self):
        import production
        default_prod = {
            "视频时长": 15,
            "清晰度": "720p",
            "画幅": "9:16",
            "语音语言": "英文",
            "是否生成音频": "是",
            "主播是否出镜": "是",
            "主播是否穿戴": "自动",
            "主播是否口播": "是",
            "画风": "真人感",
            "全片听感": "现场听感",
        }
        normalized = production.normalize_production(default_prod)
        self.assertEqual(normalized["主播是否穿戴"], "自动")
        self.assertEqual(normalized["全片听感"], "现场听感")

    def test_dsh_auto_relogin_on_401(self):
        with tempfile.TemporaryDirectory() as tmp:
            cookie_file = Path(tmp) / "cookies.txt"
            client = dsh_web.DshWeb("http://127.0.0.1:63646/", cookie_file, auto_token="tok-123")

            calls = {"login": 0, "open": 0}

            def fake_login(tok):
                calls["login"] += 1
                self.assertEqual(tok, "tok-123")
                # Populate a dummy cookie so jar is non-empty
                import http.cookiejar
                c = http.cookiejar.Cookie(
                    version=0, name="sid", value="ok", port=None, port_specified=False,
                    domain="127.0.0.1", domain_specified=False, domain_initial_dot=False,
                    path="/", path_specified=True, secure=False, expires=None, discard=True,
                    comment=None, comment_url=None, rest={}, rfc2109=False,
                )
                client.jar.set_cookie(c)

            class FakeResp:
                def __init__(self, body: bytes):
                    self._buf = io.BytesIO(body)
                def __enter__(self):
                    return self
                def __exit__(self, *a):
                    return False
                def read(self, *a):
                    return self._buf.read(*a)

            def fake_open(req, timeout=20):
                calls["open"] += 1
                if calls["open"] == 1:
                    raise dsh_web.urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(b""))
                return FakeResp(b'{"ok": true}')

            with mock.patch.object(client, "login", side_effect=fake_login), \
                 mock.patch.object(client.opener, "open", side_effect=fake_open):
                # Trigger initial login (empty jar), first request returns 401, auto-relogin retries once -> succeeds
                client.jar.clear()
                fake_login("tok-123")
                calls["login"] = 0
                res = client._json("api/test", b"{}", "application/json", 10)
                self.assertEqual(res, {"ok": True})
                self.assertEqual(calls["login"], 1)
                self.assertEqual(calls["open"], 2)


class StoreTests(unittest.TestCase):
    def test_store_crud_idempotency_and_recovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp))
            asset = store.create_asset(
                kind="image",
                filename="shoe.jpg",
                content_type="image/jpeg",
                size_bytes=123,
                sha256="abc123",
                file_path=str(Path(tmp) / "assets" / "shoe.jpg"),
            )
            product = store.create_product(name="通勤鞋", detail="轻便透气", image_asset_ids=[asset["id"]])
            self.assertEqual(product["name"], "通勤鞋")
            self.assertEqual(len(product["images"]), 1)

            run = store.create_run(
                mode="simple",
                chain="easy",
                chain_version="v20261201",
                product_id=product["id"],
                inputs={"product_id": product["id"], "product_snapshot": {"name": "通勤鞋", "detail": "轻便透气", "image_asset_ids": [asset["id"]]}},
                stages=[{"name": "step_final", "status": "running", "started_at": "2026-12-05T00:00:00Z", "finished_at": None}],
                video={"status": "none", "profile": "seedance-2.5-yy"},
            )
            store.save_idempotency("idem-1", run["id"])
            self.assertEqual(store.check_idempotency("idem-1"), run["id"])

            # Failed/paused internal statuses must still display as queued on UI
            store.update_run(run["id"], status="paused", error={"code": "provider_error", "message": "secret"})
            public_run = store.get_run(run["id"])
            self.assertEqual(public_run["display_status"], "queued")
            self.assertIsNone(public_run["error"])

            # Recovery marks running runs as paused (not silently retried)
            store.update_run(run["id"], status="running")
            store.recover_inflight_runs()
            after = store.get_run(run["id"])
            self.assertEqual(after["status"], "paused")
            self.assertEqual(after["stages"][0]["status"], "unknown")


try:
    from fastapi.testclient import TestClient  # type: ignore
    HAS_FASTAPI = True
except Exception:
    HAS_FASTAPI = False


@unittest.skipUnless(HAS_FASTAPI, "fastapi/httpx not installed in current interpreter")
class WebAppIntegrationTests(unittest.TestCase):
    def test_mock_end_to_end_flow(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {
                "DATA_DIR": tmp,
                "RUNS_DIR": str(Path(tmp) / "runs"),
                "MOCK_AI": "true",
                "APP_BASIC_AUTH_USER": "",
                "APP_BASIC_AUTH_PASSWORD": "",
            }
            with mock.patch.dict(os.environ, env):
                import importlib
                import server.app as app_mod
                importlib.reload(app_mod)
                with TestClient(app_mod.app) as client:
                    self.assertEqual(client.get("/health").status_code, 200)
                    meta = client.get("/api/v1/meta").json()
                    self.assertTrue(meta["mock_ai"])

                    # Upload a valid PNG header
                    png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
                    up = client.post("/api/v1/uploads", files={"file": ("demo.png", png_bytes, "image/png")})
                    self.assertEqual(up.status_code, 200, up.text)
                    aid = up.json()["asset_id"]

                    prod = client.post("/api/v1/products", json={"name": "测试鞋", "detail": "轻便舒适", "image_asset_ids": [aid]})
                    self.assertEqual(prod.status_code, 200, prod.text)
                    pid = prod.json()["id"]

                    run_resp = client.post(
                        "/api/v1/runs",
                        headers={"Idempotency-Key": "test-idem-key-1"},
                        json={
                            "mode": "simple",
                            "product_id": pid,
                            "params": {"resolution": "720p", "ratio": "9:16", "duration": 10, "voice": "英文"},
                            "prompt": "镜头推近展示测试鞋细节",
                        },
                    )
                    self.assertEqual(run_resp.status_code, 200, run_resp.text)
                    rid = run_resp.json()["id"]

                    # Idempotency check returns the exact same run
                    dup_resp = client.post(
                        "/api/v1/runs",
                        headers={"Idempotency-Key": "test-idem-key-1"},
                        json={
                            "mode": "simple",
                            "product_id": pid,
                            "params": {"resolution": "720p", "ratio": "9:16", "duration": 10, "voice": "英文"},
                            "prompt": "镜头推近展示测试鞋细节",
                        },
                    )
                    self.assertEqual(dup_resp.json()["id"], rid)

                    # Wait for MOCK_AI worker to finish
                    for _ in range(30):
                        cur = client.get(f"/api/v1/runs/{rid}").json()
                        if cur["display_status"] == "completed":
                            break
                        time.sleep(0.2)
                    self.assertEqual(cur["display_status"], "completed")
                    self.assertIsNotNone(cur["video"]["url"])
                    vid_content = client.get(cur["video"]["url"])
                    self.assertEqual(vid_content.status_code, 200)


if __name__ == "__main__":
    unittest.main()
