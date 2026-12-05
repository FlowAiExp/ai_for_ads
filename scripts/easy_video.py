#!/usr/bin/env python3
"""Easy mode: user prompt plus product and matching images, submitted to YY.

Easy mode has no text stage.  It writes a minimal run snapshot, builds the
reference list the video model sees, and submits the user's prompt verbatim.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import uuid
from functools import wraps
from pathlib import Path
from types import SimpleNamespace

import yy_video

ROOT = Path(__file__).resolve().parent.parent
RUNS_ROOT = Path(os.environ["RUNS_DIR"]).expanduser().resolve() if os.environ.get("RUNS_DIR") else ROOT / "runs"
PROMPT_CHARS = 4000
MAX_IMAGES = 8
MAX_IMAGE_BYTES = 19 * 1024 * 1024
PRODUCTION_KEYS = {"视频时长", "清晰度", "画幅"}
INPUT_KEYS = {"商品详情", "搭配要求", "视频提示词", "补充文件", "制作参数", "是否人脸遮盖"}
IMAGE_FORMATS = {"PNG", "JPEG", "WEBP"}
VIDEO_PROFILE = "seedance-2.5-yy"


class EasyError(Exception):
    pass


def _read_json(path: Path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise EasyError("Cannot read " + str(path) + ": " + str(exc)) from exc


def _write_json(path: Path, value) -> None:
    yy_video._write_json(Path(path), value)


def _image_format(path: Path) -> str:
    try:
        from PIL import Image
        with Image.open(path) as image:
            image.verify()
            return image.format
    except Exception as exc:
        raise EasyError(f"不是可读取的图片：{path.name}（{exc}）") from exc


def validate_input(original) -> dict:
    if not isinstance(original, dict):
        raise EasyError("input.json 必须是对象")
    unknown = set(original) - INPUT_KEYS
    if unknown:
        raise EasyError("简易模式不支持这些字段：" + "、".join(sorted(unknown)))
    detail = original.get("商品详情", "")
    if not isinstance(detail, str):
        raise EasyError("商品详情必须是文本")
    prompt = original.get("视频提示词")
    if not isinstance(prompt, str) or not prompt.strip():
        raise EasyError("视频提示词不能为空")
    if len(prompt) > PROMPT_CHARS:
        raise EasyError(f"视频提示词 {len(prompt)} 字，超过上限 {PROMPT_CHARS} 字")
    documents = original.get("补充文件", [])
    if not isinstance(documents, list):
        raise EasyError("补充文件必须是数组")
    production = original.get("制作参数")
    if not isinstance(production, dict):
        raise EasyError("input.json 缺少制作参数")
    unknown = set(production) - PRODUCTION_KEYS
    if unknown:
        raise EasyError("简易模式的制作参数只允许 视频时长、清晰度、画幅，多了：" + "、".join(sorted(unknown)))
    missing = PRODUCTION_KEYS - set(production)
    if missing:
        raise EasyError("简易模式缺少制作参数：" + "、".join(sorted(missing)))
    duration = production.get("视频时长")
    if type(duration) is not int or not 5 <= duration <= 30:
        raise EasyError("视频时长必须是 5–30 的整数秒")
    if production.get("清晰度") not in {"720p"}:
        raise EasyError("简易模式当前只支持 720p")
    if production.get("画幅") not in {"9:16", "16:9", "1:1", "21:9"}:
        raise EasyError("不支持的画幅：" + str(production.get("画幅")))
    masking = original.get("是否人脸遮盖", "否")
    if masking != "否":
        raise EasyError("简易模式不支持人脸遮盖")
    return original


def _matching_rows(matching):
    rows = []
    seen = set()
    for index, item in enumerate(matching or [], 1):
        if isinstance(item, (str, Path)):
            item = {"file": str(item)}
        if not isinstance(item, dict) or not item.get("file"):
            raise EasyError("搭配图必须是文件路径或包含 file 的对象")
        asset_id = item.get("id") or f"matching-{index:02d}"
        if not re.fullmatch(r"matching-\d{2}", asset_id) or asset_id in seen:
            raise EasyError("搭配图编号必须是唯一的 matching-NN")
        seen.add(asset_id)
        rows.append({"id": asset_id, "file": Path(item["file"]).resolve(strict=True),
                     "说明": str(item.get("说明", "")).strip()})
    return rows


def validate_images(images, matching=()) -> tuple[list[Path], list[dict]]:
    paths = [Path(value).resolve(strict=True) for value in images]
    matching_rows = _matching_rows(matching)
    total = len(paths) + len(matching_rows)
    if not paths:
        raise EasyError("至少需要一张商品图")
    if total > MAX_IMAGES:
        raise EasyError(f"商品图和搭配图合计最多 {MAX_IMAGES} 张，当前 {total} 张")
    for path in [*paths, *(row["file"] for row in matching_rows)]:
        if not path.is_file():
            raise EasyError("图片不存在：" + str(path))
        if path.stat().st_size > MAX_IMAGE_BYTES:
            raise EasyError(f"图片超过 19MB：{path.name}")
        if _image_format(path) not in IMAGE_FORMATS:
            raise EasyError(f"图片格式不支持（只收 JPEG/PNG/WEBP）：{path.name}")
    return paths, matching_rows


def render_reference_list(product_count: int, matching) -> list[str]:
    lines = ["# 本次参考素材"]
    number = 1
    if product_count:
        marks = "、".join(f"@图片{index}" for index in range(1, product_count + 1))
        lines.append(f"- {marks} ：商品参考，只参考商品本身的款式、结构、颜色和材质；"
                     "不带入图中的模特、背景、道具、文字或尺寸。")
        number = product_count + 1
    for row in matching:
        description = row.get("说明") or "指定搭配物"
        from video_stage import public_reference_text
        description = public_reference_text(description) or "指定搭配物"
        lines.append(f"- @图片{number} ：搭配参考，参考对象：{description}；"
                     "只参考其结构与外观，不带入其他人物、道具、背景或文字。")
        number += 1
    return lines


def render_easy_prompt(user_prompt: str, product_count: int, matching) -> str:
    lines = render_reference_list(product_count, matching)
    return "\n".join(lines) + "\n\n# 视频提示词\n" + user_prompt + "\n"


def init_run(input_path: Path, images, matching=(), run_id=None, runs_root=RUNS_ROOT) -> Path:
    original = validate_input(_read_json(input_path))
    product_paths, matching_rows = validate_images(images, matching)
    run_id = yy_video._safe_name(run_id or "easy-" + uuid.uuid4().hex[:16], "run id")
    run_dir = Path(runs_root) / run_id
    if run_dir.exists():
        raise EasyError("Run already exists: " + str(run_dir))
    (run_dir / "inputs").mkdir(parents=True)
    _write_json(run_dir / "input.json", original)
    stored = []
    for index, path in enumerate(product_paths, 1):
        target = run_dir / "inputs" / f"product-{index:02d}{path.suffix.lower()}"
        shutil.copyfile(path, target)
        stored.append(str(target.relative_to(run_dir)))
    stored_matching = []
    for index, row in enumerate(matching_rows, 1):
        target = run_dir / "inputs" / f"matching-{index:02d}{row['file'].suffix.lower()}"
        shutil.copyfile(row["file"], target)
        stored_matching.append({"id": row["id"], "file": str(target.relative_to(run_dir)), "说明": row["说明"]})
    state = {
        "run_id": run_id,
        "mode": "easy",
        "prompt_set": "easy/v20261201",
        "video_profile": VIDEO_PROFILE,
        "status": "init",
        "input_sha256": hashlib.sha256((run_dir / "input.json").read_bytes()).hexdigest(),
        "images": stored,
        "matching_images": stored_matching,
        "steps": {},
    }
    _write_json(run_dir / "state.json", state)
    return run_dir


def _state(run_dir: Path):
    return _read_json(Path(run_dir) / "state.json")


def _settings(original: dict) -> dict:
    params = original["制作参数"]
    return {"duration": params["视频时长"], "ratio": params["画幅"], "resolution": params["清晰度"]}


def _locked_run(function):
    @wraps(function)
    def locked(run_dir, *args, **kwargs):
        with yy_video.file_lock(Path(run_dir) / ".lock"):
            return function(run_dir, *args, **kwargs)
    return locked


@_locked_run
def prepare(run_dir: Path, root: Path = ROOT) -> dict:
    run_dir = Path(run_dir)
    state = _state(run_dir)
    original = _read_json(run_dir / "input.json")
    previous = state.get("steps", {}).get("step_final")
    if previous:
        if previous.get("status") == "prepared":
            return previous
        raise EasyError("已有视频任务，使用 status/collect 查询；重做请新建 run")
    config = yy_video.load_config(Path(root))
    spec = yy_video.resolve_model(config, "seedance-2.5")
    settings = _settings(original)
    prompt = render_easy_prompt(original["视频提示词"], len(state["images"]), state["matching_images"])
    if len(prompt) > spec.max_prompt_chars:
        raise EasyError(f"最终提示词 {len(prompt)} 字，超过模型上限 {spec.max_prompt_chars}")
    tos = yy_video._tos_for(SimpleNamespace(inline=False, tos_expires=None), config)
    image_paths = [str(run_dir / value) for value in state["images"]]
    image_paths += [str(run_dir / row["file"]) for row in state["matching_images"]]
    body = yy_video.build_body(spec, prompt, settings["duration"], settings["ratio"],
                               settings["resolution"], images=image_paths, tos=tos)
    attempt_id = "step_final-yy-" + uuid.uuid4().hex[:12]
    yy_video.prepare_attempt(Path(root), state["run_id"], attempt_id, spec, prompt, body, runs_root=run_dir.parent)
    step = {"status": "prepared", "attempt": f"attempts/{attempt_id}", "provider": "yy",
            "model_key": spec.key, "model_id": spec.model_id, "quoted_cost_yuan": spec.price_yuan}
    state.setdefault("steps", {})["step_final"] = step
    state["status"] = "prepared"
    _write_json(run_dir / "state.json", state)
    return step


def _client(root: Path = ROOT):
    config = yy_video.load_config(Path(root))
    key = yy_video._api_key(SimpleNamespace(api_key=None), config)
    return yy_video.YYClient(config["base_url"], key)


@_locked_run
def submit(run_dir: Path, root: Path = ROOT) -> dict:
    run_dir = Path(run_dir)
    state = _state(run_dir)
    step = state.get("steps", {}).get("step_final") or {}
    if step.get("status") != "prepared":
        raise EasyError("先运行 prepare，再提交")
    attempt_id = Path(step["attempt"]).name
    client = _client(Path(root))
    step["status"] = "submission-unknown"
    state["status"] = "submission-unknown"
    _write_json(run_dir / "state.json", state)
    task = yy_video.submit_attempt(client, Path(root), state["run_id"], attempt_id, runs_root=run_dir.parent)
    step["status"] = task.get("status", "queued")
    step["task_id"] = task.get("id")
    state["status"] = "submitted"
    _write_json(run_dir / "state.json", state)
    return task


@_locked_run
def status(run_dir: Path, root: Path = ROOT) -> dict:
    run_dir = Path(run_dir)
    state = _state(run_dir)
    step = state["steps"]["step_final"]
    attempt_id = Path(step["attempt"]).name
    current = yy_video.status_attempt(_client(Path(root)), Path(root), state["run_id"], attempt_id, runs_root=run_dir.parent)
    step["status"] = current.get("status", step.get("status"))
    step["task_id"] = current.get("id", step.get("task_id"))
    _write_json(run_dir / "state.json", state)
    return current


@_locked_run
def collect(run_dir: Path, root: Path = ROOT) -> dict:
    run_dir = Path(run_dir)
    state = _state(run_dir)
    step = state["steps"]["step_final"]
    attempt_id = Path(step["attempt"]).name
    result = yy_video.collect_attempt(_client(Path(root)), Path(root), state["run_id"], attempt_id, runs_root=run_dir.parent)
    step["status"] = "completed"
    step["task_id"] = result.get("task_id", step.get("task_id"))
    step["result"] = str((run_dir / step["attempt"] / "yy" / "result.json").relative_to(run_dir))
    state["status"] = "completed"
    _write_json(run_dir / "state.json", state)
    return result


def _run_dir(runs_root: Path, run_id: str) -> Path:
    return Path(runs_root) / yy_video._safe_name(run_id, "run id")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="简易模式：用户提示词 + 商品/搭配图，直接提交 YY")
    parser.add_argument("--runs-root", default=str(RUNS_ROOT))
    sub = parser.add_subparsers(dest="command", required=True)

    init = sub.add_parser("init")
    init.add_argument("--input", required=True, type=Path)
    init.add_argument("--image", action="append", default=[], type=Path)
    init.add_argument("--matching", action="append", default=[], type=Path)
    init.add_argument("--run-id")

    for name in ("prepare", "submit", "status", "collect"):
        command = sub.add_parser(name)
        command.add_argument("--run-id", required=True)

    args = parser.parse_args(argv)
    try:
        if args.command == "init":
            run_dir = init_run(args.input, args.image, args.matching, args.run_id, args.runs_root)
            print(run_dir)
        elif args.command == "prepare":
            print(json.dumps(prepare(_run_dir(args.runs_root, args.run_id)), ensure_ascii=False, indent=2))
        elif args.command == "submit":
            print(json.dumps(submit(_run_dir(args.runs_root, args.run_id)), ensure_ascii=False, indent=2))
        elif args.command == "status":
            print(json.dumps(status(_run_dir(args.runs_root, args.run_id)), ensure_ascii=False, indent=2))
        elif args.command == "collect":
            print(json.dumps(collect(_run_dir(args.runs_root, args.run_id)), ensure_ascii=False, indent=2))
    except (EasyError, yy_video.YYError) as exc:
        print("easy: " + str(exc))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
