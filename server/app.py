"""FastAPI web service implementing docs/web-service-contract.md."""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, File, Header, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from server.config import load_settings
from server.runner import PipelineRunner
from server.store import Store, new_id

ALLOWED_IMAGE_TYPES = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
}
MAX_UPLOAD_BYTES = 19 * 1024 * 1024

settings = load_settings()
store = Store(settings.data_dir)
runner = PipelineRunner(settings, store)


def api_error(status_code: int, code: str, message: str, *, retryable: bool = False, details: dict[str, Any] | None = None) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={
            "error": {
                "code": code,
                "message": message,
                "retryable": retryable,
                "details": details or {},
            }
        },
    )


def _sniff_image_mime(data: bytes, declared: str | None) -> str | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if declared in ALLOWED_IMAGE_TYPES:
        return declared
    return None


@asynccontextmanager
async def lifespan(_app: FastAPI):
    runner.start()
    try:
        yield
    finally:
        runner.shutdown()


app = FastAPI(title="AI Video Studio (ai_for_ads)", version="0.4.0", lifespan=lifespan)

if settings.cors_origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(settings.cors_origins),
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )


@app.middleware("http")
async def basic_auth_middleware(request: Request, call_next):
    # Optional HTTP Basic Auth for public ECS deployments. Health check stays open.
    if settings.basic_auth_user and settings.basic_auth_password and request.url.path != "/health":
        auth = request.headers.get("authorization") or ""
        ok = False
        if auth.startswith("Basic "):
            try:
                decoded = base64.b64decode(auth[6:].strip()).decode("utf-8")
                user, _, pwd = decoded.partition(":")
                ok = secrets.compare_digest(user, settings.basic_auth_user) and secrets.compare_digest(
                    pwd, settings.basic_auth_password
                )
            except Exception:
                ok = False
        if not ok:
            return Response(
                content="Authentication required",
                status_code=401,
                headers={"WWW-Authenticate": 'Basic realm="AI Video Studio"'},
            )
    return await call_next(request)


# Static preview assets & single-page frontend
assets_static_dir = settings.root / "assets"
if assets_static_dir.is_dir():
    app.mount("/assets", StaticFiles(directory=str(assets_static_dir)), name="assets")


@app.get("/", include_in_schema=False)
def index_page():
    html_path = settings.root / "video-creator.html"
    if not html_path.is_file():
        raise HTTPException(status_code=404, detail="video-creator.html not found")
    return FileResponse(str(html_path), media_type="text/html; charset=utf-8")


@app.get("/health")
def health():
    return {
        "ok": True,
        "engine": "gemini-direct",
        "mock_ai": settings.mock_ai,
        "gemini_configured": bool(settings.gemini_api_key),
        "gemini_base_url": settings.gemini_base_url,
        "gemini_vl_model": settings.gemini_vl_model,
        "gemini_llm_model": settings.gemini_llm_model,
        "data_dir": str(settings.data_dir),
        "runs_dir": str(settings.runs_dir),
    }


@app.get("/api/v1/meta")
def get_meta():
    yy_models_path = settings.root / "config" / "yy" / "models.json"
    default_model = "yy-v-z02g"
    if yy_models_path.is_file():
        try:
            yy_cfg = json.loads(yy_models_path.read_text(encoding="utf-8"))
            default_model = yy_cfg.get("default_variant") or default_model
        except Exception:
            pass
    return {
        "version": "0.4.0",
        "mock_ai": settings.mock_ai,
        "chains": {
            "simple": {"chain": "easy", "available": True},
            "host": {"chain": "lean", "available": True},
            "anchor": {"chain": "lean", "available": True},
            "remake": {"chain": "copy", "available": False},
            "comic": {"chain": "comic", "available": False},
        },
        "video": {
            "profile": "seedance-2.5-yy",
            "default_model": default_model,
            "resolution": "720p",
            "ratios": ["9:16", "16:9", "1:1"],
            "durations": [10, 15],
        },
        "hosts": [
            {"id": "Z001", "label": "鹿鹿", "default_outfit": "C002"},
        ],
        "locations": [
            {"id": "P001", "label": "美式客厅", "preview": "/assets/ui-previews/living-room.jpg"},
            {"id": "P002", "label": "户外湖边木栈桥", "preview": "/assets/ui-previews/lakeside-dock.jpg"},
        ],
    }


# ----------------------------------------------------------------------
# Uploads & Assets
# ----------------------------------------------------------------------
@app.post("/api/v1/uploads")
async def upload_file(file: UploadFile = File(...)):
    data = await file.read()
    if not data:
        return api_error(400, "validation_failed", "上传文件不能为空")
    if len(data) > MAX_UPLOAD_BYTES:
        return api_error(400, "validation_failed", "单张图片不能超过 19MB")
    mime = _sniff_image_mime(data, file.content_type)
    if not mime:
        return api_error(400, "validation_failed", "仅支持 JPG、PNG、WEBP 图片")

    ext = ALLOWED_IMAGE_TYPES[mime]
    aid = new_id("asset")
    dest = store.assets_dir / f"{aid}{ext}"
    dest.write_bytes(data)
    sha = hashlib.sha256(data).hexdigest()
    asset = store.create_asset(
        asset_id=aid,
        kind="image",
        filename=(file.filename or f"{aid}{ext}")[:120],
        content_type=mime,
        size_bytes=len(data),
        sha256=sha,
        file_path=str(dest),
    )
    return {
        "asset_id": asset["id"],
        "name": asset["filename"],
        "url": asset["url"],
        "content_type": asset["content_type"],
        "size_bytes": asset["size_bytes"],
        "sha256": asset["sha256"],
    }


@app.get("/api/v1/assets/{asset_id}/content")
def get_asset_content(asset_id: str):
    asset = store.get_asset(asset_id)
    if not asset:
        return api_error(404, "not_found", "素材不存在")
    path = Path(asset["file_path"])
    if not path.is_file():
        return api_error(404, "not_found", "素材文件缺失")
    return FileResponse(str(path), media_type=asset["content_type"])


# ----------------------------------------------------------------------
# Products
# ----------------------------------------------------------------------
class ProductCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=80)
    detail: str = Field(..., min_length=1, max_length=10000)
    image_asset_ids: list[str] = Field(default_factory=list)


class ProductPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=80)
    detail: str | None = Field(default=None, min_length=1, max_length=10000)
    image_asset_ids: list[str] | None = None


@app.get("/api/v1/products")
def list_products():
    return {"items": store.list_products()}


@app.post("/api/v1/products")
def create_product(body: ProductCreate):
    if not body.image_asset_ids:
        return api_error(400, "validation_failed", "请至少上传一张商品图片")
    for aid in body.image_asset_ids:
        if not store.get_asset(aid):
            return api_error(400, "validation_failed", f"商品图片不存在：{aid}")
    # Reuse product with same name per docs/web-service-contract.md §13.4
    existing = store.find_product_by_name(body.name)
    if existing:
        updated = store.update_product(
            existing["id"], name=body.name, detail=body.detail, image_asset_ids=body.image_asset_ids
        )
        return updated
    return store.create_product(name=body.name, detail=body.detail, image_asset_ids=body.image_asset_ids)


@app.get("/api/v1/products/{product_id}")
def get_product(product_id: str):
    product = store.get_product(product_id)
    if not product:
        return api_error(404, "not_found", "商品不存在")
    return product


@app.patch("/api/v1/products/{product_id}")
def patch_product(product_id: str, body: ProductPatch):
    if body.image_asset_ids is not None:
        if not body.image_asset_ids:
            return api_error(400, "validation_failed", "请至少保留一张商品图片")
        for aid in body.image_asset_ids:
            if not store.get_asset(aid):
                return api_error(400, "validation_failed", f"商品图片不存在：{aid}")
    updated = store.update_product(
        product_id, name=body.name, detail=body.detail, image_asset_ids=body.image_asset_ids
    )
    if not updated:
        return api_error(404, "not_found", "商品不存在")
    return updated


@app.delete("/api/v1/products/{product_id}")
def delete_product(product_id: str):
    if not store.delete_product(product_id):
        return api_error(404, "not_found", "商品不存在")
    return {"ok": True, "id": product_id}


# ----------------------------------------------------------------------
# Runs
# ----------------------------------------------------------------------
class HostSelection(BaseModel):
    presenter: str = "auto"
    outfit: str = "C002"


class RunParams(BaseModel):
    resolution: str = "720p"
    ratio: str = "9:16"
    duration: int = 10
    voice: str = "英文"


class RunNotes(BaseModel):
    feel: str = ""
    ideas: str = ""
    matching: str = ""


class RunCreate(BaseModel):
    mode: str
    product_id: str
    host: HostSelection | None = None
    location: str | None = None
    params: RunParams = Field(default_factory=RunParams)
    notes: RunNotes = Field(default_factory=RunNotes)
    prompt: str = ""
    matching_asset_ids: list[str] = Field(default_factory=list)
    enhance: bool = False
    revision_feedback: str | None = None


class RedoRequest(BaseModel):
    revision_feedback: str = ""


class VideoNotePatch(BaseModel):
    note: str = Field("", max_length=200)


def _create_and_enqueue_run(
    *,
    mode: str,
    product: dict[str, Any],
    host: dict[str, str],
    location: str,
    params: dict[str, Any],
    notes: dict[str, str],
    prompt: str,
    matching_asset_ids: list[str],
    revision_feedback: str | None = None,
    parent_run_id: str | None = None,
) -> dict[str, Any]:
    norm_mode = "anchor" if mode in {"host", "anchor"} else mode
    if norm_mode == "simple":
        chain = "easy"
        stages = [{"name": "step_final", "status": "pending", "started_at": None, "finished_at": None}]
    else:
        chain = "lean"
        stages = [
            {"name": name, "status": "pending", "started_at": None, "finished_at": None}
            for name in ("step0", "step1", "step2", "step4", "step_final")
        ]

    inputs = {
        "product_id": product["id"],
        "product_snapshot": {
            "name": product["name"],
            "detail": product["detail"],
            "image_asset_ids": [img["asset_id"] for img in product.get("images") or []],
            "cover_url": (product.get("images") or [{}])[0].get("url", ""),
        },
        "host": host,
        "location": location,
        "params": params,
        "notes": notes,
        "prompt": prompt,
        "matching_asset_ids": matching_asset_ids,
        "revision_feedback": revision_feedback,
    }
    video = {
        "status": "none",
        "profile": "seedance-2.5-yy",
        "model": "yy-v-z02g",
        "quoted_cost_yuan": None,
        "task_id": None,
        "artifact_id": None,
        "sha256": None,
    }
    run = store.create_run(
        mode=norm_mode,
        chain=chain,
        chain_version="v20261201",
        product_id=product["id"],
        inputs=inputs,
        stages=stages,
        video=video,
        parent_run_id=parent_run_id,
    )
    store.append_event(run["id"], "run.created", None, {"mode": norm_mode, "chain": chain})
    runner.enqueue(run["id"])
    return run


@app.get("/api/v1/runs")
def list_runs():
    return {"items": store.list_runs()}


@app.post("/api/v1/runs")
def create_run(body: RunCreate, idempotency_key: str | None = Header(default=None, alias="Idempotency-Key")):
    if idempotency_key:
        existing_id = store.check_idempotency(idempotency_key.strip())
        if existing_id:
            existing = store.get_run(existing_id)
            if existing:
                return existing

    if body.mode in {"remake", "copy", "comic"}:
        return api_error(400, "chain_unavailable", "该模式待开放，暂不能创建任务")
    if body.mode not in {"simple", "host", "anchor"}:
        return api_error(400, "validation_failed", f"不支持的创作模式：{body.mode}")
    if body.mode == "simple" and body.enhance:
        return api_error(400, "chain_unavailable", "AI 剧本增强链路待开放")

    product = store.get_product(body.product_id)
    if not product:
        return api_error(404, "not_found", "商品不存在")
    if not product.get("images"):
        return api_error(400, "validation_failed", "商品缺少图片，请先上传商品图片")

    if body.params.resolution != "720p":
        return api_error(400, "validation_failed", "当前版本仅支持 720p 清晰度")
    if body.params.ratio not in {"9:16", "16:9", "1:1"}:
        return api_error(400, "validation_failed", "不支持的画幅比例")
    if body.params.duration not in {10, 15}:
        return api_error(400, "validation_failed", "视频时长目前支持 10 秒或 15 秒")

    for aid in body.matching_asset_ids:
        if not store.get_asset(aid):
            return api_error(400, "validation_failed", f"搭配参考图不存在：{aid}")

    if body.mode == "simple":
        prompt = body.prompt.strip()
        if not prompt:
            return api_error(400, "validation_failed", "简易模式必须填写视频提示词")
        if len(prompt) > 4000:
            return api_error(400, "validation_failed", "视频提示词不能超过 4000 字")
        if len(product["images"]) + len(body.matching_asset_ids) > 8:
            return api_error(400, "validation_failed", "简易模式商品图和搭配图合计不能超过 8 张")

    run = _create_and_enqueue_run(
        mode=body.mode,
        product=product,
        host=body.host.model_dump() if body.host else {"presenter": "auto", "outfit": "C002"},
        location=body.location or "auto",
        params=body.params.model_dump(),
        notes=body.notes.model_dump(),
        prompt=body.prompt.strip(),
        matching_asset_ids=body.matching_asset_ids,
        revision_feedback=body.revision_feedback,
    )
    if idempotency_key:
        store.save_idempotency(idempotency_key.strip(), run["id"])
    return run


@app.get("/api/v1/runs/{run_id}")
def get_run(run_id: str):
    run = store.get_run(run_id)
    if not run:
        return api_error(404, "not_found", "任务不存在")
    return run


@app.post("/api/v1/runs/{run_id}/redo")
def redo_run(run_id: str, body: RedoRequest):
    parent = store.get_run(run_id)
    if not parent:
        return api_error(404, "not_found", "原任务不存在")
    if runner.is_busy(run_id):
        return api_error(409, "run_busy", "原任务仍在运行中，请稍后再试", retryable=True)
    product = store.get_product(parent["product_id"]) if parent.get("product_id") else None
    if not product:
        # Fall back to snapshot if product was deleted
        snap = (parent.get("inputs") or {}).get("product_snapshot") or {}
        product = {
            "id": parent.get("product_id"),
            "name": snap.get("name", "未命名商品"),
            "detail": snap.get("detail", ""),
            "images": [{"asset_id": aid, "url": f"/api/v1/assets/{aid}/content"} for aid in snap.get("image_asset_ids") or []],
        }
    p_inputs = parent.get("inputs") or {}
    return _create_and_enqueue_run(
        mode=parent["mode"],
        product=product,
        host=p_inputs.get("host") or {"presenter": "auto", "outfit": "C002"},
        location=p_inputs.get("location") or "auto",
        params=p_inputs.get("params") or {"resolution": "720p", "ratio": "9:16", "duration": 15, "voice": "英文"},
        notes=p_inputs.get("notes") or {"feel": "", "ideas": "", "matching": ""},
        prompt=p_inputs.get("prompt") or "",
        matching_asset_ids=p_inputs.get("matching_asset_ids") or [],
        revision_feedback=body.revision_feedback.strip() or None,
        parent_run_id=run_id,
    )


@app.post("/api/v1/runs/{run_id}/cancel")
def cancel_run(run_id: str):
    run = store.get_run(run_id)
    if not run:
        return api_error(404, "not_found", "任务不存在")
    updated = store.request_cancel(run_id)
    store.append_event(run_id, "run.cancel_requested", None, {"previous_status": run["status"]})
    return updated


@app.get("/api/v1/runs/{run_id}/logs")
def get_run_logs(run_id: str):
    """Internal diagnostic endpoint (not shown to end users on UI task cards)."""
    run = store.get_run(run_id, include_internal_error=True)
    if not run:
        return api_error(404, "not_found", "任务不存在")
    model_errors = ""
    if run.get("pipeline_run_id"):
        log_file = settings.runs_dir / run["pipeline_run_id"] / "reports" / "model-errors.log"
        if log_file.is_file():
            model_errors = log_file.read_text(encoding="utf-8", errors="replace")[-8000:]
    return {
        "run_id": run_id,
        "pipeline_run_id": run.get("pipeline_run_id"),
        "internal_status": run["status"],
        "error": run.get("error"),
        "model_errors_log": model_errors,
        "events": store.list_events(run_id),
    }


@app.get("/api/v1/runs/{run_id}/prompt")
def get_run_prompt(run_id: str):
    """Inspect the exact director script, media map, and YY video request sent for this run."""
    run = store.get_run(run_id)
    if not run:
        return api_error(404, "not_found", "任务不存在")
    prid = run.get("pipeline_run_id")
    if not prid:
        return {"run_id": run_id, "pipeline_run_id": None, "director_script": "", "video_request": None}
    run_dir = settings.runs_dir / prid
    director_md = ""
    directors = sorted(run_dir.glob("attempts/step4*/director.md"), key=lambda p: p.stat().st_mtime)
    if directors:
        director_md = directors[-1].read_text(encoding="utf-8", errors="replace")
    media_map = None
    maps = sorted(run_dir.glob("attempts/step_final*/media-map.json"), key=lambda p: p.stat().st_mtime)
    if maps:
        try:
            media_map = json.loads(maps[-1].read_text(encoding="utf-8"))
        except Exception:
            pass
    video_request = None
    reqs = sorted(run_dir.glob("attempts/step_final*/yy/request.json"), key=lambda p: p.stat().st_mtime)
    if reqs:
        try:
            video_request = json.loads(reqs[-1].read_text(encoding="utf-8"))
        except Exception:
            pass
    return {
        "run_id": run_id,
        "pipeline_run_id": prid,
        "director_script": director_md,
        "media_map": media_map,
        "video_request": video_request,
    }


# ----------------------------------------------------------------------
# Videos
# ----------------------------------------------------------------------
@app.get("/api/v1/videos/{video_id}/content")
def get_video_content(video_id: str):
    found = store.get_video(video_id)
    if not found:
        return api_error(404, "not_found", "视频不存在")
    _, file_path = found
    path = Path(file_path)
    if not path.is_file():
        return api_error(404, "not_found", "视频文件缺失")
    return FileResponse(str(path), media_type="video/mp4")


@app.patch("/api/v1/videos/{video_id}")
def patch_video_note(video_id: str, body: VideoNotePatch):
    updated = store.update_video_note(video_id, body.note)
    if not updated:
        return api_error(404, "not_found", "视频不存在")
    return updated
