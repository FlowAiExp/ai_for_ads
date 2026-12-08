"""Background pipeline executor for ai_for_ads web service."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from server.config import Settings
from server.store import Store, new_id, utc_now

HOST_MAP = {
    "auto": ("Z001", "C002"),
    "鹿鹿": ("Z001", "C002"),
    "Z001": ("Z001", "C002"),
}

LOCATION_MAP = {
    "auto": "P001",
    "美式客厅": "P001",
    "P001": "P001",
    "户外湖边木栈桥": "P002",
    "P002": "P002",
}

VOICE_MAP = {
    "en": "英文",
    "英文": "英文",
    "zh": "中文",
    "中文": "中文",
}

# Lean/v20261208 is the talking-head (口播) preset shared with video_gen: its step0..step4
# PEs are the ones the direct backend loads per stage, and its image pool is mixed
# (product and matching images uploaded together), so matching assets join rel_images.
ANCHOR_PROMPT_SET = "anchor/lean/v20261208"
MIXED_POOL_PROMPT_SETS = {ANCHOR_PROMPT_SET}


# Text stages whose prompt chain declares a compulsory review. The web runner must
# collect that review before starting the next stage: step4 requires the previous
# stage's review to be completed, not merely submitted.
REVIEW_STAGES = ("step2",)


class PipelineRunner:
    def __init__(self, settings: Settings, store: Store):
        self.settings = settings
        self.store = store
        self._executor = ThreadPoolExecutor(max_workers=settings.max_concurrent_runs, thread_name_prefix="ads-run")
        self._active_lock = threading.Lock()
        self._active_runs: set[str] = set()

    def start(self) -> None:
        self.settings.runs_dir.mkdir(parents=True, exist_ok=True)
        self.settings.assets_cache_dir.mkdir(parents=True, exist_ok=True)
        queued = self.store.recover_inflight_runs()
        for run_id in queued:
            self.enqueue(run_id)

    def shutdown(self) -> None:
        self._executor.shutdown(wait=False)

    def is_busy(self, run_id: str) -> bool:
        with self._active_lock:
            return run_id in self._active_runs

    def enqueue(self, run_id: str) -> None:
        self._executor.submit(self._run_wrapper, run_id)

    def _subprocess_env(self) -> dict[str, str]:
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        env["RUNS_DIR"] = str(self.settings.runs_dir)
        env["ASSETS_CACHE_DIR"] = str(self.settings.assets_cache_dir)
        env["TEXT_BACKEND"] = self.settings.text_backend
        env["DIRECT_PROVIDER"] = self.settings.direct_provider
        if self.settings.ark_api_key:
            env["ARK_API_KEY"] = self.settings.ark_api_key
        if self.settings.ark_base_url:
            env["ARK_BASE_URL"] = self.settings.ark_base_url
        env["DSH_BASE_URL"] = self.settings.dsh_base_url
        env["DSH_COOKIE_FILE"] = str(self.settings.dsh_cookie_file)
        if self.settings.dsh_login_token:
            env["DSH_LOGIN_TOKEN"] = self.settings.dsh_login_token
        if self.settings.tos_bucket:
            env["TOS_BUCKET"] = self.settings.tos_bucket
        if self.settings.tos_region:
            env["TOS_REGION"] = self.settings.tos_region
        if self.settings.tos_endpoint:
            env["TOS_ENDPOINT"] = self.settings.tos_endpoint
        return env

    def _exec(self, run_id: str, stage: str, cmd: list[str], timeout: int = 1200) -> subprocess.CompletedProcess[str]:
        self.store.append_event(run_id, "cmd.start", stage, {"cmd": cmd})
        proc = subprocess.run(
            cmd,
            cwd=str(self.settings.root),
            env=self._subprocess_env(),
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        self.store.append_event(
            run_id,
            "cmd.finished",
            stage,
            {
                "returncode": proc.returncode,
                "stdout": (proc.stdout or "")[-4000:],
                "stderr": (proc.stderr or "")[-4000:],
            },
        )
        return proc

    def _set_stage(self, run_id: str, stages: list[dict[str, Any]], name: str, status: str) -> None:
        now = utc_now()
        for item in stages:
            if item["name"] == name:
                item["status"] = status
                if status == "running" and not item.get("started_at"):
                    item["started_at"] = now
                if status in {"succeeded", "failed", "skipped"}:
                    item["finished_at"] = now
                break
        self.store.update_run(run_id, stages=stages)
        self.store.append_event(run_id, f"stage.{status}", name, {"status": status})

    def _run_wrapper(self, run_id: str) -> None:
        with self._active_lock:
            if run_id in self._active_runs:
                return
            self._active_runs.add(run_id)
        try:
            run = self.store.get_run(run_id)
            if not run or run["status"] in {"completed", "cancelled"}:
                return
            if self.store.is_cancel_requested(run_id):
                self.store.update_run(run_id, status="cancelled")
                return
            if self.settings.mock_ai:
                self._execute_mock(run)
            elif run["chain"] == "easy":
                self._execute_easy(run)
            else:
                self._execute_anchor_lean(run)
        except Exception as exc:
            self.store.append_event(run_id, "run.exception", None, {"error": str(exc)})
            self.store.update_run(
                run_id,
                status="failed",
                error={"code": "internal", "message": str(exc)},
            )
        finally:
            with self._active_lock:
                self._active_runs.discard(run_id)

    def _archive_video(self, run: dict[str, Any], source_video: Path, video_meta: dict[str, Any]) -> None:
        run_id = run["id"]
        vid_id = new_id("vid")
        dest = self.settings.data_dir / "videos" / f"{vid_id}.mp4"
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source_video, dest)
        data = dest.read_bytes()
        sha256 = hashlib.sha256(data).hexdigest()

        inputs = run.get("inputs") or {}
        snapshot = inputs.get("product_snapshot") or {}
        product_name = snapshot.get("name") or "未命名商品"
        mode_label = "简易创作" if run["mode"] == "simple" else "主播种草"
        poster_ids = snapshot.get("image_asset_ids") or []
        poster_asset_id = poster_ids[0] if poster_ids else None

        self.store.create_video(
            video_id=vid_id,
            run_id=run_id,
            product_id=run.get("product_id"),
            name=f"{product_name} · {mode_label}",
            file_path=str(dest),
            sha256=sha256,
            size_bytes=len(data),
            poster_asset_id=poster_asset_id,
        )
        video_meta.update(
            {
                "status": "completed",
                "artifact_id": vid_id,
                "sha256": sha256,
            }
        )
        self.store.update_run(run_id, status="completed", video=video_meta, clear_error=True)
        self.store.append_event(run_id, "run.completed", "step_final", {"video_id": vid_id, "sha256": sha256})

    # ------------------------------------------------------------------
    # MOCK_AI mode (zero-cost end-to-end verification)
    # ------------------------------------------------------------------
    def _execute_mock(self, run: dict[str, Any]) -> None:
        run_id = run["id"]
        stages = list(run["stages"])
        video = dict(run["video"])
        self.store.update_run(run_id, status="running")
        for st in stages:
            if self.store.is_cancel_requested(run_id):
                self.store.update_run(run_id, status="cancelled")
                return
            self._set_stage(run_id, stages, st["name"], "running")
            time.sleep(0.8)
            self._set_stage(run_id, stages, st["name"], "succeeded")
        video["status"] = "processing"
        self.store.update_run(run_id, status="video_processing", video=video)
        time.sleep(1.0)
        demo_mp4 = self.settings.root / "assets" / "ui-previews" / "demo-shoes-clip-a.mp4"
        if not demo_mp4.is_file():
            demo_mp4 = self.settings.data_dir / "mock_placeholder.mp4"
            demo_mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom")
        self._archive_video(run, demo_mp4, video)

    # ------------------------------------------------------------------
    # Easy mode (`scripts/easy_video.py`)
    # ------------------------------------------------------------------
    def _execute_easy(self, run: dict[str, Any]) -> None:
        run_id = run["id"]
        stages = list(run["stages"])
        video = dict(run["video"])
        inputs = run["inputs"]
        snapshot = inputs.get("product_snapshot") or {}
        params = inputs.get("params") or {}
        notes = inputs.get("notes") or {}

        self.store.update_run(run_id, status="running")
        self._set_stage(run_id, stages, "step_final", "running")

        case_dir = self.settings.data_dir / "cases" / run_id
        case_dir.mkdir(parents=True, exist_ok=True)
        product_name = re.sub(r"[\r\n]+", " ", str(snapshot.get("name") or "")).strip()[:80]
        detail_body = str(snapshot.get("detail") or "").strip()
        full_detail = f"商品名称：{product_name}\n{detail_body}" if product_name else detail_body

        easy_input = {
            "商品详情": full_detail,
            "搭配要求": str(notes.get("matching") or "").strip(),
            "视频提示词": str(inputs.get("prompt") or "").strip(),
            "制作参数": {
                "视频时长": int(params.get("duration") or 10),
                "清晰度": str(params.get("resolution") or "720p"),
                "画幅": str(params.get("ratio") or "9:16"),
            },
            "是否人脸遮盖": "否",
        }
        input_path = case_dir / "input.json"
        input_path.write_text(json.dumps(easy_input, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        product_files = self._resolve_asset_files(snapshot.get("image_asset_ids") or [])
        matching_files = self._resolve_asset_files(inputs.get("matching_asset_ids") or [])
        if not product_files:
            raise RuntimeError("No product images available for easy mode run")

        init_cmd = [
            sys.executable,
            "-B",
            "scripts/easy_video.py",
            "--runs-root",
            str(self.settings.runs_dir),
            "init",
            "--input",
            str(input_path),
        ]
        for p in product_files:
            init_cmd.extend(["--image", str(p)])
        for m in matching_files:
            init_cmd.extend(["--matching", str(m)])

        proc = self._exec(run_id, "step_final", init_cmd, timeout=120)
        if proc.returncode != 0:
            self._fail_run(run_id, stages, "step_final", "stage_failed", proc.stdout or proc.stderr)
            return
        pipeline_run_id = Path(proc.stdout.strip().splitlines()[-1].strip()).name
        self.store.update_run(run_id, pipeline_run_id=pipeline_run_id)

        prep_cmd = [
            sys.executable,
            "-B",
            "scripts/easy_video.py",
            "--runs-root",
            str(self.settings.runs_dir),
            "prepare",
            "--run-id",
            pipeline_run_id,
        ]
        proc = self._exec(run_id, "step_final", prep_cmd, timeout=300)
        if proc.returncode != 0:
            self._fail_run(run_id, stages, "step_final", "provider_error", proc.stdout or proc.stderr)
            return

        if self.store.is_cancel_requested(run_id):
            self.store.update_run(run_id, status="cancelled")
            return

        submit_cmd = [
            sys.executable,
            "-B",
            "scripts/easy_video.py",
            "--runs-root",
            str(self.settings.runs_dir),
            "submit",
            "--run-id",
            pipeline_run_id,
        ]
        proc = self._exec(run_id, "step_final", submit_cmd, timeout=180)
        if proc.returncode != 0:
            self._fail_run(run_id, stages, "step_final", "provider_error", proc.stdout or proc.stderr)
            return
        try:
            sub_info = json.loads(proc.stdout)
            video["task_id"] = sub_info.get("id") or sub_info.get("task_id")
        except Exception:
            pass
        video["status"] = "submitted"
        self.store.update_run(run_id, status="video_submitted", video=video)

        deadline = time.monotonic() + self.settings.video_timeout_seconds
        while time.monotonic() < deadline:
            time.sleep(self.settings.video_poll_seconds)
            status_cmd = [
                sys.executable,
                "-B",
                "scripts/easy_video.py",
                "--runs-root",
                str(self.settings.runs_dir),
                "status",
                "--run-id",
                pipeline_run_id,
            ]
            sproc = self._exec(run_id, "step_final", status_cmd, timeout=120)
            if sproc.returncode != 0:
                continue
            try:
                st_data = json.loads(sproc.stdout)
            except Exception:
                continue
            remote_status = str(st_data.get("status") or "").lower()
            if remote_status in {"completed", "succeeded"}:
                cproc = self._exec(
                    run_id,
                    "step_final",
                    [
                        sys.executable,
                        "-B",
                        "scripts/easy_video.py",
                        "--runs-root",
                        str(self.settings.runs_dir),
                        "collect",
                        "--run-id",
                        pipeline_run_id,
                    ],
                    timeout=300,
                )
                if cproc.returncode != 0:
                    self._fail_run(run_id, stages, "step_final", "provider_error", cproc.stdout or cproc.stderr)
                    return
                video_file = self._find_pipeline_video(pipeline_run_id)
                if not video_file:
                    self._fail_run(run_id, stages, "step_final", "internal", "Collected video file not found")
                    return
                self._set_stage(run_id, stages, "step_final", "succeeded")
                self._archive_video(run, video_file, video)
                return
            if remote_status in {"failed", "cancelled", "expired"}:
                self._fail_run(run_id, stages, "step_final", "provider_error", sproc.stdout)
                return
            video["status"] = "processing"
            self.store.update_run(run_id, status="video_processing", video=video)

        video["status"] = "paused"
        self.store.update_run(
            run_id,
            status="paused",
            video=video,
            error={"code": "provider_error", "message": "Easy video polling timed out; task_id preserved"},
        )

    # ------------------------------------------------------------------
    # Anchor lean mode (`scripts/run_pipeline.py` + `scripts/yy_router.py`)
    # ------------------------------------------------------------------
    def _execute_anchor_lean(self, run: dict[str, Any]) -> None:
        run_id = run["id"]
        stages = list(run["stages"])
        video = dict(run["video"])
        inputs = run["inputs"]
        snapshot = inputs.get("product_snapshot") or {}
        params = inputs.get("params") or {}
        notes = inputs.get("notes") or {}
        host_in = inputs.get("host") or {}

        self.store.update_run(run_id, status="running")

        case_dir = self.settings.data_dir / "cases" / run_id
        images_dir = case_dir / "images"
        matching_dir = case_dir / "matching"
        images_dir.mkdir(parents=True, exist_ok=True)

        product_files = self._resolve_asset_files(snapshot.get("image_asset_ids") or [])
        matching_files = self._resolve_asset_files(inputs.get("matching_asset_ids") or [])
        if ANCHOR_PROMPT_SET in MIXED_POOL_PROMPT_SETS:
            # v20261208 keeps a single mixed image pool; the matching note still travels as 搭配要求.
            product_files = [*product_files, *matching_files]
            matching_files = []
        if not product_files:
            raise RuntimeError("No product images available for anchor mode run")

        rel_images: list[str] = []
        for idx, src in enumerate(product_files, 1):
            dst = images_dir / f"product_{idx:02d}{src.suffix.lower() or '.jpg'}"
            shutil.copyfile(src, dst)
            rel_images.append(f"images/{dst.name}")

        rel_matching: list[dict[str, str]] = []
        matching_note = str(notes.get("matching") or "").strip()
        if matching_files:
            matching_dir.mkdir(parents=True, exist_ok=True)
            for idx, src in enumerate(matching_files, 1):
                dst = matching_dir / f"matching-{idx:02d}{src.suffix.lower() or '.jpg'}"
                shutil.copyfile(src, dst)
                rel_matching.append(
                    {
                        "id": f"matching-{idx:02d}",
                        "file": f"matching/{dst.name}",
                        "说明": matching_note or f"搭配参考图 {idx}",
                    }
                )

        product_name = re.sub(r"[\r\n]+", " ", str(snapshot.get("name") or "")).strip()[:80]
        detail_body = str(snapshot.get("detail") or "").strip()
        full_detail = f"商品名称：{product_name}\n{detail_body}" if product_name else detail_body

        creative_lines: list[str] = []
        feel = str(notes.get("feel") or "").strip()
        if feel and feel != "交给 AI 推荐":
            creative_lines.append(f"视频感觉：{feel}")
        ideas = str(notes.get("ideas") or "").strip()
        if ideas:
            creative_lines.append(f"特别想法：{ideas}")

        presenter_raw = str(host_in.get("presenter") or "auto").strip()
        presenter, default_outfit = HOST_MAP.get(presenter_raw, ("Z001", "C002"))
        outfit = str(host_in.get("outfit") or default_outfit).strip() or default_outfit
        location_raw = str(inputs.get("location") or "auto").strip()
        location = LOCATION_MAP.get(location_raw, "P001")
        voice_raw = str(params.get("voice") or "英文").strip()
        voice = VOICE_MAP.get(voice_raw, voice_raw or "英文")

        pipeline_input: dict[str, Any] = {
            "创作要求": "\n".join(creative_lines),
            "搭配要求": matching_note,
            "商品详情": full_detail,
            "补充文件": [],
            "客户指定主播": presenter,
            "客户指定主播基础穿搭": outfit,
            "场地名字": location,
            "是否人脸遮盖": "否",
            "制作参数": {
                "视频时长": int(params.get("duration") or 15),
                "清晰度": str(params.get("resolution") or "720p"),
                "画幅": str(params.get("ratio") or "9:16"),
                "语音语言": voice,
                "是否生成音频": "是",
                "主播是否出镜": "是",
                "主播是否穿戴": "自动",
                "主播是否口播": "是",
                "画风": "真人感",
                "全片听感": "现场听感",
            },
        }
        if inputs.get("revision_feedback"):
            pipeline_input["重做反馈"] = str(inputs["revision_feedback"]).strip()

        (case_dir / "input.json").write_text(
            json.dumps(pipeline_input, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        case_manifest = {
            "input": "input.json",
            "images": rel_images,
            "matching_images": rel_matching,
        }
        case_path = case_dir / "case.json"
        case_path.write_text(json.dumps(case_manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        self._set_stage(run_id, stages, "step0", "running")

        init_cmd = [
            sys.executable,
            "-B",
            "scripts/run_pipeline.py",
            "--url",
            self.settings.dsh_base_url,
            "--cookies",
            str(self.settings.dsh_cookie_file),
            "init",
            "--case",
            str(case_path),
            "--prompt-set",
            ANCHOR_PROMPT_SET,
        ]
        if self.settings.dsh_server_cwd_root:
            ws_container = self.settings.runs_dir / run_id / "workspace"
            (ws_container / ".tmp").mkdir(parents=True, exist_ok=True)
            server_cwd = str(Path(self.settings.dsh_server_cwd_root) / run_id / "workspace")
            init_cmd.extend(["--server-cwd", server_cwd])

        proc = self._exec(run_id, "step0", init_cmd, timeout=120)
        if proc.returncode != 0:
            self._fail_run(run_id, stages, "step0", "stage_failed", proc.stderr or proc.stdout)
            return

        match = re.search(r"run_id:\s*(ads-[a-f0-9]{16})", proc.stdout)
        if not match:
            self._fail_run(run_id, stages, "step0", "internal", "Unable to parse pipeline run_id from init output")
            return
        pipeline_run_id = match.group(1)
        self.store.update_run(run_id, pipeline_run_id=pipeline_run_id)

        for stage in ("step0", "step1", "step2", "step4"):
            if self.store.is_cancel_requested(run_id):
                self.store.update_run(run_id, status="cancelled")
                return
            self._set_stage(run_id, stages, stage, "running")
            cmd = [
                sys.executable,
                "-B",
                "scripts/run_pipeline.py",
                "--url",
                self.settings.dsh_base_url,
                "--cookies",
                str(self.settings.dsh_cookie_file),
                "run",
                pipeline_run_id,
                stage,
                "--wait",
                str(self.settings.stage_wait_seconds),
            ]
            sproc = self._exec(run_id, stage, cmd, timeout=self.settings.stage_wait_seconds + 180)
            if sproc.returncode != 0:
                self._fail_run(run_id, stages, stage, "stage_failed", sproc.stderr or sproc.stdout)
                return
            if stage in REVIEW_STAGES:
                # The stage's own wait shares its budget with generation, so the review can
                # still be running when the stage returns. Collect it before the next stage,
                # which requires the previous review to be completed.
                collect_cmd = [
                    sys.executable,
                    "-B",
                    "scripts/run_pipeline.py",
                    "--url",
                    self.settings.dsh_base_url,
                    "--cookies",
                    str(self.settings.dsh_cookie_file),
                    "collect",
                    pipeline_run_id,
                    stage,
                    "--wait",
                    str(self.settings.stage_wait_seconds),
                ]
                cproc = self._exec(run_id, stage, collect_cmd, timeout=self.settings.stage_wait_seconds + 180)
                if cproc.returncode != 0:
                    self._fail_run(run_id, stages, stage, "stage_failed", cproc.stderr or cproc.stdout)
                    return
            self._set_stage(run_id, stages, stage, "succeeded")

        if self.store.is_cancel_requested(run_id):
            self.store.update_run(run_id, status="cancelled")
            return

        self._set_stage(run_id, stages, "step_final", "running")
        prep_cmd = [
            sys.executable,
            "-B",
            "scripts/run_pipeline.py",
            "--url",
            self.settings.dsh_base_url,
            "--cookies",
            str(self.settings.dsh_cookie_file),
            "prepare",
            pipeline_run_id,
            "step_final",
        ]
        for idx in range(1, min(len(rel_images), 7) + 1):
            prep_cmd.extend(["--product-index", str(idx)])

        pproc = self._exec(run_id, "step_final", prep_cmd, timeout=300)
        if pproc.returncode != 0:
            self._fail_run(run_id, stages, "step_final", "provider_error", pproc.stderr or pproc.stdout)
            return

        video["status"] = "submitted"
        self.store.update_run(run_id, status="video_submitted", video=video)

        router_cmd = [
            sys.executable,
            "-B",
            "scripts/yy_router.py",
            pipeline_run_id,
            "--timeout",
            str(self.settings.video_timeout_seconds),
            "--poll",
            str(self.settings.video_poll_seconds),
        ]
        rproc = self._exec(
            run_id,
            "step_final",
            router_cmd,
            timeout=self.settings.video_timeout_seconds * 3 + 300,
        )
        if rproc.returncode == 2:
            # 3-error pause budget hit inside yy_router.py; page keeps showing "排队生成中".
            video["status"] = "paused"
            self.store.update_run(
                run_id,
                status="paused",
                video=video,
                error={"code": "provider_error", "message": (rproc.stderr or rproc.stdout)[-2000:]},
            )
            return
        if rproc.returncode != 0:
            self._fail_run(run_id, stages, "step_final", "provider_error", rproc.stderr or rproc.stdout)
            return

        video_file = self._find_pipeline_video(pipeline_run_id)
        if not video_file:
            self._fail_run(run_id, stages, "step_final", "internal", "Generated video.mp4 not found after yy_router")
            return

        # Hydrate final model/task metadata from state.json if available.
        state_file = self.settings.runs_dir / pipeline_run_id / "state.json"
        if state_file.is_file():
            try:
                pstate = json.loads(state_file.read_text(encoding="utf-8"))
                sf = (pstate.get("steps") or {}).get("step_final") or {}
                if sf.get("model"):
                    video["model"] = sf["model"]
                if sf.get("task_id"):
                    video["task_id"] = sf["task_id"]
            except Exception:
                pass

        self._set_stage(run_id, stages, "step_final", "succeeded")
        self._archive_video(run, video_file, video)

    def _fail_run(self, run_id: str, stages: list[dict[str, Any]], stage: str, code: str, detail: str) -> None:
        self._set_stage(run_id, stages, stage, "failed")
        self.store.update_run(
            run_id,
            status="failed",
            error={"code": code, "stage": stage, "message": (detail or "")[-2000:]},
        )

    def _resolve_asset_files(self, asset_ids: list[str]) -> list[Path]:
        files: list[Path] = []
        for aid in asset_ids:
            asset = self.store.get_asset(aid)
            if asset:
                p = Path(asset["file_path"])
                if p.is_file():
                    files.append(p)
        return files

    def _find_pipeline_video(self, pipeline_run_id: str) -> Path | None:
        run_dir = self.settings.runs_dir / pipeline_run_id
        state_file = run_dir / "state.json"
        if state_file.is_file():
            try:
                state = json.loads(state_file.read_text(encoding="utf-8"))
                sf = (state.get("steps") or {}).get("step_final") or {}
                attempt_rel = sf.get("attempt")
                if attempt_rel:
                    cand = run_dir / attempt_rel / "yy" / "video.mp4"
                    if cand.is_file():
                        return cand
            except Exception:
                pass
        matches = sorted(run_dir.glob("attempts/*/yy/video.mp4"), key=lambda p: p.stat().st_mtime, reverse=True)
        return matches[0] if matches else None
