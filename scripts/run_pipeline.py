#!/usr/bin/env python3
"""DSH-free ecommerce ads pipeline powered by Google Gemini (step0-step4) + YY (step_final)."""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import sys
import uuid
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
from typing import Any

from errors import PipelineError as DshError
from gemini_client import DEFAULT_LLM_MODEL, DEFAULT_VL_MODEL, GeminiClient, strip_json_fence
from input_stage import checked_product_files, materialize_images
from matching import checked_matching_files, matching_input, matching_sources
from production import (
    PRODUCTION_RULES,
    effective_production,
    enhance_production,
    locked_production,
    normalize_production,
    selection_of,
    video_settings,
)
from skill_loader import load_stage_skills
from video_stage import collect_video, prepare_video, submit_video
import yy_video

ROOT = Path(__file__).resolve().parents[1]
PROMPT_ROOT = ROOT / "prompts"
DEFAULT_PROMPT_SET = "lean_20261201"
COMMON_PROMPT_DIR = PROMPT_ROOT / "common"
COMMON_FINAL_PROMPT = COMMON_PROMPT_DIR / "step_final_视频生成.md"
PE_NAMES = {
    "step0": "step0_客户资料整理.md",
    "step1": "step1_商品理解.md",
    "step2": "step2_编剧.md",
    "step4": "step4_导演.md",
}
CHAIN_FILE = "chain.json"
CHAIN_STAGES = ("step0", "step1", "step2", "step4")
DEFAULT_CHAIN = {"stages": list(CHAIN_STAGES), "review": ["step2"], "mode": "anchor"}
CUSTOMER_SECTIONS = ("图片文字", "商品资料", "创作要求", "客户表达重点", "创作参考", "疑点与冲突")


def runs_root() -> Path:
    env = (os.environ.get("RUNS_DIR") or "").strip()
    return Path(env).expanduser().resolve() if env else ROOT / "runs"


def strict_json(text: str):
    stripped = strip_json_fence(text)

    def pairs(items):
        result = {}
        for key, value in items:
            result[key] = value
        return result

    def invalid(value):
        raise DshError("Non-finite JSON number: " + value)

    try:
        return json.loads(stripped, object_pairs_hook=pairs, parse_constant=invalid)
    except ValueError:
        match = re.search(r"\{[\s\S]*\}", stripped)
        if match:
            try:
                return json.loads(match.group(0), object_pairs_hook=pairs, parse_constant=invalid)
            except ValueError:
                pass
        raise DshError("Invalid JSON response from model") from None


def read_json(path: Path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def save_json(path: Path, value: Any) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


@contextmanager
def run_lock(run_dir: Path):
    lock_file = run_dir / ".lock"
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    with lock_file.open("a+") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def load_chain(path: Path, name: str = "") -> dict:
    file = path / CHAIN_FILE
    data = dict(DEFAULT_CHAIN)
    if file.is_file():
        data = read_json(file)
    stages = data.get("stages") or list(CHAIN_STAGES)
    review = data.get("review", ["step2"])
    mode = data.get("mode", "anchor")
    return {"stages": list(stages), "review": list(review), "mode": mode}


def resolve_prompt_set(name: str) -> Path:
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)*", name):
        raise DshError("Invalid prompt set name")
    aliases = {"vip_20261201": "vip/v20261201", "lean_20261201": "lean/v20261201"}
    name = aliases.get(name, name)
    for base in (PROMPT_ROOT, PROMPT_ROOT / "anchor"):
        candidate = (base / name).resolve()
        if base.resolve() in candidate.parents and candidate.is_dir():
            return candidate
    raise DshError("Unknown prompt set: " + name)


def prompt_dir_for(state: dict) -> Path:
    return resolve_prompt_set(state.get("prompt_set") or DEFAULT_PROMPT_SET)


def stage_chain(state: dict) -> list[str]:
    recorded = state.get("stage_chain")
    if isinstance(recorded, dict) and isinstance(recorded.get("stages"), list) and recorded["stages"]:
        return list(recorded["stages"])
    return list(load_chain(prompt_dir_for(state))["stages"])


def load_case(path: Path):
    path = path.resolve(strict=True)
    spec = read_json(path)
    if not isinstance(spec, dict) or not {"input", "images"} <= set(spec) or not spec["images"]:
        raise DshError("Case must contain input and a nonempty images list")

    def resource(rel: str) -> Path:
        candidate = (path.parent / rel).resolve(strict=True)
        if path.parent not in candidate.parents or not candidate.is_file():
            raise DshError("Case resources must be files inside the case directory")
        return candidate

    return resource(spec["input"]), [resource(item) for item in spec["images"]]


def customer_sources(original: dict) -> dict:
    files = original.get("补充文件", [])
    if files is None:
        files = []
    return {
        "创作要求": str(original.get("创作要求") or ""),
        "搭配要求": str(original.get("搭配要求") or ""),
        "商品详情": str(original.get("商品详情") or ""),
        "补充文件": files,
    }


def image_prompt_setting(original: dict) -> bool:
    value = original.get("补充素材生图提示词", "否")
    if not isinstance(value, str) or value not in {"是", "否"}:
        raise DshError("补充素材生图提示词 must be 是 or 否")
    return value == "是"


def input_fingerprint(original: dict) -> str:
    canonical = json.dumps(original, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def customer_brief(step0_result):
    if isinstance(step0_result, dict) and isinstance(step0_result.get("客户信息整理"), dict):
        return step0_result["客户信息整理"]
    return step0_result


def unescape_text(text: str) -> str:
    if not isinstance(text, str) or "\\" not in text:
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


STEP4_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "详细分镜剧本": {
            "type": "STRING",
            "description": "完整 Markdown 导演分镜稿，必须包含 ### 全片设定 和按镜号连续排列的 ### 镜头01｜起止秒｜镜头作用，每镜恰好三个一级列表项（- 画面： / - 台词： / - 拍摄：）。",
        },
        "创作资产补充建议": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "补充编号": {"type": "STRING"},
                    "类别": {"type": "STRING"},
                    "名称": {"type": "STRING"},
                    "内容要求": {"type": "STRING"},
                    "沿用依据与限制": {"type": "STRING"},
                    "关联镜号": {"type": "ARRAY", "items": {"type": "INTEGER"}},
                },
            },
        },
        "状态": {"type": "STRING"},
        "阻断原因": {"type": "ARRAY", "items": {"type": "STRING"}},
    },
}


def is_valid_step4_director_payload(parsed: Any) -> bool:
    if not isinstance(parsed, dict):
        return False
    script = parsed.get("详细分镜剧本")
    if not isinstance(script, str):
        return False
    cleaned = unescape_text(script).strip()
    if len(cleaned) < 20 or cleaned.startswith("{"):
        return False
    return "### " in cleaned or "镜头" in cleaned


def adopted_document(stage: str, text: str) -> str:
    try:
        value = strict_json(text)
    except DshError:
        return text
    if stage == "step4":
        if isinstance(value, dict) and isinstance(value.get("详细分镜剧本"), str) and value["详细分镜剧本"].strip():
            return value["详细分镜剧本"]
        raise DshError("阶段 step4 输出缺少非空的 详细分镜剧本 字段，无法生成导演分镜稿")
    return json.dumps(value, ensure_ascii=False, indent=2)


def load_result(run_dir: Path, step: dict):
    if step.get("result"):
        path = run_dir / step["result"]
        if path.is_file():
            return read_json(path)
    if step.get("attempt"):
        for fname in ("adopted.txt", "raw.txt", "result.txt"):
            p = run_dir / step["attempt"] / fname
            if p.is_file():
                return p.read_text(encoding="utf-8")
    return None


def resolve_stage_models(model_file: Path, override_model: str | None = None) -> dict[str, dict[str, Any]]:
    base = read_json(model_file)
    vl_env = (os.environ.get("GEMINI_VL_MODEL") or "").strip()
    llm_env = (os.environ.get("GEMINI_LLM_MODEL") or "").strip()
    schedule: dict[str, dict[str, Any]] = {}
    for stage, cfg in base.items():
        model = override_model or str(cfg.get("model") or DEFAULT_LLM_MODEL)
        if not override_model:
            stage_env = (os.environ.get(f"GEMINI_{stage.upper()}_MODEL") or "").strip()
            if stage_env:
                model = stage_env
            elif stage in {"step1", "step2", "step4"} and vl_env:
                model = vl_env
            elif stage in {"step0", "review"} and llm_env:
                model = llm_env
        schedule[stage] = {
            "provider": "google",
            "model": model,
            "reasoning_effort": cfg.get("reasoning_effort", "medium"),
        }
    return schedule


def fallback_models_for(stage: str, primary: str) -> list[str]:
    vl = (os.environ.get("GEMINI_VL_MODEL") or DEFAULT_VL_MODEL).strip()
    llm = (os.environ.get("GEMINI_LLM_MODEL") or DEFAULT_LLM_MODEL).strip()
    if stage in {"step1", "step2", "step4"}:
        pool = [primary, vl, llm, "gemini-3.1-pro-preview", "gemini-3.8-flash", "gemini-2.5-pro", "gemini-2.5-flash"]
    else:
        pool = [primary, llm, vl, "gemini-3.8-flash", "gemini-3.1-pro-preview", "gemini-2.5-flash", "gemini-2.5-pro"]
    seen: list[str] = []
    for item in pool:
        if item and item not in seen:
            seen.append(item)
    return seen


def stage_input(stage: str, original: dict, results: dict, state: dict, matching_refs=None) -> dict:
    rules = state.get("production_rules", PRODUCTION_RULES)
    sources = customer_sources(original) if stage in {"step0", "step1"} else None
    refs = {"搭配参考图": matching_refs} if matching_refs else {}
    if stage == "step0":
        return {**sources, **refs, "制作参数": locked_production(original["制作参数"], rules)}
    if stage == "step1":
        return {**sources, **refs, "客户信息整理": customer_brief(results["step0"])}
    if stage == "step2":
        allowed = ["制作参数", "编剧名字", "剧情构想数量", "主播 skill", "场地 skill", "编剧 skill", "重做反馈"]
        value = {key: original[key] for key in allowed if key in original}
        selection = selection_of(original, rules)
        value["客户指定主播"] = selection["主播"]
        value["客户指定主播基础穿搭"] = selection["穿搭"]
        value["场地名字"] = selection["场地"]
        value["制作参数"] = normalize_production(original["制作参数"], rules)
        value["客户信息整理"] = customer_brief(results["step0"])
        if results.get("step1") is not None:
            value["商品理解"] = results["step1"]
        value.update(refs)
        return value
    value = {
        "制作参数": results.get("有效制作参数", normalize_production(original["制作参数"], rules)),
        "编剧稿": results["step2"],
        "主播 skill": original.get("主播 skill", "ecommerce-hosts"),
        "场地 skill": original.get("场地 skill", "ecommerce-locations"),
        "导演 skill": original.get("导演 skill", "overseas-ecommerce-director"),
        "补充素材生图提示词": "是" if image_prompt_setting(original) else "否",
    }
    selection = selection_of(original, rules)
    value["主播编号"] = selection["主播"]
    value["穿搭编号"] = selection["穿搭"]
    value["场地编号"] = selection["场地"]
    if results.get("step1") is not None:
        value["商品理解"] = results["step1"]
    value.update(refs)
    return value


def build_review_payload(run_dir: Path, state: dict, stage: str) -> dict:
    rules = state.get("production_rules", PRODUCTION_RULES)
    original = read_json(run_dir / "input.json")
    step = state["steps"][stage]
    brief = customer_brief(load_result(run_dir, state["steps"]["step0"]))
    product_step = state["steps"].get("step1")
    product = load_result(run_dir, product_step) if product_step else None
    document = adopted_document(stage, (run_dir / step["attempt"] / "adopted.txt").read_text(encoding="utf-8"))
    payload = {
        "阶段": stage,
        "稿件文本": document,
        "客户要求": (
            {key: brief.get(key, []) for key in ("创作要求", "客户表达重点", "搭配要求", "创作参考")}
            if isinstance(brief, dict)
            else {key: original.get(key, "") for key in ("创作要求", "商品详情", "搭配要求")}
        ),
        "制作参数": normalize_production(original["制作参数"], rules),
        "操作依据": brief.get("商品操作流程", []) if isinstance(brief, dict) else brief,
        "商品理解": product.get("商品", {}) if isinstance(product, dict) else product,
        "机器检查提示": step.get("issues", []),
    }
    return payload


def adopt_stage_text(run_dir: Path, state: dict, stage: str, text: str) -> Any:
    rules = state.get("production_rules", PRODUCTION_RULES)
    step = state["steps"][stage]
    attempt = run_dir / step["attempt"]
    (attempt / "adopted.txt").write_text(text, encoding="utf-8")
    parsed = None
    issues: list[str] = []
    try:
        parsed = strict_json(text)
    except DshError as exc:
        issues.append(str(exc))

    step["issues"] = issues
    if isinstance(parsed, dict):
        path = attempt / "adopted-result.json"
        save_json(path, parsed)
        step["result"] = str(path.relative_to(run_dir))

    if stage == "step2":
        original_prod = read_json(run_dir / "input.json")["制作参数"]
        effective = normalize_production(original_prod, rules)
        if isinstance(parsed, dict) and isinstance(parsed.get("制作参数调整"), dict):
            try:
                candidate = effective_production(original_prod, parsed["制作参数调整"], rules)
                if video_settings(candidate) == state.get("video_settings", video_settings(original_prod)):
                    effective = candidate
            except Exception as exc:
                step["issues"].append("制作参数调整未采用：" + str(exc))
        eff_path = attempt / "effective-production.json"
        save_json(eff_path, effective)
        step["effective_production"] = str(eff_path.relative_to(run_dir))

    if stage == "step4":
        doc = adopted_document(stage, text)
        if doc.strip():
            (attempt / "director.md").write_text(unescape_text(doc), encoding="utf-8")
        else:
            step["issues"].append("导演稿没有可用文本")

    save_json(run_dir / "state.json", state)
    return parsed


def require_previous(state: dict, stage: str) -> None:
    chain = stage_chain(state)
    steps = state.get("steps", {})
    if stage == "step_final":
        required = chain
    else:
        if stage not in chain:
            raise DshError(f"阶段 {stage} 不在当前链路中：{', '.join(chain)}")
        required = chain[: chain.index(stage)]
    for prev in required:
        if (steps.get(prev) or {}).get("status") != "completed":
            raise DshError(f"必须先完成上游阶段 {prev}，才能执行 {stage}")


def run_text_stage(client: GeminiClient, run_dir: Path, state: dict, stage: str) -> None:
    original = read_json(run_dir / "input.json")
    prompt_dir = prompt_dir_for(state)
    pe_path = prompt_dir / PE_NAMES[stage]
    if not pe_path.is_file():
        raise DshError("缺少阶段提示词：" + str(pe_path))
    system_prompt = pe_path.read_text(encoding="utf-8")

    results: dict[str, Any] = {}
    for prev in stage_chain(state):
        if prev == stage:
            break
        results[prev] = load_result(run_dir, state["steps"][prev])
    if stage == "step4":
        step2 = state["steps"].get("step2", {})
        if step2.get("effective_production"):
            results["有效制作参数"] = read_json(run_dir / step2["effective_production"])

    matching_refs = matching_input(state)
    payload = stage_input(stage, original, results, state, matching_refs=matching_refs or None)

    images: list[Path] = []
    if stage == "step0":
        for row in checked_product_files(run_dir, state):
            images.append(run_dir / row["file"])
        for row in checked_matching_files(run_dir, state):
            images.append(run_dir / row["file"])
    elif stage == "step1":
        for row in checked_product_files(run_dir, state, require_effective=True):
            images.append(run_dir / row["file"])
        for row in checked_matching_files(run_dir, state):
            images.append(run_dir / row["file"])

    skill_context = ""
    is_lean = str(state.get("prompt_set") or DEFAULT_PROMPT_SET).startswith("lean")
    if stage in {"step2", "step4"}:
        include_host = (state.get("stage_chain") or {}).get("mode") != "enhance"
        skill_context = load_stage_skills(
            ROOT,
            stage,
            state.get("selection") or {},
            include_host=include_host,
            lean=is_lean,
        )

    user_parts = []
    if skill_context:
        user_parts.append(skill_context)
    if stage == "step4":
        closing = (
            "请严格遵循系统指令第五节「输出要求」，**只输出**包含以下两个键的合法 JSON 对象"
            "（严禁输出 `状态`、`共用设定`、`口播全文与配时`、`分镜导演稿`、`客户要求与配时校核` 等其他顶层键）：\n"
            '1. `"详细分镜剧本"`：完整的精简 Markdown 字符串，以 `### 全片设定` 开头，随后按镜号输出 '
            "`### 镜头01｜0.00–实际结束秒｜镜头作用`，每镜恰好只写 `- 画面：`、`- 台词：`、`- 拍摄：` 三个一级列表项；\n"
            '2. `"创作资产补充建议"`：数组（无补充建议时输出 `[]`）。'
        )
    else:
        closing = "请严格遵循系统指令，直接输出本阶段要求的 JSON 对象。"
    user_parts.append(
        "## 本阶段业务输入（JSON）\n\n```json\n"
        + json.dumps(payload, ensure_ascii=False, indent=2)
        + "\n```\n\n"
        + closing
    )
    user_text = "\n\n".join(user_parts)

    attempt_id = f"{stage}-gemini-{uuid.uuid4().hex[:8]}"
    attempt = run_dir / "attempts" / attempt_id
    attempt.mkdir(parents=True, exist_ok=True)
    (attempt / "system.md").write_text(system_prompt, encoding="utf-8")
    save_json(attempt / "input.json", payload)
    (attempt / "user.txt").write_text(user_text, encoding="utf-8")

    stage_cfg = (state.get("stage_models") or {}).get(stage) or {"model": DEFAULT_VL_MODEL}
    primary_model = stage_cfg["model"]
    candidates = fallback_models_for(stage, primary_model)
    print(f"阶段 {stage} 使用 Google Gemini ({primary_model})，图片数：{len(images)}", flush=True)

    res = client.generate(
        model=primary_model,
        system_instruction=system_prompt,
        user_text=user_text,
        images=images,
        response_json=True,
        response_schema=STEP4_RESPONSE_SCHEMA if stage == "step4" else None,
        temperature=0.3 if stage in {"step0", "step1"} else 0.5,
        max_output_tokens=32768,
        fallback_models=candidates,
    )

    raw_text = res["text"]
    (attempt / "raw.txt").write_text(raw_text, encoding="utf-8")

    # Guardrail for step4: ensure the model returned {"详细分镜剧本": "<### 全片设定 + ### 镜头...>", "创作资产补充建议": []}.
    if stage == "step4":
        try:
            initial_parsed = strict_json(raw_text)
        except DshError:
            initial_parsed = None
        is_blocked = isinstance(initial_parsed, dict) and initial_parsed.get("状态") == "不正常"
        if not is_blocked and not is_valid_step4_director_payload(initial_parsed):
            print("阶段 step4 输出未满足两键 Markdown 导演稿规范，正在自动纠偏重写...", flush=True)
            (attempt / "raw-before-repair.txt").write_text(raw_text, encoding="utf-8")
            repair_prompt = (
                "你上一轮的导演稿输出没有遵守第五节「输出要求」的 JSON 契约（缺少 `详细分镜剧本` Markdown 字符串，"
                "或输出了多余的顶层字段）。\n\n"
                "请把下面这份导演初稿改写为**严格的两键 JSON**：\n"
                '1. `"详细分镜剧本"`：精简清晰的 Markdown 字符串，严格使用 `### 全片设定` 和 '
                "`### 镜头01｜起止秒｜镜头作用` 三级标题，每镜仅保留 `- 画面：`、`- 台词：`、`- 拍摄：` 三个一级列表项；"
                "删去焦段数值、微观纹理、接触阴影、音轨测量状态、客户要求校核表等非画面元数据，保持全部事实、台词原文、动作路径与切点。\n"
                '2. `"创作资产补充建议"`：数组（通常为 `[]`）。\n\n'
                "禁止输出任何其他顶层键、代码围栏或额外说明。\n\n"
                "## 待转换的导演初稿\n\n"
                + raw_text
            )
            repair_res = client.generate(
                model=primary_model,
                system_instruction=system_prompt,
                user_text=repair_prompt,
                response_json=True,
                response_schema=STEP4_RESPONSE_SCHEMA,
                temperature=0.2,
                max_output_tokens=32768,
                fallback_models=candidates,
            )
            raw_text = repair_res["text"]
            (attempt / "raw.txt").write_text(raw_text, encoding="utf-8")
            res = repair_res

    save_json(
        attempt / "model.json",
        {
            "provider": "google",
            "requested_model": primary_model,
            "used_model": res["model"],
            "usage": res["usage"],
            "finish_reason": res["finish_reason"],
        },
    )

    step_record: dict[str, Any] = {
        "status": "completed",
        "attempt": str(attempt.relative_to(run_dir)),
        "model": res["model"],
        "usage": res["usage"],
    }
    state.setdefault("steps", {})[stage] = step_record

    parsed = None
    try:
        parsed = strict_json(raw_text)
        save_json(attempt / "result.json", parsed)
        step_record["result"] = str((attempt / "result.json").relative_to(run_dir))
    except DshError:
        (attempt / "result.txt").write_text(raw_text, encoding="utf-8")

    if isinstance(parsed, dict) and parsed.get("状态") == "不正常":
        step_record["status"] = "blocked"
        save_json(run_dir / "state.json", state)
        reasons = parsed.get("阻断原因") or parsed.get("原因") or ["模型判定状态不正常"]
        raise DshError(f"阶段 {stage} 阻断：{reasons}")

    if stage == "step0":
        materialize_images(None, run_dir, state, attempt, parsed, raw_text, save_json, mask_faces=False)
        save_json(run_dir / "state.json", state)
        print(f"阶段 step0 已完成（模型：{res['model']}）", flush=True)
        return

    if stage == "step1":
        save_json(run_dir / "state.json", state)
        print(f"阶段 step1 已完成（模型：{res['model']}）", flush=True)
        return

    adopt_stage_text(run_dir, state, stage, raw_text)
    print(f"阶段 {stage} 初稿已完成（模型：{res['model']}）", flush=True)

    if stage in (state.get("review_stages") or []):
        run_review_stage(client, run_dir, state, stage)


def run_review_stage(client: GeminiClient, run_dir: Path, state: dict, stage: str) -> None:
    prompt_path = prompt_dir_for(state) / "step3_一次审修.md"
    if not prompt_path.is_file():
        return
    step = state["steps"][stage]
    review_dir = run_dir / step["attempt"] / "review"
    review_dir.mkdir(parents=True, exist_ok=True)
    system_prompt = prompt_path.read_text(encoding="utf-8")
    payload = build_review_payload(run_dir, state, stage)
    save_json(review_dir / "input.json", payload)
    user_text = (
        "## 待审修稿件与核对依据（JSON）\n\n```json\n"
        + json.dumps(payload, ensure_ascii=False, indent=2)
        + "\n```\n\n请按审修指令审核并直接输出修订后的完整 JSON 稿件。"
    )

    rev_cfg = (state.get("stage_models") or {}).get("review") or {"model": DEFAULT_LLM_MODEL}
    primary_model = rev_cfg["model"]
    candidates = fallback_models_for("review", primary_model)
    print(f"阶段 {stage} 正在执行 step3 一次审修（Google Gemini: {primary_model}）", flush=True)

    res = client.generate(
        model=primary_model,
        system_instruction=system_prompt,
        user_text=user_text,
        response_json=True,
        temperature=0.2,
        max_output_tokens=32768,
        fallback_models=candidates,
    )
    reviewed_text = res["text"]
    (review_dir / "raw.txt").write_text(reviewed_text, encoding="utf-8")
    save_json(
        review_dir / "model.json",
        {"provider": "google", "used_model": res["model"], "usage": res["usage"]},
    )
    adopt_stage_text(run_dir, state, stage, reviewed_text)
    step["review"] = {"status": "completed", "model": res["model"], "usage": res["usage"]}
    save_json(run_dir / "state.json", state)
    print(f"阶段 {stage} 已完成一次审修（模型：{res['model']}）", flush=True)


def cmd_doctor(live: bool = False) -> None:
    client = GeminiClient()
    try:
        gemini_info = client.health(live=live)
    finally:
        client.close()
    skills_dir = ROOT / ".agents" / "skills"
    skills = sorted(p.name for p in skills_dir.iterdir() if p.is_dir()) if skills_dir.is_dir() else []
    yy_cfg = yy_video.load_config(ROOT)
    print(
        json.dumps(
            {
                "mode": "gemini-direct (no DSH)",
                "gemini": gemini_info,
                "skills": skills,
                "yy_default_model": yy_cfg.get("default_variant"),
                "tos_bucket": (os.environ.get("TOS_BUCKET") or (yy_cfg.get("tos") or {}).get("bucket")),
                "runs_dir": str(runs_root()),
            },
            ensure_ascii=False,
            indent=2,
        )
    )


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    doc = sub.add_parser("doctor")
    doc.add_argument("--live", action="store_true", help="Send a minimal live probe request to Gemini")

    init = sub.add_parser("init")
    init.add_argument("--case", type=Path)
    init.add_argument("--input", type=Path)
    init.add_argument("--image", action="append", type=Path)
    init.add_argument("--stage-models", type=Path)
    init.add_argument("--prompt-set", default=DEFAULT_PROMPT_SET)
    init.add_argument("--review-stages", default=None)
    init.add_argument("--model", help="Override Gemini model for all text stages")

    for name in ("run", "collect", "review", "show"):
        p = sub.add_parser(name)
        p.add_argument("run_id")
        if name != "show":
            p.add_argument("stage", choices=["step2"] if name == "review" else [*PE_NAMES, "step_final"])
            p.add_argument("--wait", type=float, default=600)

    prep = sub.add_parser("prepare")
    prep.add_argument("run_id")
    prep.add_argument("stage", choices=["step_final"])
    prep.add_argument("--product-index", type=int, action="append")
    prep.add_argument("--user-prompt-file", type=Path, default=None)
    prep.add_argument("--matching-assets", type=Path, default=None)
    prep.add_argument("--reselect", action="store_true")
    prep.add_argument("--model", default=None)

    args = parser.parse_args(argv)

    if args.command == "doctor":
        cmd_doctor(live=args.live)
        return 0

    if args.command == "init":
        matching = []
        if args.case:
            args.input, args.image = load_case(args.case)
            case_file = args.case.resolve(strict=True)
            matching = matching_sources(read_json(case_file), case_file.parent)
        if not args.input or not args.image:
            raise DshError("Provide --case or --input plus at least one --image")

        original = read_json(args.input)
        if not isinstance(original, dict) or not isinstance(original.get("制作参数"), dict):
            raise DshError("Input must contain 制作参数")

        prompt_dir = resolve_prompt_set(args.prompt_set)
        chain = load_chain(prompt_dir, args.prompt_set)
        enhance = chain.get("mode") == "enhance"
        rules = PRODUCTION_RULES
        if enhance:
            locked = enhance_production(original["制作参数"])
            settings = video_settings({**locked, "是否生成音频": "是"})
        else:
            locked = locked_production(original["制作参数"], rules)
            normalize_production(original["制作参数"], rules)
            settings = video_settings(normalize_production(original["制作参数"], rules))

        images = [img.resolve(strict=True) for img in args.image]
        model_file = args.stage_models or ROOT / "config" / (
            "stage_models_lean.json" if "lean" in args.prompt_set else "stage_models.json"
        )
        schedule = resolve_stage_models(model_file, args.model)
        review_stages = (
            list(chain["review"])
            if args.review_stages is None
            else [s.strip() for s in args.review_stages.split(",") if s.strip()]
        )
        policy_file = prompt_dir / "step_final_policy.json"
        prompt_policy = read_json(policy_file) if policy_file.is_file() else {}

        run_id = "ads-" + uuid.uuid4().hex[:16]
        run_dir = runs_root() / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "reports").mkdir(exist_ok=True)
        save_json(run_dir / "input.json", original)

        snapshot_images = []
        product_snapshots = []
        for idx, img in enumerate(images, 1):
            dst = run_dir / "inputs" / f"{idx:02d}-{img.name}"
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(img, dst)
            rel = str(dst.relative_to(run_dir))
            snapshot_images.append(rel)
            product_snapshots.append(
                {"index": idx, "file": rel, "sha256": hashlib.sha256(dst.read_bytes()).hexdigest()}
            )

        matching_snapshots = []
        for row in matching:
            dst = run_dir / "inputs" / "matching" / (row["id"] + row["file"].suffix.lower())
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(row["file"], dst)
            matching_snapshots.append(
                {
                    "id": row["id"],
                    "说明": row["说明"],
                    "file": str(dst.relative_to(run_dir)),
                    "sha256": hashlib.sha256(dst.read_bytes()).hexdigest(),
                }
            )

        state: dict[str, Any] = {
            "run_id": run_id,
            "engine": "gemini-direct",
            "production_rules": rules,
            "selection": selection_of(original, rules),
            "video_profile": "seedance-2.5-yy",
            "stage_models": schedule,
            "video_settings": settings,
            "locked_production": locked,
            "input_sha256": input_fingerprint(original),
            "workflow_mode": "review-once",
            "review_stages": review_stages,
            "prompt_set": args.prompt_set,
            "stage_chain": chain,
            "prompt_policy": prompt_policy,
            "images": snapshot_images,
            "product_images": product_snapshots,
            "steps": {},
        }
        if matching_snapshots:
            state["matching_images"] = matching_snapshots
        save_json(run_dir / "state.json", state)
        print(f"run_id: {run_id}\nengine: gemini-direct\n未执行模型。下一步：run {run_id} step0")
        return 0

    if not re.fullmatch(r"ads-[a-f0-9]{16}", args.run_id):
        raise DshError("Invalid run_id")
    run_dir = runs_root() / args.run_id
    if not (run_dir / "state.json").is_file():
        raise DshError("Run not found: " + args.run_id)

    if args.command == "show":
        print(json.dumps(read_json(run_dir / "state.json"), ensure_ascii=False, indent=2))
        return 0

    with run_lock(run_dir):
        state = read_json(run_dir / "state.json")
        if args.command == "prepare":
            require_previous(state, "step_final")
            prompt_file = args.user_prompt_file or COMMON_FINAL_PROMPT
            prepare_video(
                None,
                ROOT,
                run_dir,
                state,
                args.product_index,
                prompt_file.resolve(strict=True),
                save_json,
                args.matching_assets,
                reselect=args.reselect,
                model_id=args.model,
            )
            return 0
        if args.command == "collect":
            collect_video(None, ROOT, run_dir, state, save_json)
            return 0
        if args.command == "review":
            client = GeminiClient()
            try:
                run_review_stage(client, run_dir, state, args.stage)
            finally:
                client.close()
            return 0
        if args.command == "run":
            require_previous(state, args.stage)
            if args.stage == "step_final":
                submit_video(None, ROOT, run_dir, state, save_json)
                return 0
            client = GeminiClient()
            try:
                run_text_stage(client, run_dir, state, args.stage)
            finally:
                client.close()
            return 0
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except DshError as exc:
        print("错误：" + str(exc), file=sys.stderr)
        sys.exit(1)
