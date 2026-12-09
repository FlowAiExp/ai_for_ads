#!/usr/bin/env python3
"""Run exactly one ads-video stage through an existing DSH Web service."""
from __future__ import annotations

import argparse
import fcntl
import getpass
import hashlib
import json
import os
import re
import shutil
import sys
import time
import uuid
import urllib.parse
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path

from dsh_web import DEFAULT_URL, DshError, DshWeb
from input_stage import materialize_images, checked_product_files
from production import (PRODUCTION_RULES, FIXED_FIELDS, effective_production, enhance_production, locked_production,
                        normalize_production, selection_of, video_settings)
from contracts import validate_stage_output
from lean_contracts import lean_v2_issues, validate_lean_stage_output
from video_stage import collect_video, prepare_video, reconcile_video, submit_video, required_creative_asset_ids
from matching import matching_sources, matching_input, checked_matching_files

ROOT = Path(__file__).resolve().parents[1]
PROMPT_ROOT = ROOT / "prompts"
DEFAULT_PROMPT_SET = "anchor/vip/v20261201"
COMMON_PROMPT_DIR = PROMPT_ROOT / "common"
COMMON_FINAL_PROMPT = COMMON_PROMPT_DIR / "step_final_视频生成.md"
PE_NAMES = {"step0": "step0_客户资料整理.md", "step1": "step1_商品理解.md", "step2": "step2_编剧.md", "step4": "step4_导演.md", "step5": "step5_导演快修.md"}


def runs_root() -> Path:
    env = (os.environ.get("RUNS_DIR") or "").strip()
    return Path(env).expanduser().resolve() if env else ROOT / "runs"


def default_cookie_file() -> Path:
    env = (os.environ.get("DSH_COOKIE_FILE") or "").strip()
    return Path(env).expanduser().resolve() if env else ROOT / ".local" / "dsh" / "cookies.txt"

def require_installed_assets(health: dict, selection: dict, effective: dict):
    """Reject a selection the running server cannot resolve, before any model stage runs.

    The repository manifest and the installed skill manifest are separate copies;
    step_final resolves media from the installed one. Checking here turns a missing
    skill update into an init-time error instead of a failure after four stages.
    """
    installed = health.get("skillAssets")
    if not isinstance(installed, dict):
        return  # Older plugin: step_final keeps its own availability check.
    for skill, asset_id, _label, _role in required_creative_asset_ids(effective, selection):
        available = installed.get(skill)
        if not isinstance(available, list):
            continue
        if asset_id not in available:
            raise DshError(
                "DSH installed skills cannot resolve " + asset_id +
                " (" + skill + "); run scripts/install_skills.py --update --dsh-home <DSH_HOME of this server> and restart before starting a case"
            )


CHAIN_FILE = "chain.json"
CHAIN_STAGES = ("step0", "step1", "step2", "step4")
REDO_STAGES = ("step5",)
DEFAULT_CHAIN = {"stages": list(CHAIN_STAGES), "review": ["step2"], "prompts": {}, "mode": "anchor"}


def normalize_prompt_set(name: str) -> str:
    """Resolve old preset names while storing one canonical path in new runs."""
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)*", name):
        raise DshError("Invalid prompt set name")
    aliases = {"vip_20261201": "anchor/vip/v20261201", "lean_20261201": "anchor/lean/v20261201",
               "vip/v20261201": "anchor/vip/v20261201", "lean/v20261201": "anchor/lean/v20261201"}
    return aliases.get(name, name)


def prompt_family(name: str) -> str:
    parts = normalize_prompt_set(name).split("/")
    return parts[1] if parts[0] == "anchor" and len(parts) == 3 else parts[0]


def load_chain(path: Path, name: str = "") -> dict:
    """Read the stage chain a prompt set declares; absent file means the full chain.

    A set may declare its stage subset and reuse another preset's stage PE.
    Each run snapshots the chain into state.json for reproducibility.
    """
    file = path / CHAIN_FILE
    data = dict(DEFAULT_CHAIN)
    if file.is_file():
        try:
            data = json.loads(file.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise DshError(f"Prompt set {name or path.name} has an unreadable {CHAIN_FILE}: {exc}")
    if not isinstance(data, dict) or set(data) - {"stages", "review", "mode", "prompts", "spec", "redo"}:
        raise DshError(f"{CHAIN_FILE} accepts only stages, review, mode, prompts, spec and redo")
    stages, review = data.get("stages"), data.get("review", [])
    mode = data.get("mode", "easy" if name.startswith("easy/") else "enhance" if name.startswith("enhance/") else "anchor")
    if mode not in {"anchor", "easy", "enhance"}:
        raise DshError(f"{CHAIN_FILE} has an unknown mode")
    if (not isinstance(stages, list) or (not stages and mode != "easy") or any(not isinstance(item, str) for item in stages)
            or any(item not in CHAIN_STAGES for item in stages) or len(set(stages)) != len(stages)
            or stages != sorted(stages)):
        raise DshError(f"{CHAIN_FILE} stages must be an ascending subset of {', '.join(CHAIN_STAGES)}")
    if mode == "easy" and stages:
        raise DshError(f"{CHAIN_FILE} easy mode has no text stages")
    if mode != "easy":
        for required in ("step0", "step4"):
            if required not in stages:
                raise DshError(f"{CHAIN_FILE} must keep stage {required}; it feeds every later stage")
    if not isinstance(review, list) or any(not isinstance(item, str) for item in review):
        raise DshError(f"{CHAIN_FILE} review must be a list")
    if set(review) - ({"step2"} & set(stages)) or len(set(review)) != len(review):
        raise DshError(f"{CHAIN_FILE} review may only contain step2")
    prompts = data.get("prompts", {})
    if not isinstance(prompts, dict) or set(prompts) - set(stages):
        raise DshError(f"{CHAIN_FILE} prompts must map declared stages")
    for stage, source in prompts.items():
        if not isinstance(source, str) or Path(source).is_absolute() or ".." in Path(source).parts:
            raise DshError(f"{CHAIN_FILE} has an invalid prompt path for {stage}")
        target = (PROMPT_ROOT / source).resolve()
        if (PROMPT_ROOT.resolve() not in target.parents or Path(source).name != PE_NAMES[stage]
                or not target.is_file()):
            raise DshError(f"{CHAIN_FILE} cannot resolve prompt for {stage}: {source}")
    spec = data.get("spec", "v1")
    if spec not in {"v1", "v2"}:
        raise DshError(f"{CHAIN_FILE} spec must be v1 or v2")
    redo = data.get("redo", "")
    if redo and redo not in REDO_STAGES:
        raise DshError(f"{CHAIN_FILE} redo must be one of {', '.join(REDO_STAGES)}")
    return {"stages": stages, "review": review, "prompts": prompts, "mode": mode, "spec": spec, "redo": redo}


STEP3_PROMPT_NAMES = ("step3_编剧快修.md", "step3_一次审修.md")


def step3_prompt_name(directory: Path) -> str:
    for name in STEP3_PROMPT_NAMES:
        if (directory / name).is_file():
            return name
    return ""


def resolve_prompt_set(name: str) -> Path:
    name = normalize_prompt_set(name)
    path = (PROMPT_ROOT / name).resolve()
    if PROMPT_ROOT.resolve() not in path.parents or not path.is_dir():
        raise DshError("Unknown prompt set: " + name)
    chain = load_chain(path, name)
    required = [PE_NAMES[stage] for stage in chain["stages"] if stage not in chain["prompts"]]
    if chain.get("redo"):
        required.append(PE_NAMES[chain["redo"]])
    missing = [item for item in required if not (path / item).is_file()]
    if chain["review"] and not step3_prompt_name(path):
        missing.append("step3 提示词（step3_编剧快修.md 或 step3_一次审修.md）")
    if missing:
        raise DshError(f"Prompt set {name} is missing: " + ", ".join(missing))
    if not COMMON_FINAL_PROMPT.is_file():
        raise DshError("Missing common step_final prompt: " + str(COMMON_FINAL_PROMPT))
    return path


def prompt_dir_for(state: dict) -> Path:
    return resolve_prompt_set(state.get("prompt_set") or DEFAULT_PROMPT_SET)


def prompt_spec(state: dict) -> str:
    """Interface generation of the prompt set: v1 keeps the original payloads, v2 is the newer lean layout."""
    return (state.get("stage_chain") or {}).get("spec", "v1")


def spec_of_prompt_set(name: str) -> str:
    try:
        return load_chain(resolve_prompt_set(name), name).get("spec", "v1")
    except DshError:
        return "v1"


def stage_prompt_file(state: dict, stage: str) -> Path:
    chain = state.get("stage_chain") or load_chain(prompt_dir_for(state), state.get("prompt_set") or DEFAULT_PROMPT_SET)
    if stage not in chain["stages"] and stage != chain.get("redo"):
        raise DshError("Stage is not part of this prompt chain: " + stage)
    source = chain.get("prompts", {}).get(stage)
    if source:
        if (not isinstance(source, str) or Path(source).is_absolute() or ".." in Path(source).parts
                or Path(source).name != PE_NAMES[stage]):
            raise DshError("Run snapshot has an invalid prompt path for " + stage)
        path = (PROMPT_ROOT / source).resolve()
        if PROMPT_ROOT.resolve() not in path.parents:
            raise DshError("Run snapshot prompt leaves the prompt directory: " + stage)
    else:
        path = prompt_dir_for(state) / PE_NAMES[stage]
    if not path.is_file():
        raise DshError("Stage prompt is missing: " + str(path))
    return path


def stage_chain(state: dict):
    """Stage order for this run; snapshotted at init, full chain for older runs."""
    recorded = state.get("stage_chain")
    if isinstance(recorded, dict) and isinstance(recorded.get("stages"), list) and recorded["stages"]:
        return list(recorded["stages"])
    return list(load_chain(prompt_dir_for(state))["stages"])


def run_mode(state: dict) -> str:
    chain = state.get("stage_chain")
    return chain.get("mode", "anchor") if isinstance(chain, dict) else "anchor"


def normalized_for_mode(production: dict, mode: str, rules=PRODUCTION_RULES) -> dict:
    return enhance_production(production) if mode == "enhance" else normalize_production(production, rules)


def locked_for_mode(production: dict, mode: str, rules=PRODUCTION_RULES) -> dict:
    return enhance_production(production) if mode == "enhance" else locked_production(production, rules)


def effective_for_mode(production: dict, changes: dict, mode: str, rules=PRODUCTION_RULES) -> dict:
    return enhance_production(production, changes) if mode == "enhance" else effective_production(production, changes, rules)
SKILLS = ("ecommerce-hosts", "ecommerce-locations", "overseas-ecommerce-writer", "overseas-ecommerce-director")


def strict_json(text):
    # Models commonly fence long JSON output in bare ``` blocks; strip only the
    # fence lines. All content checks (duplicate keys, NaN, structure) still apply.
    stripped = text.strip()
    if stripped.startswith("```"):
        lines = stripped.splitlines()
        if len(lines) >= 2 and lines[-1].strip() == "```" and re.fullmatch(r"```[A-Za-z0-9_-]*", lines[0].strip()):
            stripped = "\n".join(lines[1:-1]).strip()
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise DshError("Duplicate JSON key: " + key)
            result[key] = value
        return result
    def invalid(value):
        raise DshError("Non-finite JSON number: " + value)
    try:
        return json.loads(stripped, object_pairs_hook=pairs, parse_constant=invalid)
    except ValueError as exc:
        raise DshError("Invalid JSON: " + str(exc)) from None


def read_json(path):
    return strict_json(path.read_text(encoding="utf-8"))


CUSTOMER_SECTIONS = ("图片文字", "商品资料", "创作要求", "客户表达重点", "创作参考", "疑点与冲突")


def customer_sources(original):
    """Keep customer text channels and their provenance separate."""
    creative = original.get("创作要求", "")
    product = original.get("商品详情", "")
    documents = original.get("补充文件", [])
    if not isinstance(creative, str) or not isinstance(product, str) or not isinstance(documents, list):
        raise DshError("创作要求 and 商品详情 must be text; 补充文件 must be a list")
    sources = set()
    for item in documents:
        if (not isinstance(item, dict) or set(item) != {"来源", "文本"} or
                not isinstance(item["来源"], str) or not item["来源"].strip() or
                not isinstance(item["文本"], str) or not item["文本"].strip() or
                item["来源"] in sources):
            raise DshError("Each 补充文件 item needs unique 来源 and nonempty 文本")
        sources.add(item["来源"])
    result = {"创作要求": creative, "商品详情": product, "补充文件": documents}
    if "搭配要求" in original:
        if not isinstance(original["搭配要求"], str):
            raise DshError("搭配要求 must be text")
        result["搭配要求"] = original["搭配要求"]
    return result


def collection_production(production):
    """Temporary legacy context for read-only collection, never a new input."""
    result = deepcopy(production)
    if type(result.get("是否生成音频")) is bool:
        result["是否生成音频"] = "是" if result["是否生成音频"] else "否"
    return result


def ensure_locked_snapshot(state, original, readonly_legacy=False):
    """Keep original fingerprints and this run's locked values unchanged."""
    if state.get("input_sha256") is not None and input_fingerprint(original) != state["input_sha256"]:
        raise DshError("Run input differs from the initialized snapshot; initialize a new run")
    fixed = state.get("locked_production")
    if fixed is not None:
        production = original["制作参数"]
        mode = run_mode(state)
        validated = locked_for_mode(collection_production(production) if readonly_legacy else production, mode, state.get("production_rules", "legacy-ten"))
        current = ({key: production[key] if key in production else fixed.get(key) for key in fixed}
                   if readonly_legacy else validated)
        if current != fixed or any(type(current[key]) is not type(fixed.get(key)) for key in current):
            raise DshError("Locked production settings differ from the initialized run")


def input_fingerprint(original):
    payload = json.dumps(original, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def customer_brief(result):
    """Best-effort view of step0; never blocks on shape."""
    if not isinstance(result, dict):
        return result
    brief = result.get("客户信息整理")
    return brief if brief is not None else result


def validate_customer_provenance(brief, original, image_count, matching_ids=()):
    sources = customer_sources(original)
    allowed = {"商品图:" + str(index) for index in range(1, image_count + 1)}
    for key in ("创作要求", "商品详情", "搭配要求"):
        if sources.get(key, "").strip():
            allowed.add(key)
    allowed.update("补充文件:" + item["来源"] for item in sources["补充文件"])
    allowed.update("搭配图:" + asset_id for asset_id in matching_ids)
    for item in brief.get("搭配图片文字", []):
        if item["素材编号"] not in matching_ids:
            raise DshError("step0 cited a nonexistent matching image")
    for item in brief["图片文字"]:
        if item["index"] > image_count:
            raise DshError("step0 cited a nonexistent product image")
    for section in ("商品资料", "商品操作流程", "创作要求", "客户表达重点", "疑点与冲突", "创作参考", "搭配要求"):
        # Empty optional text fields can be cited to describe missing information,
        # but cannot support product facts, customer requests or references.
        section_sources = allowed | {"创作要求", "商品详情", "搭配要求"} if section == "疑点与冲突" else allowed
        for item in brief.get(section, []):
            if item["来源"] not in section_sources:
                raise DshError("step0 cited an unknown source in " + section + ": " + item["来源"])



def load_case(path):
    path = path.resolve(strict=True)
    spec = read_json(path)
    if (not isinstance(spec, dict) or not {"input", "images"} <= set(spec) or
            set(spec) - {"input", "images", "matching_images"} or
            not isinstance(spec["images"], list) or not spec["images"]):
        raise DshError("Case must contain input and a nonempty images list")
    def resource(value):
        if not isinstance(value, str) or not value:
            raise DshError("Case resource paths must be nonempty strings")
        candidate = (path.parent / value).resolve(strict=True)
        if path.parent not in candidate.parents or not candidate.is_file():
            raise DshError("Case resources must be files inside the case directory")
        return candidate
    matching_sources(spec, path.parent)
    return resource(spec["input"]), [resource(value) for value in spec["images"]]


def direct_enabled() -> bool:
    """Text stages call the model directly by default; TEXT_BACKEND=dsh opts back into DSH."""
    return (os.environ.get("TEXT_BACKEND") or "direct").strip().lower() != "dsh"


def require_yy_model_for(settings):
    """Reject locked video settings no available YY model can run, before any stage runs."""
    import model_router

    request = {"duration": settings["duration"], "ratio": settings["ratio"], "resolution": settings["resolution"]}
    try:
        result = model_router.plan(model_router.load_catalog(ROOT / "config" / "yy" / "models.json"), request=request)
    except (model_router.RouterError, OSError, ValueError) as exc:
        raise DshError("无法校验 YY 模型目录：" + str(exc)) from exc
    if not result["candidates"]:
        raise DshError("YY 路线没有支持本次设置的模型（" + json.dumps(request, ensure_ascii=False) + "）：\n"
                       + model_router.describe(result))


def require_product_name(original):
    """v2 treats 商品名称 as a required customer input; step1 names the product from it."""
    value = original.get("商品名称")
    if not isinstance(value, str) or not value.strip():
        raise DshError("v2 需要非空的 商品名称")
    return value.strip()


def preferred_video_model(original):
    """Customer 视频模型id: a starting point for model selection, never a hard override."""
    value = original.get("视频模型id")
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise DshError("视频模型id 必须是非空文本")
    return value.strip()


def prepare_workspace(run_dir, url, server_cwd=None):
    workspace = run_dir / "workspace"
    workspace.mkdir(mode=0o700)
    (workspace / ".tmp").mkdir(mode=0o700)
    note = "本目录是当前任务专用工作区。必要的临时文件只写入本目录或 .tmp/；不要反复把完整稿写入、读回并用脚本自检。不要向项目根目录、case输入目录或skill源码写入运行结果。参考资料可按需只读。\n"
    (workspace / "AGENTS.md").write_text(note, encoding="utf-8")
    if server_cwd:
        if not server_cwd.startswith("/"):
            raise DshError("--server-cwd must be an absolute, task-specific server workspace")
        return server_cwd
    if urllib.parse.urlsplit(url).hostname not in {"localhost", "127.0.0.1", "::1"}:
        raise DshError("Remote DSH requires --server-cwd pointing to a dedicated workspace created on that server")
    return str(workspace.resolve())


def write_run_index(run_dir, state):
    sessions = state.get("sessions", {})
    session_line = " · ".join(f"{stage}: `{sid}`" for stage, sid in sorted(sessions.items())) if sessions else "`" + state.get("session_id", "") + "`"
    lines = ["# 运行导航", "", "run_id: `" + state["run_id"] + "`", "", "DSH 会话: " + session_line, "",
             "[任务状态](state.json) · [原始输入快照](input.json) · [输入素材](inputs/) · [模型工作区](workspace/) · [报告](reports/)", "",
             "| 阶段 | 状态 | 尝试目录 | 结果 |", "| --- | --- | --- | --- |"]
    for stage, item in sorted(state.get("steps", {}).items()):
        attempt = item.get("attempt", "")
        result = item.get("result", "")
        attempt_link = f"[查看]({attempt}/)" if attempt else "—"
        result_link = f"[结果]({result})" if result else "—"
        lines.append(f"| {stage} | {item.get('status', '')} | {attempt_link} | {result_link} |")
    for item in state.get("video_history", []):
        attempt = item.get("attempt", "")
        result = item.get("result", "")
        attempt_link = f"[查看]({attempt}/)" if attempt else "—"
        result_link = f"[结果]({result})" if result else "—"
        lines.append(f"| step_final 历史 | {item.get('status', '')} | {attempt_link} | {result_link} |")
    for stage in ("step2", "step4"):
        item = state.get("steps", {}).get(stage, {})
        if item.get("review"):
            relative = Path(item["attempt"]) / "adopted.txt"
            lines += ["", f"[{stage} 采用稿]({relative.as_posix()}) · 遗留问题：{len(item.get('issues', []))} 项"]
    item = state.get("steps", {}).get("step4", {})
    relative = Path(item.get("attempt", ".")) / "director.md"
    if (run_dir / relative).is_file():
        lines += ["", f"[可读导演稿]({relative.as_posix()})"]
    input_step = state.get("steps", {}).get("step0", {})
    if input_step.get("status") == "completed":
        relative = Path(input_step["attempt"]) / "image-manifest.json"
        if (run_dir / relative).is_file():
            lines += ["", f"[有效商品图与搭配图清单]({relative.as_posix()})"]
    video_step = state.get("steps", {}).get("step_final", {})
    if video_step.get("status") == "completed":
        for video in sorted((run_dir / video_step.get("attempt", ".") / "generated").glob("*.mp4")):
            lines += ["", f"[最终视频]({video.relative_to(run_dir).as_posix()})"]
    lines += ["", "attempts/ 保留成功与失败尝试；state.json 指向当前采用的尝试。历史快照中的旧路径保留原始证据，不代表当前源码目录。", ""]
    (run_dir / "README.md").write_text("\n".join(lines), encoding="utf-8")


def default_model_file(prompt_set: str) -> Path:
    """Direct runs need provider-correct model ids; DSH keeps the shared schedule."""
    family = prompt_family(prompt_set)
    base = "stage_models_lean.json" if family == "lean" else "stage_models.json"
    if direct_enabled():
        provider = (os.environ.get("DIRECT_PROVIDER") or "volcengine-ark").strip().lower()
        suffix = "ark" if provider in {"ark", "volcengine-ark", "volcengine"} else "google"
        candidate = ROOT / "config" / base.replace(".json", "_" + suffix + ".json")
        if candidate.is_file():
            return candidate
    return ROOT / "config" / base


def load_stage_models(path, provider=None, model=None, reasoning_effort=None):
    schedule = read_json(path)
    expected = {"step0", "step1", "step2", "step4", "review"}
    if (not isinstance(schedule, dict) or not expected <= set(schedule)
            or set(schedule) - (expected | {"step5"})):
        raise DshError("Stage-model configuration must contain step0, step1, step2, step4, review and optional step5")
    for stage, selection in schedule.items():
        if not isinstance(selection, dict) or set(selection) != {"provider", "model", "reasoning_effort"}:
            raise DshError("Invalid model configuration for stage " + stage)
        for key, value in selection.items():
            if not isinstance(value, str) or not value.strip():
                raise DshError("Model selection values must be nonempty strings")
        if stage == "review":
            continue
        for key, override in [("provider", provider), ("model", model), ("reasoning_effort", reasoning_effort)]:
            if override is not None:
                if not override.strip():
                    raise DshError("Model selection overrides must not be blank")
                selection[key] = override
    return schedule


def model_for_stage(state, stage):
    return dict(state["stage_models"][stage])


def require_available_models(catalog, schedule):
    available = {(group["id"], model["id"]) for group in catalog["groups"] for model in group["models"]}
    for stage, selection in schedule.items():
        if (selection["provider"], selection["model"]) not in available:
            raise DshError(f"Stage {stage} model is unavailable on this DSH Web server: {selection['provider']} / {selection['model']}")


def select_stage_model(client, state, stage, session_id=None):
    selected = model_for_stage(state, stage)
    expected = {"provider": selected["provider"], "model": selected["model"], "reasoningEffort": selected["reasoning_effort"]}
    reply = client.rpc("model", {"sessionId": session_id or state["session_id"], **expected}, channel="ads-video")
    if reply.get("selected") != expected:
        raise DshError("Server model-selection acknowledgement mismatch")
    return selected


def save_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp-" + uuid.uuid4().hex)
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temp, path)
    if path.name == "state.json" and isinstance(value, dict) and "run_id" in value:
        write_run_index(path.parent, value)


@contextmanager
def locked(run_dir):
    with (run_dir / ".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise DshError("Another client is operating this run") from None
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def reject_null(value):
    if value is None:
        raise DshError("Stage output contains null")
    if isinstance(value, dict):
        for item in value.values():
            reject_null(item)
    elif isinstance(value, list):
        for item in value:
            reject_null(item)


def validate_output(stage, value, image_prompts_enabled=False, production=None, product=None, writer=None,
                    prompt_set=DEFAULT_PROMPT_SET):
    """Offline contract check; the pipeline does not call this for stage gating."""
    reject_null(value)
    if spec_of_prompt_set(prompt_set) == "v2":
        if stage == "step2" and not {"本片设定", "本片展示搭配", "镜头", "创作资产补充建议"} <= set(value):
            raise DshError("v2 step2 须包含 本片设定、本片展示搭配、镜头、创作资产补充建议")
        if stage == "step4" and not {"详细分镜剧本", "创作资产补充建议"} <= set(value):
            raise DshError("v2 step4 须包含 详细分镜剧本、创作资产补充建议")
        return "completed"
    if prompt_family(prompt_set) == "lean" and stage in {"step2", "step4"}:
        return validate_lean_stage_output(stage, value, production, writer, image_prompts_enabled)
    return validate_stage_output(stage, value, image_prompts_enabled, production, product, writer)


def image_prompt_setting(original):
    value = original.get("补充素材生图提示词", "否")
    if not isinstance(value, str) or value not in {"是", "否"}:
        raise DshError("补充素材生图提示词 must be 是 or 否")
    return value == "是"


def stage_input(stage, original, results, matching_refs=None, mode="anchor", rules=PRODUCTION_RULES, spec="v1"):
    sources = customer_sources(original) if stage in {"step0", "step1"} else None
    refs = {"搭配参考图": matching_refs} if matching_refs else {}
    if spec == "v2":
        # v2 keeps one mixed image pool and passes only the fields its prompts declare.
        brief = customer_brief(results.get("step0") or {})
        product = results.get("step1") or {}
        if stage in {"step0", "step1"}:
            value = {key: original[key] for key in ("商品详情", "创作要求", "搭配要求")
                     if isinstance(original.get(key), str) and original[key].strip()}
            name = original.get("商品名称")
            if isinstance(name, str) and name.strip():
                # The customer's name goes to step1 directly so a step0 paraphrase cannot drift.
                value["商品名称"] = name.strip()
            if stage == "step0":
                value["是否人脸遮盖"] = original.get("是否人脸遮盖", "否")
            if stage == "step1" and isinstance(brief, dict):
                for key in ("客户要求", "商品事实", "卖点与声明", "操作流程", "图片清单", "搭配要求", "疑点"):
                    if key in brief:
                        value[key] = brief[key]
            return value
        if stage == "step2":
            value = {}
            if isinstance(brief, dict):
                value["客户要求"] = brief.get("客户要求", [])
                value["搭配要求"] = brief.get("搭配要求", [])
            if isinstance(product, dict):
                value["商品事实"] = product.get("商品", {})
                value["固定部件"] = product.get("固定部件", [])
                value["图片角色"] = product.get("图片角色", {})
            selection = selection_of(original, rules)
            value.update({"主播": selection["主播"], "主播基础穿搭": selection["穿搭"],
                          "拍摄场地": selection["场地"],
                          "主播 skill": original.get("主播 skill", "ecommerce-hosts"),
                          "场地 skill": original.get("场地 skill", "ecommerce-locations"),
                          "编剧 skill": original.get("编剧 skill", "overseas-ecommerce-writer"),
                          "制作参数": normalize_production(original["制作参数"], rules)})
            return value
        if stage == "step4":
            return {"编剧稿": results["step2"],
                    "商品事实": product.get("商品", {}) if isinstance(product, dict) else {},
                    "固定部件": product.get("固定部件", []) if isinstance(product, dict) else [],
                    "制作参数": results.get("有效制作参数", original["制作参数"]),
                    "导演 skill": original.get("导演 skill", "overseas-ecommerce-director")}
    if stage == "step0":
        settings = locked_for_mode(original["制作参数"], mode, rules)
        if mode == "anchor" and rules == PRODUCTION_RULES:
            settings.update(FIXED_FIELDS)
        return {**sources, **refs, "制作参数": settings,
                "创作模式": "增强模式" if mode == "enhance" else "主播模式",
                "是否人脸遮盖": original.get("是否人脸遮盖", "否")}
    if stage == "step1":
        return {**sources, **refs, "客户信息整理": customer_brief(results["step0"])}
    if stage == "step2":
        if mode == "enhance":
            storyboard = original.get("分镜剧本")
            if not isinstance(storyboard, str) or not storyboard.strip():
                raise DshError("增强模式需要非空的 分镜剧本")
            value = {"分镜剧本": storyboard, "制作参数": enhance_production(original["制作参数"]),
                     "编剧 skill": original.get("编剧 skill", "overseas-ecommerce-writer"), **refs}
            if results.get("step1") is not None:
                value["商品理解"] = results["step1"]
            for key in ("搭配要求", "重做反馈"):
                if isinstance(original.get(key), str) and original[key].strip():
                    value[key] = original[key].strip()
            return value
        allowed = ["制作参数", "编剧名字", "剧情构想数量", "主播 skill", "场地 skill", "编剧 skill"]
        value = {key: original[key] for key in allowed if key in original}
        selection = selection_of(original, rules)
        value["客户指定主播"] = selection["主播"]
        value["客户指定主播基础穿搭"] = selection["穿搭"]
        value["场地名字"] = selection["场地"]
        value["制作参数"] = normalize_production(original["制作参数"], rules)
        value["创作模式"] = "主播模式"
        value["客户信息整理"] = customer_brief(results["step0"])
        if results.get("step1") is not None:
            value["商品理解"] = results["step1"]
        if isinstance(original.get("重做反馈"), str) and original["重做反馈"].strip():
            value["重做反馈"] = original["重做反馈"].strip()
        value.update(refs)
        return value
    if stage == "step5":
        product = results.get("step1") or {}
        return {"详细分镜剧本": results.get("详细分镜剧本", ""),
                "重做反馈": original.get("重做反馈", ""),
                "商品事实": product.get("商品", {}) if spec == "v2" and isinstance(product, dict) else product,
                "制作参数": results.get("有效制作参数", original["制作参数"]),
                "编剧稿": results.get("step2")}
    value = {"制作参数": results.get("有效制作参数", original["制作参数"]), "编剧稿": results["step2"],
             "导演 skill": original.get("导演 skill", "overseas-ecommerce-director"),
             "补充素材生图提示词": "是" if image_prompt_setting(original) else "否"}
    if mode == "anchor":
        selection = selection_of(original, rules)
        value.update({"主播 skill": original.get("主播 skill", "ecommerce-hosts"),
                      "场地 skill": original.get("场地 skill", "ecommerce-locations"),
                      "主播编号": selection["主播"], "穿搭编号": selection["穿搭"], "场地编号": selection["场地"]})
    if results.get("step1") is not None:
        value["商品理解"] = results["step1"]
    if results.get("编剧稿问题"):
        value["编剧稿问题"] = results["编剧稿问题"]
    if results.get("动作与辨认窗口") is not None:
        value["动作与辨认窗口"] = results["动作与辨认窗口"]
    value.update(refs)
    return value


def events_of(page):
    return [row["event"] for row in page.get("records", []) if row.get("type") == "event"]


def latest_text(records):
    # session/wait deliberately returns newest-first messages.
    for record in records:
        event = record.get("event", {})
        data = event.get("data", {})
        content = data.get("message", data).get("content", [])
        text = "".join(block.get("text", "") for block in content if block.get("type") == "text")
        if text.strip():
            return text
    return ""


def get_history(client, session_id, after_seq):
    request = {"address": {"kind": "session", "sessionId": session_id}, "maxMessages": 50}
    events = []
    while True:
        page = client.request("session/events", request)
        batch = events_of(page)
        events = batch + events
        if not page.get("hasMore") or not batch or batch[0]["seq"] <= after_seq:
            break
        before = batch[0]["seq"]
        if before >= request.get("beforeSeq", before + 1):
            raise DshError("History cursor made no progress")
        request["beforeSeq"] = before
    return [event for event in events if event["seq"] > after_seq]


def review_enabled(state, stage):
    if stage != "step2" or state.get("workflow_mode") != "review-once":
        return False
    stages = state.get("review_stages", ["step2"])
    return stage in stages


def adopted_document(stage, text):
    try:
        value = strict_json(text)
    except DshError:
        return text
    if stage in {"step4", "step5"} and isinstance(value, dict) and isinstance(value.get("详细分镜剧本"), str):
        return value["详细分镜剧本"]
    return json.dumps(value, ensure_ascii=False, indent=2)


def v2_stage_issues(run_dir, state, stage, value):
    """Machine findings for a v2 reply; recorded as issues, never a gate."""
    def result(name):
        step = state.get("steps", {}).get(name) or {}
        if not step.get("result"):
            return None
        try:
            loaded = load_result(run_dir, step)
        except (DshError, OSError, ValueError):
            return None
        return loaded if isinstance(loaded, dict) else None

    original = read_json(run_dir / "input.json")
    context = {"images": len(state.get("images", [])),
               "production": original.get("制作参数", {}),
               "product_name": original.get("商品名称"),
               "rules": state.get("production_rules", "legacy-ten"),
               "step1": result("step1"), "step2": result("step2")}
    return lean_v2_issues(stage, value, context)


def inspect_text(run_dir, state, stage, text):
    try:
        value = strict_json(text)
    except DshError as exc:
        return None, [str(exc)]
    if not isinstance(value, dict):
        return None, ["阶段回复不是 JSON 对象；原文仍会交给下游模型"]
    # Contract checkers are offline tools. Model output, including an abnormal
    # envelope, is archived and handed downstream for later log inspection.
    if prompt_spec(state) == "v2":
        return value, v2_stage_issues(run_dir, state, stage, value)
    return value, []


def unescape_text(text):
    """Turn literal escape sequences from a plain-text reply into real characters."""
    if not isinstance(text, str) or ("\\" not in text):
        return text
    out = []
    index = 0
    mapping = {"n": "\n", "r": "\r", "t": "\t", '"': '"', "\\": "\\"}
    while index < len(text):
        char = text[index]
        if char == "\\" and index + 1 < len(text) and text[index + 1] in mapping:
            out.append(mapping[text[index + 1]])
            index += 2
            continue
        out.append(char)
        index += 1
    return "".join(out)


def resolve_effective_production(run_dir, state, step, value):
    """Effective settings for this run: customer values plus the writer's non-locked adjustments.

    A review draft that omits 制作参数调整 keeps the adjustments already adopted for
    this run instead of silently reverting to the customer's original settings.
    """
    original = read_json(run_dir / "input.json")["制作参数"]
    mode = run_mode(state)
    rules = state.get("production_rules", "legacy-ten")
    effective = normalized_for_mode(original, mode, rules)
    adopted = step.get("production_adjustments")
    if isinstance(value, dict) and isinstance(value.get("制作参数调整"), dict):
        try:
            candidate = effective_for_mode(original, value["制作参数调整"], mode, rules)
            if video_settings(candidate) != state.get("video_settings", video_settings(original)):
                raise DshError("制作参数调整改变锁定视频设置")
            effective = candidate
            step["production_adjustments"] = value["制作参数调整"]
        except (DshError, KeyError, TypeError, ValueError) as exc:
            step.setdefault("issues", []).append("制作参数调整未采用：" + str(exc))
    elif isinstance(adopted, dict):
        try:
            candidate = effective_for_mode(original, adopted, mode, rules)
            if video_settings(candidate) != state.get("video_settings", video_settings(original)):
                raise DshError("已采用的制作参数调整改变锁定视频设置")
            effective = candidate
            step.setdefault("issues", []).append("本稿未带制作参数调整，沿用已采用的调整")
        except (DshError, KeyError, TypeError, ValueError) as exc:
            step.setdefault("issues", []).append("已采用的制作参数调整未沿用：" + str(exc))
    elif value is not None:
        step.setdefault("issues", []).append("制作参数调整不可用，沿用客户原始制作参数")
    return effective


def adopt_text(run_dir, state, stage, text, extra_issues=()):
    step = state["steps"][stage]
    attempt = run_dir / step["attempt"]
    (attempt / "adopted.txt").write_text(text, encoding="utf-8")
    value, issues = inspect_text(run_dir, state, stage, text)
    step["issues"] = list(dict.fromkeys([*issues, *extra_issues]))
    if value is None and stage == "step4" and text.strip():
        previous = load_result(run_dir, step) if step.get("result") else {}
        value = {**(previous if isinstance(previous, dict) else {}),
                 "详细分镜剧本": unescape_text(text)}
    if value is not None:
        path = attempt / "adopted-result.json"
        save_json(path, value)
        step["result"] = str(path.relative_to(run_dir))
    elif stage != "step4" or "result" not in step:
        step.pop("result", None)
    if stage == "step2":
        effective = resolve_effective_production(run_dir, state, step, value)
        path = attempt / "effective-production.json"
        save_json(path, effective)
        step["effective_production"] = str(path.relative_to(run_dir))
    if stage in {"step4", "step5"}:
        document = adopted_document(stage, text)
        if document.strip():
            (attempt / "director.md").write_text(unescape_text(document), encoding="utf-8")
        else:
            step["issues"].append("导演稿没有可用文本")
    if stage == "step5" and step.get("status") == "completed":
        state["redo_revision"] = int(state.get("redo_revision", 0)) + 1
        step["revision"] = state["redo_revision"]
    save_json(run_dir / "state.json", state)


def review_input(run_dir, state, stage):
    original = read_json(run_dir / "input.json")
    step = state["steps"][stage]
    brief = customer_brief(load_result(run_dir, state["steps"]["step0"]))
    product_step = state["steps"].get("step1")
    product = load_result(run_dir, product_step) if product_step and product_step.get("result") else None
    document = adopted_document(stage, (run_dir / step["attempt"] / "adopted.txt").read_text(encoding="utf-8"))
    payload = {"阶段": stage, "稿件文本": document,
               "客户要求": {key: original.get(key, "") for key in ("创作要求", "商品详情", "搭配要求")},
               "操作依据": brief.get("商品操作流程", []) if isinstance(brief, dict) else brief,
               "商品理解": product,
               "机器检查提示": step.get("issues", [])}
    if prompt_family(state.get("prompt_set") or DEFAULT_PROMPT_SET) == "lean" and isinstance(brief, dict):
        payload["客户要求"] = {key: brief.get(key, []) for key in
                           ("创作要求", "客户表达重点", "搭配要求", "创作参考")}
    if prompt_spec(state) == "v2" and isinstance(brief, dict):
        payload["客户要求"] = brief.get("客户要求", [])
        payload["搭配要求"] = brief.get("搭配要求", [])
        if isinstance(product, dict):
            payload["商品事实"] = product.get("商品", {})
            payload["图片角色"] = product.get("图片角色", {})
            payload.pop("商品理解", None)
    if run_mode(state) == "enhance":
        payload["分镜剧本"] = original.get("分镜剧本", "")
        payload["商品理解"] = product
    effective_path = step.get("effective_production")
    payload["制作参数"] = (read_json(run_dir / effective_path) if effective_path else
                           normalized_for_mode(original["制作参数"], run_mode(state),
                                               state.get("production_rules", "legacy-ten")))
    if run_mode(state) == "anchor":
        payload["创作模式"] = "主播模式"
    if isinstance(original.get("重做反馈"), str) and original["重做反馈"].strip():
        payload["重做反馈"] = original["重做反馈"].strip()
    refs = matching_input(state)
    if refs:
        payload["搭配参考图"] = refs
    if isinstance(product, dict) and product.get("搭配参考") is not None:
        payload["搭配参考"] = product["搭配参考"]
    if step.get("review_focus"):
        payload["已知疑点"] = step["review_focus"]
    parallel = [line.strip() for line in document.splitlines() if
                not line.lstrip().startswith(("- **拍摄", "- **台词")) and
                re.search(r"(?:双手|两手|两只手).{0,160}(?:同时|分别|各自)|(?:同时|分别|各自).{0,160}(?:双手|两手|两只手)", line)]
    if parallel:
        payload["并行操作核对片段"] = parallel[:6]
    if stage == "step4":
        upstream = state["steps"]["step2"]
        if run_mode(state) == "enhance" or prompt_family(state.get("prompt_set") or DEFAULT_PROMPT_SET) == "lean":
            if upstream.get("effective_production"):
                payload["制作参数"] = read_json(run_dir / upstream["effective_production"])
        writer = (read_json(run_dir / upstream["result"]) if upstream.get("result") else
                  (run_dir / upstream["attempt"] / "adopted.txt").read_text(encoding="utf-8"))
        keys = (("本片设定", "本片展示搭配", "镜头", "创作资产补充建议")
                if prompt_family(state.get("prompt_set") or DEFAULT_PROMPT_SET) == "lean" else
                ("本片设定", "参考分镜处理", "本片展示搭配", "镜头", "创作资产补充建议")
                if run_mode(state) == "enhance" else ("剧情设计", "口播字幕与配时"))
        payload["编剧稿"] = ({key: writer[key] for key in keys if key in writer}
                           if isinstance(writer, dict) else writer)
        payload["遗留问题"] = upstream.get("issues", [])
    if prompt_spec(state) == "v2":
        # The v2 review prompt declares five inputs; keep the machine findings as a hint.
        keep = ("稿件文本", "客户要求", "搭配要求", "商品事实", "图片角色", "制作参数", "机器检查提示", "已知疑点",
                "并行操作核对片段")
        return {key: payload[key] for key in keep if key in payload}
    return payload


def video_provider() -> str:
    """Video route declared in config/video_stage.json (yy or volcengine-ark)."""
    try:
        value = read_json(ROOT / "config" / "video_stage.json")
    except (DshError, OSError, ValueError):
        return ""
    provider = str(value.get("provider") or "").strip()
    profile = str(value.get("video_profile") or "").strip()
    if provider:
        return provider
    return "yy" if "yy" in profile else ""


def video_client(client):
    """Direct text backend is DSH-free end to end; YY video needs no DSH client."""
    if direct_enabled():
        if video_provider() not in {"yy", "haomao"}:
            raise DshError("direct 后端只支持 YY / 好猫（haomao）视频路线；请把 config/video_stage.json 的 provider 设为 yy 或 haomao")
        return None
    return client


def current_director_text(run_dir, state):
    """Latest director script: a completed step5 redo wins over step4."""
    for stage in ("step5", "step4"):
        step = state.get("steps", {}).get(stage) or {}
        if step.get("status") != "completed" or not step.get("attempt"):
            continue
        for name in ("director.md", "result.json"):
            path = run_dir / step["attempt"] / name
            if not path.is_file():
                continue
            if name == "director.md":
                text = path.read_text(encoding="utf-8")
            else:
                value = read_json(path)
                text = value.get("详细分镜剧本") if isinstance(value, dict) else ""
            if isinstance(text, str) and text.strip():
                return unescape_text(text)
    raise DshError("No completed director script; run step4 first")


def build_stage_payload(run_dir, state, stage):
    """Assemble the per-stage business payload shared by the DSH and direct backends."""
    original = read_json(run_dir / "input.json")
    results = {key: load_result(run_dir, item) for key, item in state["steps"].items()
               if item["status"] == "completed" and item.get("result")}
    if stage == "step5":
        results["详细分镜剧本"] = current_director_text(run_dir, state)
        results["重做反馈"] = state.get("redo_feedback") or original.get("重做反馈", "")
    if stage == "step4":
        writer_step = state["steps"]["step2"]
        if "step2" not in results and review_enabled(state, "step2"):
            results["step2"] = (run_dir / writer_step["attempt"] / "adopted.txt").read_text(encoding="utf-8")
        window = None
        if isinstance(results.get("step2"), dict):
            speech = results["step2"].get("口播字幕与配时")
            timing = speech.get("配时评估") if isinstance(speech, dict) else None
            window = timing.get("动作与辨认窗口") if isinstance(timing, dict) else None
        else:
            adopted_result = run_dir / writer_step["attempt"] / "adopted-result.json"
            if adopted_result.is_file():
                try:
                    structured = read_json(adopted_result)
                    speech = structured.get("口播字幕与配时") if isinstance(structured, dict) else None
                    timing = speech.get("配时评估") if isinstance(speech, dict) else None
                    window = timing.get("动作与辨认窗口") if isinstance(timing, dict) else None
                except (DshError, OSError, ValueError):
                    window = None
        if window is not None:
            results["动作与辨认窗口"] = window
        if review_enabled(state, "step2"):
            results["编剧稿问题"] = writer_step.get("issues", [])
        effective_path = writer_step.get("effective_production")
        if not effective_path:
            raise DshError("step2 has no effective production snapshot")
        results["有效制作参数"] = read_json(run_dir / effective_path)
        if state.get("locked_production") is not None and locked_for_mode(results["有效制作参数"], run_mode(state), state.get("production_rules", "legacy-ten")) != state["locked_production"]:
            raise DshError("Effective production differs from the initialized locked settings")
    payload = stage_input(stage, original, results, matching_input(state), mode=run_mode(state),
                          rules=state.get("production_rules", "legacy-ten"), spec=prompt_spec(state))
    return payload


def submit_review(client, run_dir, state, stage):
    step = state["steps"][stage]
    if step.get("review"):
        raise DshError("本阶段已提交过一次审修；使用 collect 查询，不再提交")
    if "review" not in state.get("stage_models", {}):
        raise DshError("该 run 初始化时没有审修模型快照，请新建 run")
    attempt = run_dir / step["attempt"] / "review"
    attempt.mkdir(mode=0o700, exist_ok=True)
    if "review" not in step and (attempt / "request.json").is_file():
        raise DshError("审修目录已有提交记录但状态缺失；先在 DSH 会话核对，不要重复提交")
    prompt_dir = prompt_dir_for(state)
    prompt_name = step3_prompt_name(prompt_dir)
    if not prompt_name:
        raise DshError("缺少审修提示词：" + str(prompt_dir / STEP3_PROMPT_NAMES[0]))
    prompt_path = prompt_dir / prompt_name
    prompt = prompt_path.read_text(encoding="utf-8")
    if "review_session_id" not in step:
        requested = state["run_id"] + "-review-" + stage
        created = client.request("session/create", {"cwd": state["server_cwd"], "sessionId": requested})
        step["review_session_id"] = created["sessionId"]
        save_json(run_dir / "state.json", state)
    session_id = step["review_session_id"]
    selected = step.get("review_model_selection") or model_for_stage(state, "review")
    if not selected.get("reasoning_effort"):
        raise DshError("审修模型缺少推理等级")
    catalog = client.rpc("session/modelCatalog", {})
    models = [model for group in catalog["groups"] if group["id"] == selected["provider"]
              for model in group["models"] if model["id"] == selected["model"]]
    if len(models) != 1:
        raise DshError("审修模型在当前 DSH 中不可用")
    efforts = {item["id"] for item in models[0].get("reasoning", {}).get("efforts", [])}
    effort = selected["reasoning_effort"]
    if effort not in efforts:
        raise DshError("审修模型不支持所选推理等级：" + effort)
    expected = {"provider": selected["provider"], "model": selected["model"], "reasoningEffort": effort}
    chosen = client.rpc("model", {"sessionId": session_id, **expected}, channel="ads-video")
    if chosen.get("selected") != expected:
        raise DshError("审修模型选择未得到确认")
    server = client.request("session/state", {"sessionId": session_id})
    if server["running"] or server.get("pendingInput") or server.get("queue"):
        raise DshError("审修会话仍忙；先 collect，不得重新提交")
    installed = client.rpc("stage", {"sessionId": session_id, "stage": stage, "prompt": prompt}, channel="ads-video")
    digest = hashlib.sha256(prompt.encode()).hexdigest()
    if installed.get("promptSha256") != digest:
        raise DshError("审修提示词注册校验失败")
    payload = review_input(run_dir, state, stage)
    save_json(attempt / "input.json", payload)
    (attempt / "system.md").write_text(prompt, encoding="utf-8")
    request = {"sessionId": session_id, "requestId": str(uuid.uuid4()), "mode": "queue",
               "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
               "clientTimeZone": "Asia/Shanghai"}
    save_json(attempt / "request.json", request)
    step["review"] = {"status": "submission-unknown", "attempt": str(attempt.relative_to(run_dir)),
                      "session_id": session_id, "submitted_at": time.time(), "model_selection": expected,
                      "request_id": request["requestId"], "after_seq": server["cursor"], "prompt_sha256": digest}
    save_json(run_dir / "state.json", state)
    receipt = client.request("session/prompt", request)
    if receipt.get("accepted") is not True:
        raise DshError("DSH 未确认审修提交；使用 collect 查询，不得重复提交")
    step["review"]["status"] = "submitted"
    save_json(run_dir / "state.json", state)


def require_previous(state, stage):
    chain = stage_chain(state)
    if stage in CHAIN_STAGES and stage not in chain:
        raise DshError("Stage " + stage + " is not part of prompt set " + str(state.get("prompt_set") or DEFAULT_PROMPT_SET) +
                       " chain: " + "→".join(chain) + "→step_final")
    for previous in chain:
        if previous >= stage:
            break
        step = state["steps"].get(previous, {})
        if step.get("status") != "completed" or ((review_enabled(state, previous) or step.get("review")) and
                step.get("review", {}).get("status") != "completed"):
            raise DshError(f"Stage {previous} must complete its generation and review before {stage}")


def require_unsubmitted_text(state, stage):
    """One text submission per stage, even after failure or an unknown receipt."""
    if state.get("steps", {}).get(stage):
        raise DshError("本阶段已有提交记录；使用 collect 查询，重做请新建 run")


def load_result(run_dir, item):
    path = run_dir / item["result"]
    if path.suffix == ".txt":
        return path.read_text(encoding="utf-8")
    try:
        return read_json(path)
    except (DshError, OSError, ValueError):
        return path.read_text(encoding="utf-8")


def ensure_effective_production(run_dir, state):
    """Check the saved settings against the adopted writer reply before use."""
    step = state.get("steps", {}).get("step2", {})
    relative = step.get("effective_production")
    if not relative:
        raise DshError("step2 has no adopted production snapshot")
    original = read_json(run_dir / "input.json")["制作参数"]
    mode = run_mode(state)
    rules = state.get("production_rules", "legacy-ten")
    expected = normalized_for_mode(original, mode, rules)
    writer = (load_result(run_dir, step) if step.get("result") else
              (run_dir / step["attempt"] / "adopted.txt").read_text(encoding="utf-8"))
    changes = writer.get("制作参数调整") if isinstance(writer, dict) else None
    if not isinstance(changes, dict):
        # A review draft may omit the field; the run keeps the adjustments already adopted.
        changes = step.get("production_adjustments")
    if isinstance(changes, dict):
        try:
            candidate = effective_for_mode(original, changes, mode, rules)
            if video_settings(candidate) == state.get("video_settings", video_settings(original)):
                expected = candidate
        except (DshError, KeyError, TypeError, ValueError):
            pass
    if read_json(run_dir / relative) != expected:
        raise DshError("Effective production differs from adopted writer adjustments")
    return expected


def wait_and_save(client, run_dir, state, stage, seconds, readonly_legacy=False):
    step = state["steps"][stage]
    attempt = run_dir / step["attempt"]
    deadline = time.monotonic() + seconds
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            print("等待期限已到，DSH 任务可能仍在运行。使用 collect 继续查询，不要重复运行。")
            return
        session_id = step.get("session_id") or state["session_id"]
        reply = client.request("session/wait", {"sessionId": session_id, "afterSeq": step["after_seq"],
                               "timeoutMs": max(1, int(min(15, remaining) * 1000)), "maxMessages": 50}, timeout=25)
        save_json(attempt / "wait.json", reply)
        if reply["reason"] == "timeout":
            print(f"阶段 {stage} 仍在运行……", flush=True)
            continue
        if reply["reason"] == "input-required":
            print("DSH 正等待人工输入或审批。请到 Web 会话处理，再使用 collect。")
            return
        if reply["reason"] != "idle":
            raise DshError("Unknown DSH wait outcome")
        history = get_history(client, session_id, step["after_seq"])
        save_json(attempt / "events.json", history)
        text = latest_text(reply["output"]["records"])
        (attempt / "raw.txt").write_text(text, encoding="utf-8")
        endings = [event for event in history if event["type"] == "turn/end"]
        finish = endings[-1]["data"].get("reason", {}).get("kind") if endings else None
        step["finish_reason"] = finish
        if review_enabled(state, stage) and finish == "completed" and text.strip():
            initial = None
            try:
                initial = strict_json(text)
                if isinstance(initial, dict):
                    save_json(attempt / "result.json", initial)
            except DshError:
                pass
            step["status"] = "completed"
            adopt_text(run_dir, state, stage, text)
            step["initial_issues"] = list(step["issues"])
            save_json(run_dir / "state.json", state)
            submit_review(client, run_dir, state, stage)
            wait_review(client, run_dir, state, stage, max(0, deadline - time.monotonic()))
            return
        try:
            if finish != "completed":
                raise DshError(f"DSH did not complete this turn: {finish}; original output was preserved")
            value, issues = inspect_text(run_dir, state, stage, text)
            # Keep VIP and Lean on the same policy: preserve the one model reply,
            # record machine findings, and let the downstream stage/review decide.
            # Never resubmit the same stage because its JSON or contract was off.
            step["issues"] = list(dict.fromkeys([*issues, *step.get("issues", [])]))
            if value is None:
                result_path = attempt / "result.txt"
                result_path.write_text(text, encoding="utf-8")
                step["result"] = str(result_path.relative_to(run_dir))
                step["status"] = "completed"
            else:
                save_json(attempt / "result.json", value)
                step["result"] = str((attempt / "result.json").relative_to(run_dir))
                step["status"] = "completed"
                if value.get("状态") == "不正常":
                    step["issues"].append("模型返回不正常状态；保留原稿供后续和日志核对")
            if stage == "step0" and step["status"] == "completed":
                step["issues"] = list(dict.fromkeys([*step.get("issues", []),
                                                     *materialize_images(client, run_dir, state, attempt, value, text, save_json,
                                                                         mask_faces=state.get("face_masking", False))]))
            if stage == "step2" and step["status"] == "completed":
                effective = resolve_effective_production(run_dir, state, step, value)
                save_json(attempt / "effective-production.json", effective)
                step["effective_production"] = str((attempt / "effective-production.json").relative_to(run_dir))
                if review_enabled(state, stage) and not text.strip():
                    step["review"] = {"status": "completed", "skipped": True,
                                      "error": "初稿为空，跳过审修；保留原文供下游处理"}
                    step["issues"].append(step["review"]["error"])
            if stage in {"step4", "step5"} and step["status"] == "completed" and isinstance(value, dict):
                document = value.get("详细分镜剧本")
                if isinstance(document, str) and document.strip():
                    (attempt / "director.md").write_text(unescape_text(document), encoding="utf-8")
                if stage == "step5":
                    state["redo_revision"] = int(state.get("redo_revision", 0)) + 1
                    step["revision"] = state["redo_revision"]
            step.pop("error", None)
        except DshError as exc:
            step["status"] = "failed"
            step["error"] = str(exc)
            save_json(run_dir / "state.json", state)
            raise
        save_json(run_dir / "state.json", state)
        print(f"阶段 {stage}: {step['status']}\n原始回复：{attempt / 'raw.txt'}\n结构化结果：{attempt / 'result.json'}")
        print(text)
        return


def wait_review(client, run_dir, state, stage, seconds):
    step = state["steps"][stage]
    review = step["review"]
    attempt = run_dir / review["attempt"]
    deadline = time.monotonic() + seconds
    session_id = review["session_id"]
    while time.monotonic() < deadline:
        remaining = min(deadline - time.monotonic(), 15)
        reply = client.request("session/wait", {"sessionId": session_id, "afterSeq": review["after_seq"],
                               "timeoutMs": max(1, int(remaining * 1000)), "maxMessages": 50}, timeout=25)
        save_json(attempt / "wait.json", reply)
        if reply["reason"] == "timeout":
            continue
        if reply["reason"] == "input-required":
            print("审修正在等待 DSH 人工输入；处理后使用 collect 继续查询。")
            return False
        if reply["reason"] != "idle":
            raise DshError("Unknown DSH review wait outcome")
        history = get_history(client, session_id, review["after_seq"])
        save_json(attempt / "events.json", history)
        try:
            text = latest_text(reply["output"]["records"])
        except DshError:
            text = ""
        (attempt / "raw.txt").write_text(text, encoding="utf-8")
        endings = [event for event in history if event["type"] == "turn/end"]
        review["finish_reason"] = endings[-1]["data"].get("reason", {}).get("kind") if endings else None
        if review["finish_reason"] != "completed" or not text.strip():
            review["error"] = "审修回合未正常完成或没有返回文本，保留初稿"
            review["status"] = "completed"
            save_json(run_dir / "state.json", state)
            print(review["error"])
            return True
        adopt_text(run_dir, state, stage, text)
        review["status"] = "completed"
        save_json(run_dir / "state.json", state)
        print(f"阶段 {stage} 已完成一次审修；采用稿：{run_dir / step['attempt'] / 'adopted.txt'}")
        return True
    print("审修仍在运行；使用 collect 继续查询，不要重新提交。")
    return False

def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default=os.environ.get("DSH_BASE_URL") or DEFAULT_URL)
    parser.add_argument("--cookies", type=Path, default=default_cookie_file())
    commands = parser.add_subparsers(dest="command", required=True)
    login = commands.add_parser("login")
    login.add_argument("--link-file", type=Path, help="Private file containing the login link; never pass tokens on argv")
    commands.add_parser("doctor")
    init = commands.add_parser("init")
    init.add_argument("--case", type=Path, help="Reusable case manifest: cases/<name>/case.json")
    init.add_argument("--input", type=Path)
    init.add_argument("--image", action="append", type=Path)
    init.add_argument("--server-cwd", help="Remote task-specific workspace; local default: runs/<run_id>/workspace")
    init.add_argument("--stage-models", type=Path,
                      help="Per-stage model selection; defaults to the selected prompt set's model schedule")
    init.add_argument("--prompt-set", default=DEFAULT_PROMPT_SET,
                      help="Prompt preset: anchor/vip/v20261201 (CLI default), anchor/lean/v20261201 or enhance/v20261201; easy has a separate runner")
    init.add_argument("--review-stages", default=None,
                      help="Comma-separated stages with one automatic review; default comes from the prompt set chain.json")
    init.add_argument("--provider", help="Override the provider for all three stages")
    init.add_argument("--model", help="Override the model for all three stages")
    init.add_argument("--reasoning-effort", help="Override the reasoning effort for all three stages")
    for command in ["run", "collect", "review", "show"]:
        sub = commands.add_parser(command)
        sub.add_argument("run_id")
        if command != "show":
            sub.add_argument("stage", choices=["step2"] if command == "review" else [*PE_NAMES, "step_final"])
            sub.add_argument("--wait", type=float, default=600)
        if command == "run":
            sub.add_argument("--retry", action="store_true", help="Legacy flag; text stages require a new run for a redo")
            sub.add_argument("--feedback", help="客户重做反馈；step5 必填一次，之后可再次运行更换反馈")
        if command == "review":
            sub.add_argument("--review-model", help="Only this independent review session uses this model")
            sub.add_argument("--review-effort", help="Reasoning level supported by the review model")
            sub.add_argument("--focus", help="A known issue to verify, not a replacement for independent review")
    prepare = commands.add_parser("prepare")
    prepare.add_argument("run_id")
    prepare.add_argument("stage", choices=["step_final"])
    prepare.add_argument("--product-index", type=int, action="append", help="1-based product image index for the on-screen color; repeat for extra primary picks. Other product images are appended automatically as structure references (required)")
    prepare.add_argument("--user-prompt-file", type=Path, default=None, help="Override step_final user prompt; default uses prompts/common")
    prepare.add_argument("--matching-assets", type=Path, help="Optional JSON manifest of supplemental matching images linked to step4 suggestions")
    prepare.add_argument("--reselect", action="store_true", help="Explicitly replace a prepared step_final selection that has not been submitted")
    prepare.add_argument("--model", help="Authoritative YY model id: the only candidate, no fallback. Without it, input.json 视频模型id (if any) is tried first, then the policy chain")
    reconcile = commands.add_parser("reconcile", help="Explicitly bind an already-created video task after console verification; never generate")
    reconcile.add_argument("run_id")
    reconcile.add_argument("stage", choices=["step_final"])
    reconcile.add_argument("--task-id", required=True)
    reconcile.add_argument("--confirm", action="store_true", help="Confirm request time, settings and content were verified in the provider console")
    args = parser.parse_args(argv)
    client = DshWeb(args.url, args.cookies)
    if args.command == "login":
        link = args.link_file.read_text().strip() if args.link_file else getpass.getpass("DSH 登录链接或 token（不回显）：")
        client.login(link)
        print("已认证，登录凭证保存在本机私有文件中。")
        return
    if args.command == "doctor":
        catalog = client.rpc("session/modelCatalog", {})
        health = client.rpc("health", {}, channel="ads-video")
        video_health = client.rpc("video/health", {}, channel="ads-video")
        video_summary = {key: video_health.get(key) for key in
                         ("version", "provider", "credentialConfigured", "model", "tosConfigured", "tosSignerConfigured", "matchingReferences", "preparationReselection", "manualReconciliation", "bodyLimitBytes")}
        print(json.dumps({"url": client.base, "stage_plugin": health, "video_plugin": video_summary,
                          "providers": [{"id": group["id"], "models": [model["id"] for model in group["models"]]} for group in catalog["groups"]]}, ensure_ascii=False, indent=2))
        return
    if args.command == "init":
        if direct_enabled() and video_provider() not in {"yy", "haomao"}:
            raise DshError(
                "direct 后端只支持 YY / 好猫（haomao）视频路线；config/video_stage.json 的 provider 需为 yy 或 haomao，"
                "方舟 Seedance 请使用 DSH 后端"
            )
        matching = []
        if args.case:
            if args.input or args.image:
                raise DshError("Use --case or --input/--image, not both")
            args.input, args.image = load_case(args.case)
            case_file = args.case.resolve(strict=True)
            matching = matching_sources(read_json(case_file), case_file.parent)
        if not args.input or not args.image:
            raise DshError("Provide --case or --input plus at least one --image")
        if args.server_cwd is None and urllib.parse.urlsplit(client.base).hostname not in {"localhost", "127.0.0.1", "::1"}:
            raise DshError("Remote DSH requires a dedicated --server-cwd")
        original = read_json(args.input)
        if not isinstance(original, dict) or not isinstance(original.get("制作参数"), dict):
            raise DshError("Input must contain 制作参数")
        customer_sources(original)
        image_prompt_setting(original)
        if original.get("是否人脸遮盖", "否") not in {"是", "否"}:
            raise DshError("是否人脸遮盖 must be 是 or 否")
        prompt_set = normalize_prompt_set(args.prompt_set)
        prompt_dir = resolve_prompt_set(prompt_set)
        chain = load_chain(prompt_dir, prompt_set)
        if chain["spec"] == "v2":
            require_product_name(original)
        ignored_matching = []
        if chain["spec"] == "v2" and matching:
            # v2 uses one mixed image pool; separate matching references are not read.
            ignored_matching = [row["id"] for row in matching]
            matching = []
        if chain["mode"] == "easy":
            raise DshError("Easy mode has no DSH text stages; use scripts/easy_video.py")
        normalized_for_mode(original["制作参数"], chain["mode"])
        settings = video_settings(original["制作参数"])
        fixed = locked_for_mode(original["制作参数"], chain["mode"])
        images = [image.resolve(strict=True) for image in args.image]
        model_file = args.stage_models or default_model_file(prompt_set)
        schedule = load_stage_models(model_file, args.provider, args.model, args.reasoning_effort)
        policy_file = prompt_dir / "step_final_policy.json"
        prompt_policy = read_json(policy_file) if policy_file.is_file() else {}
        if args.review_stages is None:
            review_stages = list(chain["review"])
        else:
            review_stages = [item.strip() for item in args.review_stages.split(",") if item.strip()]
            if set(review_stages) - {"step2"}:
                raise DshError("--review-stages may contain only step2")
        if set(review_stages) - set(chain["stages"]):
            raise DshError("--review-stages names a stage this prompt set does not run: " +
                           ", ".join(sorted(set(review_stages) - set(chain["stages"]))))
        if not direct_enabled():
            catalog = client.rpc("session/modelCatalog", {})
            require_available_models(catalog, schedule)
            client.rpc("health", {}, channel="ads-video")
        try:
            video_config = read_json(ROOT / "config" / "video_stage.json")
        except (OSError, DshError):
            video_config = {}
        if video_config.get("provider") == "yy":
            require_yy_model_for(settings)
        if video_config.get("provider") != "yy":
            video_health = client.rpc("video/health", {}, channel="ads-video")
            if matching and video_health.get("matchingReferences") is not True:
                raise DshError("DSH plugin lacks matching reference support; install the current plugin before starting this case")
            if chain["mode"] == "anchor":
                require_installed_assets(video_health, selection_of(original), normalize_production(original["制作参数"]))
        run_id = "ads-" + uuid.uuid4().hex[:16]
        run_dir = runs_root() / run_id
        run_dir.mkdir(parents=True, mode=0o700)
        workspace_url = client.base if not direct_enabled() else "http://127.0.0.1/"
        server_cwd = prepare_workspace(run_dir, workspace_url, args.server_cwd)
        (run_dir / "reports").mkdir()
        save_json(run_dir / "input.json", original)
        snapshot_images = []
        product_snapshots = []
        for index, image in enumerate(images, 1):
            destination = run_dir / "inputs" / f"{index:02d}-{image.name}"
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(image, destination)
            snapshot_images.append(str(destination.relative_to(run_dir)))
            product_snapshots.append({"index": index, "file": snapshot_images[-1],
                                      "sha256": hashlib.sha256(destination.read_bytes()).hexdigest()})
        matching_snapshots = []
        for row in matching:
            destination = run_dir / "inputs" / "matching" / (row["id"] + row["file"].suffix.lower())
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(row["file"], destination)
            matching_snapshots.append({"id": row["id"], "说明": row["说明"],
                                       "file": str(destination.relative_to(run_dir)),
                                       "sha256": hashlib.sha256(destination.read_bytes()).hexdigest()})
        # The server is authoritative: persist the returned identity, never replace it later.
        created = ({"sessionId": run_id + "-step0"} if direct_enabled() else
                   client.request("session/create", {"cwd": server_cwd, "sessionId": run_id + "-step0"}))
        state = {"run_id": run_id, "session_id": created["sessionId"],
                 "sessions": {"step0": created["sessionId"]},
                 "selection": selection_of(original) if chain["mode"] == "anchor" else {},
                 "video_profile": video_config.get("video_profile", "seedance-fast-ark"),
                 "url": client.base,
                 "server_cwd": server_cwd, "stage_models": schedule,
                 "video_settings": settings, "locked_production": fixed, "input_sha256": input_fingerprint(original),
                 "face_masking": original.get("是否人脸遮盖", "否") == "是",
                 "workflow_mode": "review-once", "review_stages": review_stages,
                 "production_rules": PRODUCTION_RULES,
                 "prompt_set": prompt_set, "stage_chain": chain, "prompt_policy": prompt_policy,
                 "images": snapshot_images, "product_images": product_snapshots, "steps": {}}
        if matching_snapshots:
            state["matching_images"] = matching_snapshots
        if ignored_matching:
            state["matching_images_ignored"] = ignored_matching
        save_json(run_dir / "state.json", state)
        required_skills = set(SKILLS) if chain["mode"] == "anchor" else {"overseas-ecommerce-writer", "overseas-ecommerce-director"}
        if direct_enabled():
            if prompt_set == "anchor/lean/v20261208":
                required_skills -= {"overseas-ecommerce-writer", "overseas-ecommerce-director"}
            # Direct runs read skills from the repository, not from a DSH installation.
            skills_dir = ROOT / ".agents" / "skills"
            missing = sorted(name for name in required_skills if not (skills_dir / name).is_dir())
            if missing:
                raise DshError("直连后端缺少 skill 目录：" + ", ".join(missing))
            save_json(run_dir / "skills.json", {"source": "repository", "skills": [
                {"name": name, "path": str(skills_dir / name)} for name in sorted(required_skills)
            ]})
        else:
            # Native selectModel also saves the deployment default. This endpoint
            # changes only our task's Session and leaves other Web users unchanged.
            select_stage_model(client, state, "step0")
            skills = client.request("skills/list", {"sessionId": state["session_id"]})
            save_json(run_dir / "skills.json", skills)
            missing = required_skills - {skill["name"] for skill in skills["skills"]}
            if missing:
                raise DshError("DSH did not discover required skills: " + ", ".join(sorted(missing)))
        print(f"run_id: {run_id}\nsession_id: {state['session_id']}\n未执行模型。下一步：run {run_id} step0")
        return
    if not re.fullmatch(r"ads-[a-f0-9]{16}", args.run_id):
        raise DshError("Invalid run_id")
    run_dir = runs_root() / args.run_id
    if not (run_dir / "state.json").is_file():
        raise DshError("Run not found")
    if args.command == "show":
        print(json.dumps(read_json(run_dir / "state.json"), ensure_ascii=False, indent=2))
        return
    with locked(run_dir):
        state = read_json(run_dir / "state.json")
        if state["url"] != client.base:
            raise DshError("This run belongs to a different DSH server")
        ensure_locked_snapshot(state, read_json(run_dir / "input.json"), readonly_legacy=args.command in {"collect", "reconcile"})
        checked_matching_files(run_dir, state)
        if args.command == "prepare":
            require_previous(state, "step_final")
            ensure_effective_production(run_dir, state)
            prompt_file = args.user_prompt_file or COMMON_FINAL_PROMPT
            prepare_video(video_client(client), ROOT, run_dir, state, args.product_index,
                          prompt_file.resolve(strict=True), save_json, args.matching_assets,
                          reselect=args.reselect, model_id=args.model,
                          preferred_model=preferred_video_model(read_json(run_dir / "input.json")))
            return
        if args.command == "reconcile":
            require_previous(state, "step_final")
            reconcile_video(video_client(client), run_dir, state, args.task_id, args.confirm, save_json)
            return
        if not 0 < args.wait <= 86400:
            raise DshError("--wait must be between 0 and 86400 seconds")
        stage = args.stage
        if args.command == "run" and stage == "step5" and getattr(args, "feedback", None):
            state["redo_feedback"] = args.feedback.strip()
        if direct_enabled():
            from direct_stage import SUPPORTED_STAGES, run_direct_review, run_direct_stage
            if args.command == "run" and stage in SUPPORTED_STAGES:
                run_direct_stage(run_dir, state, stage, save_json)
                return
            if args.command == "review" and stage == "step2":
                run_direct_review(run_dir, state, stage, save_json)
                return
            if args.command == "collect" and stage in SUPPORTED_STAGES:
                print("direct 后端没有待收集的会话；审修未完成时重跑 review 即可", flush=True)
                return
        require_previous(state, stage)
        if stage == "step4" and args.command == "run":
            ensure_effective_production(run_dir, state)
        if args.command == "review":
            step = state["steps"].get(stage, {})
            pending = step.get("review") or {}
            if pending.get("status") in {"submitted", "submission-unknown"}:
                if not wait_review(client, run_dir, state, stage, args.wait):
                    raise DshError("审修未在等待时间内完成；稍后重试 collect")
                return
            if step.get("status") != "completed" or step.get("review"):
                raise DshError("只可对已完成且尚未审修的文本阶段审修一次")
            if any(key > stage for key in state["steps"]):
                raise DshError("已有下游阶段，不可单独改写上游采用稿")
            if args.review_model or args.review_effort:
                selected = model_for_stage(state, stage)
                step["review_model_selection"] = {"provider": selected["provider"],
                    "model": args.review_model or selected["model"],
                    "reasoning_effort": args.review_effort}
            if args.focus:
                step["review_focus"] = args.focus
            attempt = run_dir / step["attempt"]
            source = attempt / "raw.txt"
            if not source.is_file():
                raise DshError("本阶段缺少原始回复，无法进行一次审修")
            adopt_text(run_dir, state, stage, source.read_text(encoding="utf-8"))
            step["initial_issues"] = list(step["issues"])
            save_json(run_dir / "state.json", state)
            submit_review(client, run_dir, state, stage)
            wait_review(client, run_dir, state, stage, args.wait)
            return
        if stage == "step_final":
            if args.command == "collect":
                collect_video(video_client(client), run_dir, state, save_json, wait=args.wait, root=ROOT)
            else:
                ensure_effective_production(run_dir, state)
                submit_video(video_client(client), run_dir, state, save_json, root=ROOT)
            return
        if stage == "step5":
            if (state.get("stage_chain") or {}).get("redo") != "step5":
                raise DshError("This prompt set has no step5 redo stage")
            feedback = (args.feedback or state.get("redo_feedback")
                        or read_json(run_dir / "input.json").get("重做反馈"))
            if not isinstance(feedback, str) or not feedback.strip():
                raise DshError("step5 requires a non-empty 重做反馈；用 --feedback 传入")
            state["redo_feedback"] = feedback.strip()
            if state["steps"].get("step4", {}).get("status") != "completed":
                raise DshError("step5 requires a completed step4 director script")
            pending = state["steps"].get("step5") or {}
            if pending.get("status") in {"submitted", "submission-unknown"}:
                raise DshError("上一次 step5 可能仍在运行；先 collect step5，不要重提")
        previous = state["steps"].get(stage)
        if args.command == "collect":
            if previous and previous.get("status") == "completed" and (review_enabled(state, stage) or previous.get("review")):
                review = previous.get("review", {})
                if review.get("status") in {"submitted", "submission-unknown"}:
                    if not wait_review(client, run_dir, state, stage, args.wait):
                        raise DshError("审修未在等待时间内完成；稍后重试 collect")
                elif not review:
                    submit_review(client, run_dir, state, stage)
                    if not wait_review(client, run_dir, state, stage, args.wait):
                        raise DshError("审修未在等待时间内完成；稍后重试 collect")
                else:
                    print(f"阶段 {stage} 的审修已完成，无需再次收集", flush=True)
                return
            if previous and previous.get("status") == "completed":
                # Nothing pending: the stage finished and its chain declares no review.
                print(f"阶段 {stage} 没有待收集的审修", flush=True)
                return
            if not previous or previous["status"] not in {"submitted", "submission-unknown"}:
                raise DshError("There is no pending submission to collect")
            wait_and_save(client, run_dir, state, stage, args.wait, readonly_legacy=True)
            return
        if previous and stage != "step5":
            require_unsubmitted_text(state, stage)
        if stage == "step5" and previous:
            state.setdefault("redo_history", []).append(dict(previous))
        if stage != "step5" and any(key > stage for key in state["steps"]):
            raise DshError("Later stages already exist; initialize a new run for upstream revisions")
        if stage in {"step0", "step1"}:
            checked_product_files(run_dir, state, require_effective=stage == "step1")
        session_id = (previous or {}).get("session_id") or state.get("sessions", {}).get(stage)
        if not session_id:
            created = client.request("session/create", {"cwd": state.get("server_cwd") or str(run_dir / "workspace"),
                                                       "sessionId": state["run_id"] + "-" + stage})
            session_id = created["sessionId"]
        state.setdefault("sessions", {})[stage] = session_id
        save_json(run_dir / "state.json", state)
        server_state = client.request("session/state", {"sessionId": session_id})
        if server_state["running"] or server_state.get("pendingInput") or server_state.get("queue"):
            raise DshError("Session is busy or awaiting input; handle it in DSH Web first")
        selection = select_stage_model(client, state, stage, session_id)
        print(f"阶段 {stage} 使用 {selection['provider']} / {selection['model']}，推理等级 {selection['reasoning_effort']}", flush=True)
        payload = build_stage_payload(run_dir, state, stage)
        prompt = stage_prompt_file(state, stage).read_text(encoding="utf-8")
        installed = client.rpc("stage", {"sessionId": session_id, "stage": stage, "prompt": prompt}, channel="ads-video")
        prompt_hash = hashlib.sha256(prompt.encode()).hexdigest()
        if installed.get("promptSha256") != prompt_hash:
            raise DshError("Server stage-prompt hash mismatch")
        attempt = run_dir / "attempts" / (stage + "-" + uuid.uuid4().hex[:10])
        attempt.mkdir(parents=True)
        (attempt / "system.md").write_text(prompt, encoding="utf-8")
        save_json(attempt / "input.json", payload)
        save_json(attempt / "model.json", selection)
        content = [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}]
        if stage in {"step0", "step1"}:
            if stage == "step1" and len(state.get("effective_images", [])) != len(state["images"]):
                raise DshError("step0 has no complete effective image list")
            images_for_stage = state["images"] if stage == "step0" else state.get("effective_images", state["images"])
            if stage == "step0":
                content[0]["text"] += "\n原始图片编号与文件名：" + json.dumps(
                    [{"index": i, "filename": Path(name).name} for i, name in enumerate(images_for_stage, 1)], ensure_ascii=False)
            content += [client.upload_image(session_id, run_dir / image) for image in images_for_stage]
            matching_for_stage = state.get("matching_images", []) if stage == "step0" else state.get("effective_matching_images", [])
            if len(matching_for_stage) != len(state.get("matching_images", [])):
                raise DshError("step0 has no complete effective matching image list")
            if matching_for_stage:
                # v1 only: v2 keeps one mixed pool and never carries separate matching images.
                content.append({"type": "text", "text": "以下为搭配参考图，不是售卖商品图；顺序：" +
                                json.dumps(matching_input(state), ensure_ascii=False)})
                content += [client.upload_image(session_id, run_dir / row["file"]) for row in matching_for_stage]
        # A durable request id is recorded before sending. Never auto-resubmit on timeout.
        request = {"sessionId": session_id, "requestId": str(uuid.uuid4()), "mode": "queue",
                   "content": content, "clientTimeZone": "Asia/Shanghai"}
        save_json(attempt / "request.json", request)
        state["steps"][stage] = {"status": "submission-unknown", "request_id": request["requestId"],
                                  "after_seq": server_state["cursor"], "prompt_sha256": prompt_hash,
                                  "attempt": str(attempt.relative_to(run_dir)), "model_selection": selection,
                                  "session_id": session_id}
        save_json(run_dir / "state.json", state)
        receipt = client.request("session/prompt", request)
        if receipt.get("accepted") is not True:
            raise DshError("DSH did not acknowledge this submission")
        state["steps"][stage]["status"] = "submitted"
        save_json(run_dir / "state.json", state)
        wait_and_save(client, run_dir, state, stage, args.wait)


if __name__ == "__main__":
    try:
        main()
    except (DshError, OSError, KeyError) as exc:
        print("错误：" + str(exc), file=sys.stderr)
        sys.exit(1)
