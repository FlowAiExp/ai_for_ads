#!/usr/bin/env python3
"""Run a prepared YY step_final with policy-based model fallback.

Default order is Seedance 2.5 (cheapest eligible), then MAGI 2, then
Seedance 2.0.  An explicit --model disables fallback.  At most three model
errors are allowed; after that requests are paused and the task state stays
"queued" for the UI.  Error details go only to reports/model-errors.log.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import model_router
import yy_video

ROOT = Path(__file__).resolve().parents[1]
TERMINAL_FAIL = {"failed", "cancelled", "expired"}


def runs_root() -> Path:
    env = (os.environ.get("RUNS_DIR") or "").strip()
    return Path(env).expanduser().resolve() if env else ROOT / "runs"


class RouterRunError(RuntimeError):
    pass


def _read(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _write(path: Path, value: dict[str, Any]) -> None:
    yy_video._write_json(path, value)


def _run_dir(run_id: str) -> Path:
    if not (isinstance(run_id, str) and run_id.startswith("ads-") and len(run_id) == 20):
        raise RouterRunError("Invalid run id: " + str(run_id))
    path = runs_root() / run_id
    if not (path / "state.json").is_file():
        raise RouterRunError("Run not found: " + run_id)
    return path


def _request(run_dir: Path, attempt_id: str | None) -> tuple[str, dict[str, Any]]:
    if not attempt_id:
        state = _read(run_dir / "state.json")
        attempt_id = Path((state.get("steps", {}).get("step_final") or {}).get("attempt", "")).name
    if not attempt_id:
        raise RouterRunError("No prepared step_final attempt; run prepare step_final first")
    path = run_dir / "attempts" / attempt_id / "yy" / "request.json"
    if not path.is_file():
        raise RouterRunError("Prepared request not found: " + str(path))
    return attempt_id, _read(path)


def _router_state(run_dir: Path) -> dict[str, Any]:
    path = run_dir / "model-router.json"
    if path.is_file():
        return _read(path)
    return {"status": "idle", "errors": [], "selected": None}


def _save_router(run_dir: Path, value: dict[str, Any]) -> None:
    _write(run_dir / "model-router.json", value)


def _pause(run_dir: Path, router_state: dict[str, Any], reason: str) -> None:
    router_state["status"] = "paused"
    router_state["paused_reason"] = reason
    router_state["paused_at"] = datetime.now(timezone.utc).isoformat()
    _save_router(run_dir, router_state)
    # The UI reads this and keeps showing "排队生成中"; it never shows this file.
    state = _read(run_dir / "state.json")
    state["generation_status"] = "queued"
    state["generation_paused"] = True
    _write(run_dir / "state.json", state)
    model_router.write_error_log(run_dir / "reports" / "model-errors.log", router_state)


def _record(run_dir: Path, router_state: dict[str, Any], model_id: str, error: str,
            max_errors: int) -> bool:
    entries = router_state.setdefault("errors", [])
    entries.append({
        "at": datetime.now(timezone.utc).isoformat(),
        "model": model_id,
        "error": str(error)[:2000],
    })
    router_state["error_count"] = len(entries)
    _save_router(run_dir, router_state)
    paused = len(entries) >= max_errors
    if paused:
        _pause(run_dir, router_state, f"{max_errors} 次模型错误，暂停请求")
    else:
        model_router.write_error_log(run_dir / "reports" / "model-errors.log", router_state)
    return paused


def _body_for(candidate: model_router.Candidate, request: dict[str, Any], prompt: str,
              catalog: dict[str, Any] | None = None) -> dict[str, Any]:
    source = request["request"]
    images = list(source.get("images") or [])
    audios = list(source.get("audios") or [])
    resolution = candidate.resolution
    if len(prompt) > candidate.max_prompt_chars:
        raise RouterRunError(
            f"{candidate.model_id} prompt limit {candidate.max_prompt_chars} < {len(prompt)}"
        )
    if len(images) > candidate.max_images:
        raise RouterRunError(f"{candidate.model_id} image limit {candidate.max_images} < {len(images)}")
    if len(audios) > candidate.max_audios:
        raise RouterRunError(f"{candidate.model_id} audio limit {candidate.max_audios} < {len(audios)}")
    spec = yy_video.resolve_model(catalog or _catalog(), candidate.model_id)
    return yy_video.build_body(
        spec,
        prompt,
        int(source["duration"]),
        str(source["ratio"]),
        resolution,
        images=images,
        audios=audios,
        tos=None,
    )


_CATALOG_CACHE: dict[str, Any] | None = None


def _catalog() -> dict[str, Any]:
    global _CATALOG_CACHE
    if _CATALOG_CACHE is None:
        _CATALOG_CACHE = model_router.load_catalog()
    return _CATALOG_CACHE


def _attempt_id(model_id: str) -> str:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return f"step_final-yy-route-{model_id}-{stamp}-{uuid.uuid4().hex[:4]}"


def _bind_step(run_dir, state, candidate, target, body, status, explicit_model, task_id=None):
    previous = state.setdefault("steps", {}).get("step_final", {})
    relative = "attempts/" + target
    if previous.get("attempt") and previous["attempt"] != relative:
        history = state.setdefault("video_history", [])
        if not any(row.get("attempt") == previous["attempt"] for row in history):
            history.append(dict(previous))
    step = {key: value for key, value in previous.items() if key not in {"task_id", "result", "error"}}
    step.update(status=status, attempt=relative, provider="yy", model=candidate.model_id,
                model_key=candidate.family, model_source="explicit" if explicit_model else "router",
                router_attempt_id=target,
                settings={key: body[key] for key in ("duration", "ratio", "resolution")})
    if task_id:
        step["task_id"] = task_id
    state["steps"]["step_final"] = step
    _write(run_dir / "state.json", state)


def run(run_id, attempt_id, explicit_model, max_errors, timeout, poll, dry_run, client=None):
    with yy_video.file_lock(_run_dir(run_id) / ".lock"):
        return _run(run_id, attempt_id, explicit_model, max_errors, timeout, poll, dry_run, client)


def _run(
    run_id: str,
    attempt_id: str | None,
    explicit_model: str | None,
    max_errors: int,
    timeout: int,
    poll: int,
    dry_run: bool,
    client=None,
) -> int:
    run_dir = _run_dir(run_id)
    state = _read(run_dir / "state.json")
    step = state.get("steps", {}).get("step_final") or {}
    if step.get("status") == "completed":
        raise RouterRunError("step_final is already completed; start a new run to preserve it")
    if step.get("status") in {"submitted", "submission-unknown", "queued", "running", "succeeded"}:
        raise RouterRunError("step_final is already submitted; use collect/status, do not create another task")

    state["generation_status"] = "queued"
    _write(run_dir / "state.json", state)
    source_attempt, prepared = _request(run_dir, attempt_id)
    source_dir = yy_video.attempt_dir(ROOT, run_id, source_attempt)
    if (source_dir / "task.json").is_file():
        task = _read(source_dir / "task.json")
        if task.get("id") and task.get("status") not in TERMINAL_FAIL:
            step.update(status=task.get("status", "queued"), task_id=task["id"])
            _write(run_dir / "state.json", state)
            raise RouterRunError("已有视频任务，使用 collect/status 查询，不再提交")
    elif (source_dir / "submission.json").is_file() or (source_dir / "submit-error.json").is_file():
        step["status"] = "submission-unknown"
        _write(run_dir / "state.json", state)
        raise RouterRunError("已有提交记录但结果不明，请先核对原请求")
    if explicit_model is None and step.get("model_source") == "explicit":
        explicit_model = step.get("model") or prepared.get("model_id")
    prompt = str(prepared.get("request", {}).get("prompt") or "")
    if not prompt:
        raise RouterRunError("Prepared request has no prompt")
    catalog = _catalog()
    # Only models that can actually run this request enter the chain, so a
    # locked resolution or an over-long prompt never falls back to a model
    # that would silently change it.
    source = prepared.get("request", {})
    request = {"duration": source.get("duration"), "ratio": source.get("ratio"),
               "resolution": source.get("resolution"), "prompt_chars": len(prompt),
               "images": len(source.get("images") or []), "videos": len(source.get("videos") or []),
               "audios": len(source.get("audios") or [])}
    try:
        plan = model_router.candidates(catalog, explicit_model=explicit_model,
                                       preferred_model=step.get("preferred_model"), request=request)
    except model_router.RouterError as exc:
        raise RouterRunError(str(exc)) from exc
    if not plan:
        raise RouterRunError("No eligible model under the current policy")

    router_state = _router_state(run_dir)
    if router_state.get("status") == "paused" and not explicit_model:
        raise RouterRunError("Model requests are paused; inspect reports/model-errors.log")

    print("候选：" + " → ".join(f"{item.model_id}({item.family} ¥{item.price_yuan:g})" for item in plan))
    if dry_run:
        return 0

    if client is None:
        client = yy_video.YYClient(
            yy_video.load_config(ROOT)["base_url"],
            yy_video._env_value("YINGYUE_API_KEY") or "",
        )
    failed_models = {row["model"] for row in router_state.get("errors", [])}
    if step.get("status") in TERMINAL_FAIL and step.get("model"):
        failed_models.add(step["model"])
    for candidate in plan:
        if candidate.model_id in failed_models:
            continue
        if len(router_state.get("errors") or []) >= max_errors:
            _pause(run_dir, router_state, f"{max_errors} 次模型错误，暂停请求")
            print("已暂停：达到错误上限", file=sys.stderr)
            return 2
        try:
            body = _body_for(candidate, prepared, prompt, catalog)
        except (RouterRunError, yy_video.YYError) as exc:
            if _record(run_dir, router_state, candidate.model_id, str(exc), max_errors):
                print("已暂停：达到错误上限", file=sys.stderr)
                return 2
            continue

        target = _attempt_id(candidate.model_id)
        spec = yy_video.resolve_model(catalog, candidate.model_id)
        try:
            yy_video.prepare_attempt(ROOT, run_id, target, spec, prompt, body)
        except yy_video.YYError as exc:
            # Local preparation failure: no provider task exists, safe to fall back.
            if _record(run_dir, router_state, candidate.model_id, str(exc), max_errors):
                print("已暂停：达到错误上限", file=sys.stderr)
                return 2
            continue
        _bind_step(run_dir, state, candidate, target, body, "submission-unknown", explicit_model)
        try:
            task = yy_video.submit_attempt(client, ROOT, run_id, target)
        except yy_video.YYError as exc:
            # A 5xx/network failure may have created a task. Preserve the
            # attempt instead of risking a duplicate paid task.
            if not yy_video.definite_submit_rejection(exc):
                raise RouterRunError(
                    "Submission outcome unknown; preserve this attempt and inspect it before retrying: "
                    + str(exc)
                ) from exc
            _bind_step(run_dir, state, candidate, target, body, "failed", explicit_model)
            if _record(run_dir, router_state, candidate.model_id, str(exc), max_errors):
                print("已暂停：达到错误上限", file=sys.stderr)
                return 2
            continue

        _bind_step(run_dir, state, candidate, target, body, task.get("status", "queued"), explicit_model, task.get("id"))
        print(f"{candidate.model_id} 已提交：{task.get('status')} / {task.get('id')}")
        deadline = time.monotonic() + timeout
        while True:
            try:
                current = yy_video.status_attempt(client, ROOT, run_id, target)
            except yy_video.YYError as exc:
                # Polling failures are not generation failures; preserve the task.
                raise RouterRunError("Status check failed; keep the task and collect later: " + str(exc)) from exc
            status = str(current.get("status") or "")
            _bind_step(run_dir, state, candidate, target, body, status or "running", explicit_model, task["id"])
            error = current.get("error") or {}
            if status in {"completed", "succeeded"}:
                result = yy_video.collect_attempt(client, ROOT, run_id, target)
                router_state.update({
                    "status": "completed",
                    "selected": candidate.as_dict(),
                    "attempt_id": target,
                    "task_id": current.get("id"),
                    "result": result,
                })
                _save_router(run_dir, router_state)
                state["generation_paused"] = False
                state["generation_status"] = "completed"
                state["steps"]["step_final"] = {
                    **step,
                    "status": "completed",
                    "attempt": str((run_dir / "attempts" / target).relative_to(run_dir)),
                    "provider": "yy",
                    "model": candidate.model_id,
                    "model_key": candidate.family,
                    "model_source": "explicit" if explicit_model else "router",
                    "settings": {
                        "duration": int(body["duration"]),
                        "ratio": str(body["ratio"]),
                        "resolution": str(body["resolution"]),
                    },
                    "task_id": current.get("id"),
                    "router_attempt_id": target,
                }
                _write(run_dir / "state.json", state)
                print(f"完成：{candidate.model_id} / {target} / {result.get('file')}")
                return 0
            if status in TERMINAL_FAIL:
                if _record(run_dir, router_state, candidate.model_id, f"task {status}", max_errors):
                    print("已暂停：达到错误上限", file=sys.stderr)
                    return 2
                break
            if error and error.get("code"):
                raise RouterRunError("任务尚未确认失败，保留原任务继续查询：" + str(error))
            if time.monotonic() >= deadline:
                # Do not create a duplicate task for an unknown/in-flight result.
                raise RouterRunError(
                    f"{candidate.model_id} still running; task {current.get('id')} preserved. "
                    f"Use status/collect with attempt {target}."
                )
            time.sleep(max(1, poll))

    # Candidate list exhausted before success.
    if len(router_state.get("errors") or []) < max_errors:
        _pause(run_dir, router_state, "候选模型已耗尽，但未达到错误上限")
    print("没有可用候选完成生成；已保留任务状态", file=sys.stderr)
    return 2


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_id")
    parser.add_argument("--attempt-id", help="Prepared step_final YY attempt; default from state.json")
    parser.add_argument("--model", help="Explicit YY model id; disables fallback")
    parser.add_argument("--max-errors", type=int, default=3)
    parser.add_argument("--timeout", type=int, default=900)
    parser.add_argument("--poll", type=int, default=10)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    if args.max_errors < 1:
        parser.error("--max-errors must be >= 1")
    try:
        return run(args.run_id, args.attempt_id, args.model, args.max_errors, args.timeout, args.poll, args.dry_run)
    except (RouterRunError, yy_video.YYError, OSError, ValueError) as exc:
        print("yy_router: " + str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
