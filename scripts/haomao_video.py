#!/usr/bin/env python3
"""Haomao (好猫) video route for ai_for_ads — Volc-compatible generation tasks.

Same local contract as ``yy_video.py`` (prepare → submit → status → collect with
on-disk attempt state, TOS-hosted references, no blind resubmission), but speaking
the Volc route that Haomao relays:

    POST {base_url}/api/v3/contents/generations/tasks
    GET  {base_url}/api/v3/contents/generations/tasks/{id}
    GET  {content.video_url}             # download

The request body is ``content[]`` (text + image_url/audio_url with roles) instead of
YY's ``{prompt, images[], audios[]}``, and the task lifecycle is
``queued → processing → succeeded``.

CLI mirrors ``yy_video.py`` so stages can switch provider without a new workflow:

    haomao_video.py models | health | prepare | submit | status | collect | run
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from urllib import error, request

import yy_video as base

ROOT = Path(__file__).resolve().parents[1]
DSH_ENV = base.DSH_ENV
PROVIDER = "haomao"
TERMINAL_FAIL = {"failed", "cancelled", "expired", "canceled"}
DONE = {"succeeded", "completed", "success"}
PENDING = {"queued", "pending", "processing", "running", "in_progress"}
MAX_REQUEST_BYTES = 40 * 1024 * 1024


class HaomaoError(base.YYError):
    """A local validation error or an error returned by the Haomao relay."""


# Same error type the stages already catch for the YY route.
YYError = base.YYError


# --------------------------------------------------------------------------- config
@dataclass(frozen=True)
class HaomaoModel:
    key: str
    model_id: str
    label: str
    aliases: tuple
    status: str
    default_resolution: str
    resolutions: tuple
    max_prompt_chars: int
    durations: tuple
    ratios: tuple
    max_images: int
    max_videos: int
    max_audios: int
    price_yuan: float
    price_per_second: float
    price_note: str

    def settings(self, duration, ratio, resolution=None):
        if type(duration) is not int or duration not in self.durations:
            raise HaomaoError(f"{self.model_id} duration must be one of {list(self.durations)}")
        if ratio not in self.ratios:
            raise HaomaoError(f"{self.model_id} does not support ratio {ratio}")
        chosen = resolution or self.default_resolution
        if chosen not in self.resolutions:
            raise HaomaoError(
                f"{self.model_id} supports resolutions {list(self.resolutions)}; got {chosen}"
            )
        return {"duration": duration, "ratio": ratio, "resolution": chosen}


def _read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise HaomaoError("Cannot read " + str(path) + ": " + str(exc)) from exc


def load_config(root: Path = ROOT):
    path = root / "config" / "haomao" / "models.json"
    value = _read_json(path)
    if not isinstance(value, dict) or not isinstance(value.get("models"), list) or not value["models"]:
        raise HaomaoError("config/haomao/models.json must contain a non-empty models list")
    if not isinstance(value.get("base_url"), str) or not value["base_url"].startswith("https://"):
        raise HaomaoError("config/haomao/models.json base_url must use HTTPS")
    seen = set()
    for row in value["models"]:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"].strip():
            raise HaomaoError("every Haomao model needs an id")
        model_id = row["id"].strip()
        if model_id in seen:
            raise HaomaoError("Duplicate Haomao model id: " + model_id)
        seen.add(model_id)
        if row.get("status") not in {"available", "unavailable"}:
            raise HaomaoError("Haomao model " + model_id + " has invalid status")
        resolutions = row.get("resolutions")
        if not isinstance(resolutions, list) or not resolutions:
            raise HaomaoError("Haomao model " + model_id + " needs a non-empty resolutions list")
        default_resolution = row.get("default_resolution") or resolutions[0]
        if default_resolution not in resolutions:
            raise HaomaoError("Haomao model " + model_id + " default_resolution is not in resolutions")
        if type(row.get("max_prompt_chars")) is not int or row["max_prompt_chars"] <= 0:
            raise HaomaoError("Haomao model " + model_id + " has invalid max_prompt_chars")
        for field in ("durations", "ratios"):
            if not isinstance(row.get(field), list) or not row[field]:
                raise HaomaoError(f"Haomao model {model_id} needs a non-empty {field} list")
        for field in ("max_images", "max_videos", "max_audios"):
            if type(row.get(field)) is not int or row[field] < 0:
                raise HaomaoError(f"Haomao model {model_id} has invalid {field}")
        for field in ("price_yuan", "price_per_second"):
            if row.get(field) is not None and not isinstance(row.get(field), (int, float)):
                raise HaomaoError(f"Haomao model {model_id} has invalid {field}")
    default_model = value.get("default_model")
    if default_model and default_model not in seen:
        raise HaomaoError("default_model does not name a configured id: " + str(default_model))
    return value


def _spec_from_row(row: dict) -> HaomaoModel:
    resolutions = tuple(str(x) for x in row["resolutions"])
    return HaomaoModel(
        key=row["id"],
        model_id=row["id"],
        label=str(row.get("label") or row["id"]),
        aliases=tuple(str(x) for x in row.get("aliases") or []),
        status=str(row["status"]),
        default_resolution=str(row.get("default_resolution") or resolutions[0]),
        resolutions=resolutions,
        max_prompt_chars=int(row["max_prompt_chars"]),
        durations=tuple(int(x) for x in row["durations"]),
        ratios=tuple(str(x) for x in row["ratios"]),
        max_images=int(row["max_images"]),
        max_videos=int(row["max_videos"]),
        max_audios=int(row["max_audios"]),
        price_yuan=float(row.get("price_yuan") or 0.0),
        price_per_second=float(row.get("price_per_second") or 0.0),
        price_note=str(row.get("price_note") or ""),
    )


def resolve_model(config: dict, name: str | None = None) -> HaomaoModel:
    wanted = (name or config.get("default_model") or "").strip()
    if not wanted:
        raise HaomaoError("Choose a Haomao model or set default_model")
    rows = list(config["models"])
    by_id = [r for r in rows if r["id"] == wanted]
    by_alias = [r for r in rows if wanted in (r.get("aliases") or [])]
    matches = by_id or by_alias
    if len(matches) == 1:
        spec = _spec_from_row(matches[0])
        if spec.status != "available":
            raise HaomaoError(spec.model_id + " is marked unavailable in config/haomao/models.json")
        return spec
    if len(matches) > 1:
        raise HaomaoError("Ambiguous Haomao model: " + wanted)
    raise HaomaoError(
        "Unknown Haomao model: " + wanted + "; configured: " + ", ".join(r["id"] for r in rows)
    )


# --------------------------------------------------------------------------- request
def _references(values, kind, limit, tos=None):
    if len(values) > limit:
        raise HaomaoError(f"Haomao {kind} references exceed the model limit ({limit})")
    refs = []
    for item in values:
        value, tos_key = base._reference_parts(item)
        refs.append(base._data_uri(value, kind) if tos is None else tos.url(value, kind, tos_key=tos_key))
    return refs


def build_body(spec: HaomaoModel, prompt: str, duration: int, ratio: str,
               resolution=None, images=(), audios=(), tos=None,
               generate_audio: bool = True, watermark: bool = False, seed=None):
    if not isinstance(prompt, str) or not prompt.strip():
        raise HaomaoError("Haomao prompt must not be empty")
    if len(prompt) > spec.max_prompt_chars:
        raise HaomaoError(
            f"{spec.model_id} prompt is {len(prompt)} characters; max is {spec.max_prompt_chars}"
        )
    settings = spec.settings(duration, ratio, resolution)
    content = [{"type": "text", "text": prompt}]
    for url in _references(images, "image", spec.max_images, tos):
        content.append({"type": "image_url", "image_url": {"url": url}, "role": "reference_image"})
    for url in _references(audios, "audio", spec.max_audios, tos):
        content.append({"type": "audio_url", "audio_url": {"url": url}, "role": "reference_audio"})
    body = {
        "model": spec.model_id,
        "content": content,
        "duration": settings["duration"],
        "ratio": settings["ratio"],
        "resolution": settings["resolution"],
        "generate_audio": bool(generate_audio),
        "watermark": bool(watermark),
    }
    if seed is not None:
        body["seed"] = int(seed)
    encoded = json.dumps(body, ensure_ascii=False).encode("utf-8")
    if len(encoded) > MAX_REQUEST_BYTES:
        raise HaomaoError("Haomao request exceeds the 40 MB body limit")
    return body


# --------------------------------------------------------------------------- client
class HaomaoClient:
    def __init__(self, base_url: str, api_key: str, opener=None, timeout: int = 60,
                 task_path: str = "/api/v3/contents/generations/tasks",
                 models_path: str = "/v1/models"):
        if not api_key:
            raise HaomaoError(
                "Haomao API key is missing; set HAOMAO_API_KEY, put it in ~/.dsh/.env, or pass --api-key"
            )
        if not base_url.startswith("https://"):
            raise HaomaoError("Haomao base URL must use HTTPS")
        self.base_url = base_url.rstrip("/")
        self.task_path = task_path
        self.models_path = models_path
        self.api_key = api_key
        self.opener = opener or request.urlopen
        self.timeout = timeout

    def _json(self, method, path, payload=None, timeout=None):
        data = None
        headers = {"Authorization": "Bearer " + self.api_key, "Accept": "application/json"}
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = request.Request(self.base_url + path, data=data, headers=headers, method=method)
        try:
            response = self.opener(req, timeout=timeout or self.timeout)
            with response:
                raw = response.read()
                status = int(getattr(response, "status", 200))
        except error.HTTPError as exc:
            raw = exc.read()
            raise HaomaoError(self._error_text(exc.code, raw), status=exc.code, body=raw) from exc
        except error.URLError as exc:
            raise HaomaoError("Haomao request failed before a response: " + str(exc)) from exc
        if status >= 400:
            raise HaomaoError(self._error_text(status, raw), status=status, body=raw)
        try:
            return json.loads(raw.decode("utf-8")) if raw else {}
        except ValueError as exc:
            raise HaomaoError("Haomao returned non-JSON data", status=status, body=raw) from exc

    @staticmethod
    def _error_text(status, raw):
        try:
            value = json.loads(raw.decode("utf-8"))
            if isinstance(value, dict):
                err = value.get("error")
                if isinstance(err, dict):
                    message = str(err.get("message") or err.get("code") or "").strip()
                    return f"Haomao HTTP {status}: {message}".strip()
                if err:
                    return f"Haomao HTTP {status}: {err}"
                if value.get("message"):
                    return f"Haomao HTTP {status}: {value['message']}"
        except (ValueError, UnicodeDecodeError):
            pass
        text = raw.decode("utf-8", "replace").strip()[:500]
        return f"Haomao HTTP {status}: {text or 'request failed'}"

    def models(self):
        reply = self._json("GET", self.models_path)
        data = reply.get("data", reply) if isinstance(reply, dict) else reply
        if not isinstance(data, list):
            raise HaomaoError("Haomao model list response has no data list")
        return [row for row in data if isinstance(row, dict)]

    def health(self):
        rows = self.models()
        return {"ok": True, "provider": PROVIDER, "base_url": self.base_url,
                "models": len(rows)}, rows

    @staticmethod
    def _normalized(reply: dict) -> dict:
        """Map the relay's status/content onto the fields the stages already understand."""
        value = dict(reply)
        raw_status = str(value.get("status") or "").lower()
        if raw_status in {"pending"}:
            value["status"] = "queued"
        elif raw_status in {"processing", "in_progress"}:
            value["status"] = "running"
        elif raw_status in {"success", "completed"}:
            value["status"] = "succeeded"
        content = value.get("content") if isinstance(value.get("content"), dict) else {}
        video_url = str(content.get("video_url") or "").strip()
        if video_url:
            value["video_url"] = video_url
            value["download_url"] = video_url
        return value

    def create(self, body: dict, idempotency_key: str | None = None):
        # The relay exposes no idempotency header; the attempt state file is the guard.
        reply = self._json("POST", self.task_path, body, timeout=180)
        return self._normalized(reply if isinstance(reply, dict) else {})

    def status(self, task_id: str):
        reply = self._json("GET", self.task_path + "/" + base._safe_name(task_id, "task id"))
        return self._normalized(reply if isinstance(reply, dict) else {})

    def download(self, task_id: str, target: Path, timeout: int = 300):
        current = self.status(task_id)
        url = current.get("video_url") or current.get("download_url")
        if not url:
            raise HaomaoError("Haomao task has no video_url yet; query status again")
        req = request.Request(url, method="GET")
        try:
            response = self.opener(req, timeout=timeout)
            with response:
                data = response.read()
        except error.HTTPError as exc:
            raise HaomaoError(f"Haomao download failed: HTTP {exc.code}", status=exc.code) from exc
        except error.URLError as exc:
            raise HaomaoError("Haomao download failed: " + str(exc)) from exc
        if not data or b"ftyp" not in data[:64]:
            raise HaomaoError("Haomao download is not a valid MP4 file")
        target.parent.mkdir(parents=True, exist_ok=True)
        part = target.with_suffix(target.suffix + ".part")
        part.write_bytes(data)
        os.replace(part, target)
        return {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(), "video_url": url}


# --------------------------------------------------------------------------- attempts
def attempt_dir(root: Path, run_id: str, attempt_id: str, runs_root=None) -> Path:
    if runs_root is not None:
        base_dir = Path(runs_root)
    elif root == ROOT and os.environ.get("RUNS_DIR"):
        base_dir = Path(os.environ["RUNS_DIR"]).expanduser().resolve()
    else:
        base_dir = Path(root) / "runs"
    return base_dir / base._safe_name(run_id, "run id") / "attempts" / base._safe_name(attempt_id, "attempt id") / PROVIDER


def prepare_attempt(root: Path, run_id: str, attempt_id: str, spec: HaomaoModel,
                    prompt: str, body: dict, runs_root=None):
    directory = attempt_dir(root, run_id, attempt_id, runs_root)
    directory.mkdir(parents=True, exist_ok=True)
    request_path = directory / "request.json"
    if request_path.is_file():
        old = _read_json(request_path)
        if old.get("request") != body:
            raise HaomaoError("This attempt already has a different Haomao request; use a new attempt id")
        return old
    if (directory / "task.json").is_file():
        raise HaomaoError("This attempt already has a Haomao task; use status/collect")
    value = {
        "status": "prepared",
        "provider": PROVIDER,
        "run_id": run_id,
        "attempt_id": attempt_id,
        "model_key": spec.key,
        "model_id": spec.model_id,
        "label": spec.label,
        "price_yuan": spec.price_yuan,
        "price_per_second": spec.price_per_second,
        "request_hash": base.request_hash(body),
        "request": body,
    }
    base._write_json(request_path, value)
    (directory / "prompt.txt").write_text(prompt, encoding="utf-8")
    return value


def load_attempt(root: Path, run_id: str, attempt_id: str, runs_root=None):
    path = attempt_dir(root, run_id, attempt_id, runs_root) / "request.json"
    if not path.is_file():
        raise HaomaoError("No Haomao request for this run/attempt; run prepare first")
    return _read_json(path)


def submit_attempt(client: HaomaoClient, root: Path, run_id: str, attempt_id: str, runs_root=None):
    directory = attempt_dir(root, run_id, attempt_id, runs_root)
    request_value = load_attempt(root, run_id, attempt_id, runs_root)
    with base.file_lock(directory / ".submit.lock"):
        task_path = directory / "task.json"
        if task_path.is_file():
            task = _read_json(task_path)
            if task.get("id"):
                return task
        marker = directory / "submission.json"
        if marker.is_file() or (directory / "submit-error.json").is_file():
            raise HaomaoError("本次请求已有提交记录；结果不明时先核对原任务，不能重新提交")
        base._write_json(marker, {"status": "submission-unknown", "provider": PROVIDER})
        try:
            reply = client.create(request_value["request"])
        except HaomaoError as exc:
            definite = exc.status is not None and 400 <= exc.status < 500 and exc.status not in {408, 409}
            base._write_json(
                directory / "submit-error.json",
                {"status": "failed" if definite else "submission-unknown",
                 "error": str(exc), "provider": PROVIDER},
            )
            raise
        if not isinstance(reply, dict) or not reply.get("id"):
            raise HaomaoError("Haomao create response has no task id; inspect this submission before continuing")
        task = {**reply, "status": reply.get("status", "queued"), "submitted_at": int(time.time())}
        base._write_json(task_path, task)
        base._write_json(directory / "submit-result.json", reply)
        return task


def status_attempt(client: HaomaoClient, root: Path, run_id: str, attempt_id: str, runs_root=None):
    task_path = attempt_dir(root, run_id, attempt_id, runs_root) / "task.json"
    if not task_path.is_file():
        raise HaomaoError("No Haomao task for this run/attempt; submit first")
    task = _read_json(task_path)
    if not task.get("id"):
        raise HaomaoError("Haomao task has no id; inspect submit-result.json")
    current = client.status(task["id"])
    current = {**task, **current, "id": task["id"]}
    base._write_json(task_path, current)
    return current


def collect_attempt(client: HaomaoClient, root: Path, run_id: str, attempt_id: str, runs_root=None):
    directory = attempt_dir(root, run_id, attempt_id, runs_root)
    result_path = directory / "result.json"
    if result_path.is_file():
        result = _read_json(result_path)
        if result.get("status") == "completed":
            return result
    current = status_attempt(client, root, run_id, attempt_id, runs_root)
    if current.get("status") not in DONE:
        raise HaomaoError("Haomao task is not complete; use status and try collect later")
    target = directory / "video.mp4"
    receipt = client.download(current["id"], target)
    result = {
        "status": "completed",
        "task_id": current["id"],
        "model": current.get("model"),
        "file": str(target),
        "bytes": receipt["bytes"],
        "sha256": receipt["sha256"],
        "video_url": current.get("video_url"),
        "download_url": current.get("download_url"),
        "duration": current.get("duration"),
        "resolution": current.get("resolution"),
        "ratio": current.get("ratio"),
        "usage": current.get("usage") or {},
    }
    base._write_json(result_path, result)
    return result


def run_attempt(client: HaomaoClient, root: Path, run_id: str, attempt_id: str,
                spec: HaomaoModel, prompt: str, body: dict, timeout: int, poll: int):
    prepare_attempt(root, run_id, attempt_id, spec, prompt, body)
    submit_attempt(client, root, run_id, attempt_id)
    deadline = time.monotonic() + timeout
    while True:
        current = status_attempt(client, root, run_id, attempt_id)
        if current.get("status") in DONE:
            return collect_attempt(client, root, run_id, attempt_id)
        if current.get("status") in TERMINAL_FAIL:
            base._write_json(attempt_dir(root, run_id, attempt_id) / "result.json", current)
            raise HaomaoError("Haomao task ended " + str(current.get("status")))
        if time.monotonic() >= deadline:
            raise HaomaoError("Haomao task is still running; use status/collect with the same run/attempt")
        time.sleep(poll)


# --------------------------------------------------------------------------- helpers
# Re-exported so callers can treat both routes the same way they treat yy_video.
_tos_for = base._tos_for
_env_value = base._env_value


def client_from_config(config: dict, key: str) -> "HaomaoClient":
    return HaomaoClient(
        config["base_url"],
        key,
        task_path=config.get("task_path", "/api/v3/contents/generations/tasks"),
        models_path=config.get("models_path", "/v1/models"),
    )


def _api_key(args, config):
    name = config.get("api_key_env", "HAOMAO_API_KEY")
    return args.api_key or base._env_value(name)


def _client(args, config=None):
    config = config or load_config()
    key = _api_key(args, config)
    if not key:
        raise HaomaoError(
            "missing API key: set " + config.get("api_key_env", "HAOMAO_API_KEY")
            + ", put it in ~/.dsh/.env, or pass --api-key"
        )
    return HaomaoClient(
        args.base_url or config["base_url"],
        key,
        task_path=config.get("task_path", "/api/v3/contents/generations/tasks"),
        models_path=config.get("models_path", "/v1/models"),
    )


def _model_summary(config):
    rows = []
    for spec in (_spec_from_row(row) for row in config["models"]):
        rows.append({
            "model": spec.model_id,
            "label": spec.label,
            "status": spec.status,
            "resolutions": list(spec.resolutions),
            "default_resolution": spec.default_resolution,
            "max_prompt_chars": spec.max_prompt_chars,
            "durations": list(spec.durations),
            "ratios": list(spec.ratios),
            "max_images": spec.max_images,
            "max_videos": spec.max_videos,
            "max_audios": spec.max_audios,
            "price_yuan": spec.price_yuan,
            "price_per_second": spec.price_per_second,
            "price_note": spec.price_note,
        })
    return rows


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["models", "health", "prepare", "submit", "status", "collect", "run"])
    parser.add_argument("--model", help="Haomao model id or alias (e.g. seedance-2.0, seedance-2.5-flash)")
    parser.add_argument("--prompt")
    parser.add_argument("--prompt-file", type=Path)
    parser.add_argument("--run-id")
    parser.add_argument("--attempt-id")
    parser.add_argument("--image", action="append", default=[])
    parser.add_argument("--audio", action="append", default=[])
    parser.add_argument("--tos", action="store_true", help="compatibility flag; TOS is the default")
    parser.add_argument("--inline", action="store_true", help="send local references as data URIs instead of TOS")
    parser.add_argument("--tos-expires", type=int, default=None)
    parser.add_argument("--duration", type=int, default=5)
    parser.add_argument("--ratio", default="16:9")
    parser.add_argument("--resolution", help="defaults to the model's default_resolution")
    parser.add_argument("--task-id", help="query this task without a local attempt (status only)")
    parser.add_argument("--api-key", help="Haomao API key; defaults to HAOMAO_API_KEY or ~/.dsh/.env")
    parser.add_argument("--base-url", help="override config base_url")
    parser.add_argument("--timeout", type=int, default=None)
    parser.add_argument("--poll", type=int, default=None)
    args = parser.parse_args(argv)

    config = load_config()
    if args.timeout is None:
        args.timeout = int(config.get("timeout_seconds", 900))
    if args.poll is None:
        args.poll = int(config.get("poll_interval_seconds", 10))

    if args.command == "models":
        base._print({"route": PROVIDER, "base_url": config["base_url"],
                     "default_model": config.get("default_model"), "models": _model_summary(config)})
        return 0

    client = None if args.command == "prepare" else _client(args)
    if args.command == "health":
        result, live = client.health()
        live_ids = {row.get("id") for row in live}
        rows = _model_summary(config)
        missing = [r["model"] for r in rows if r["status"] == "available" and r["model"] not in live_ids]
        base._print({**result, "configured_models": len(rows), "missing_models": missing})
        return 0 if not missing else 1

    if args.command == "status" and args.task_id:
        base._print(client.status(args.task_id))
        return 0

    if args.command in {"submit", "status", "collect"}:
        if not args.run_id or not args.attempt_id:
            parser.error(f"{args.command} needs --run-id and --attempt-id")
    run_id = args.run_id or "ads-" + uuid.uuid4().hex[:16]
    attempt_id = args.attempt_id or "step_final-haomao-" + time.strftime("%Y%m%d-%H%M%S")

    if args.command in {"prepare", "run"}:
        prompt = args.prompt_file.read_text(encoding="utf-8") if args.prompt_file else (args.prompt or "")
        spec = resolve_model(config, args.model)
        tos = None if args.inline else base._tos_for(args, config)
        body = build_body(spec, prompt, args.duration, args.ratio, args.resolution,
                          images=args.image, audios=args.audio, tos=tos)
        prepared = prepare_attempt(ROOT, run_id, attempt_id, spec, prompt, body)
        base._print({
            "status": prepared["status"], "provider": PROVIDER, "run_id": run_id, "attempt_id": attempt_id,
            "model_key": spec.key, "model_id": spec.model_id, "label": spec.label,
            "settings": {key: prepared["request"][key] for key in ("duration", "ratio", "resolution")},
            "transport": "tos" if tos else "inline",
            "images": sum(1 for c in prepared["request"]["content"] if c.get("type") == "image_url"),
            "audios": sum(1 for c in prepared["request"]["content"] if c.get("type") == "audio_url"),
            "price_yuan": spec.price_yuan,
            "request_hash": prepared["request_hash"],
            "request_file": str(attempt_dir(ROOT, run_id, attempt_id) / "request.json"),
        })
        if args.command == "prepare":
            return 0
        base._print(submit_attempt(client, ROOT, run_id, attempt_id))
    elif args.command == "submit":
        base._print(submit_attempt(client, ROOT, run_id, attempt_id))
        return 0
    elif args.command == "status":
        base._print(status_attempt(client, ROOT, run_id, attempt_id))
        return 0
    elif args.command == "collect":
        base._print(collect_attempt(client, ROOT, run_id, attempt_id))
        return 0

    if args.command == "run":
        result = run_attempt(client, ROOT, run_id, attempt_id, spec, prompt, body, args.timeout, args.poll)
        base._print(result)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except base.YYError as exc:
        print("haomao: " + str(exc), file=sys.stderr)
        raise SystemExit(2)
