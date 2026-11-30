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
from production import LOCKED_FIELDS, effective_production, locked_production, normalize_production, validate_writer_speech, video_settings
from contracts import validate_stage_output
from video_stage import collect_video, prepare_video, reconcile_video, submit_video
from matching import (matching_sources, matching_input, checked_matching_files,
                      validate_matching_knowledge, used_matching_ids)

ROOT = Path(__file__).resolve().parents[1]
PE_NAMES = {"00": "00_客户资料整理元提示词.md", "01": "01_商品理解元提示词.md", "02": "02_海外电商带货编剧元提示词.md", "03": "03_海外电商带货导演元提示词.md"}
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
    """Keep original fingerprints and all nine raw locked values unchanged."""
    if state.get("input_sha256") is not None and input_fingerprint(original) != state["input_sha256"]:
        raise DshError("Run input differs from the initialized snapshot; initialize a new run")
    fixed = state.get("locked_production")
    if fixed is not None:
        production = original["制作参数"]
        validated = locked_production(collection_production(production) if readonly_legacy else production)
        current = {key: production[key] for key in LOCKED_FIELDS} if readonly_legacy else validated
        if current != fixed or any(type(current[key]) is not type(fixed.get(key)) for key in current):
            raise DshError("Nine locked production settings differ from the initialized run")


def input_fingerprint(original):
    payload = json.dumps(original, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def customer_brief(result):
    brief = result.get("客户信息整理")
    if (not isinstance(brief, dict) or not set(CUSTOMER_SECTIONS) <= set(brief) or
            set(brief) - set(CUSTOMER_SECTIONS) - {"搭配要求", "搭配图片文字", "商品操作流程"}):
        raise DshError("Stage 00 must return complete 客户信息整理")
    for section in brief:
        if not isinstance(brief[section], list):
            raise DshError("Stage 00 section must be a list: " + section)
    for item in brief["图片文字"]:
        if (not isinstance(item, dict) or set(item) != {"index", "文本", "读取置信度"} or
                type(item["index"]) is not int or item["index"] < 1 or
                not isinstance(item["文本"], str) or not item["文本"].strip() or
                item["读取置信度"] not in {"高", "中", "低"}):
            raise DshError("Invalid stage-00 image text entry")
    for section in ("商品资料", "创作要求", "客户表达重点", "疑点与冲突", "搭配要求"):
        for item in brief.get(section, []):
            if (not isinstance(item, dict) or set(item) != {"内容", "来源"} or
                    any(not isinstance(item[key], str) or not item[key].strip() for key in ("内容", "来源"))):
                raise DshError("Invalid stage-00 entry in " + section)
    for number, item in enumerate(brief.get("商品操作流程", []), 1):
        fields = {"步骤序号", "操作对象", "动作与路径", "操作位置", "完成状态", "来源", "资料缺口"}
        legacy_fields = (fields - {"操作位置"}) | {"固定位置"}
        if not isinstance(item, dict) or set(item) not in (fields, legacy_fields):
            raise DshError("Invalid stage-00 商品操作流程 entry")
        location = "操作位置" if "操作位置" in item else "固定位置"
        if (type(item["步骤序号"]) is not int or item["步骤序号"] != number or
                any(not isinstance(item[key], str) for key in ("操作对象", "动作与路径", location, "完成状态", "来源")) or
                any(not item[key].strip() for key in ("操作对象", "动作与路径", "来源")) or
                not isinstance(item["资料缺口"], list) or
                any(not isinstance(gap, str) or not gap.strip() for gap in item["资料缺口"]) or
                (not item["完成状态"].strip() or
                 (location == "固定位置" and not item[location].strip())) and not item["资料缺口"]):
            raise DshError("Invalid stage-00 商品操作流程 entry")
    for item in brief["创作参考"]:
        if (not isinstance(item, dict) or set(item) != {"来源", "原文", "借鉴范围", "固定内容"} or
                any(not isinstance(item[key], str) for key in ("来源", "原文", "借鉴范围")) or
                not item["来源"].strip() or not item["原文"].strip() or
                not isinstance(item["固定内容"], list) or
                any(not isinstance(value, str) or not value.strip() for value in item["固定内容"])):
            raise DshError("Invalid stage-00 creative reference")
    for item in brief.get("搭配图片文字", []):
        if (not isinstance(item, dict) or set(item) != {"素材编号", "文本", "读取置信度"} or
                not isinstance(item["素材编号"], str) or not isinstance(item["文本"], str) or
                not item["文本"].strip() or item["读取置信度"] not in {"高", "中", "低"}):
            raise DshError("Invalid matching image text entry")
    return brief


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
            raise DshError("00 cited a nonexistent matching image")
    for item in brief["图片文字"]:
        if item["index"] > image_count:
            raise DshError("Stage 00 cited a nonexistent product image")
    for section in ("商品资料", "商品操作流程", "创作要求", "客户表达重点", "疑点与冲突", "创作参考", "搭配要求"):
        # Empty optional text fields can be cited to describe missing information,
        # but cannot support product facts, customer requests or references.
        section_sources = allowed | {"创作要求", "商品详情", "搭配要求"} if section == "疑点与冲突" else allowed
        for item in brief.get(section, []):
            if item["来源"] not in section_sources:
                raise DshError("Stage 00 cited an unknown source in " + section + ": " + item["来源"])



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
    lines = ["# 运行导航", "", "run_id: `" + state["run_id"] + "`", "", "DSH session_id: `" + state.get("session_id", "") + "`", "",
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
        lines.append(f"| 04 历史 | {item.get('status', '')} | {attempt_link} | {result_link} |")
    for stage in ("02", "03"):
        item = state.get("steps", {}).get(stage, {})
        if item.get("review"):
            relative = Path(item["attempt"]) / "adopted.txt"
            lines += ["", f"[{stage} 采用稿]({relative.as_posix()}) · 遗留问题：{len(item.get('issues', []))} 项"]
    item = state.get("steps", {}).get("03", {})
    relative = Path(item.get("attempt", ".")) / "director.md"
    if (run_dir / relative).is_file():
        lines += ["", f"[可读导演稿]({relative.as_posix()})"]
    input_step = state.get("steps", {}).get("00", {})
    if input_step.get("status") == "completed":
        relative = Path(input_step["attempt"]) / "image-manifest.json"
        if (run_dir / relative).is_file():
            lines += ["", f"[有效商品图与搭配图清单]({relative.as_posix()})"]
    video_step = state.get("steps", {}).get("04", {})
    if video_step.get("status") == "completed":
        for video in sorted((run_dir / video_step.get("attempt", ".") / "generated").glob("*.mp4")):
            lines += ["", f"[最终视频]({video.relative_to(run_dir).as_posix()})"]
    lines += ["", "attempts/ 保留成功与失败尝试；state.json 指向当前采用的尝试。历史快照中的旧路径保留原始证据，不代表当前源码目录。", ""]
    (run_dir / "README.md").write_text("\n".join(lines), encoding="utf-8")


def load_stage_models(path, provider=None, model=None, reasoning_effort=None):
    schedule = read_json(path)
    expected = set(PE_NAMES) | {"review"}
    if not isinstance(schedule, dict) or set(schedule) != expected:
        raise DshError("Stage-model configuration must contain exactly 00, 01, 02, 03 and review")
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


def select_stage_model(client, state, stage):
    selected = model_for_stage(state, stage)
    expected = {"provider": selected["provider"], "model": selected["model"], "reasoningEffort": selected["reasoning_effort"]}
    reply = client.rpc("model", {"sessionId": state["session_id"], **expected}, channel="ads-video")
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


def validate_output(stage, value, image_prompts_enabled=False, production=None, product=None, writer=None):
    """Validate the literal stage contract, optionally against upstream context."""
    reject_null(value)
    return validate_stage_output(stage, value, image_prompts_enabled, production, product, writer)


def image_prompt_setting(original):
    value = original.get("补充素材生图提示词", "否")
    if not isinstance(value, str) or value not in {"是", "否"}:
        raise DshError("补充素材生图提示词 must be 是 or 否")
    return value == "是"


def stage_input(stage, original, results, matching_refs=None):
    sources = customer_sources(original) if stage in {"00", "01"} else None
    refs = {"搭配参考图": matching_refs} if matching_refs else {}
    if stage == "00":
        return {**sources, **refs, "制作参数": locked_production(original["制作参数"])}
    if stage == "01":
        return {**sources, **refs, "客户信息整理": customer_brief(results["00"])}
    if stage == "02":
        allowed = ["制作参数", "客户指定主播", "客户指定主播基础穿搭", "场地名字", "编剧名字", "剧情构想数量", "主播 skill", "场地 skill", "编剧 skill"]
        value = {key: original[key] for key in allowed if key in original}
        value["制作参数"] = normalize_production(original["制作参数"])
        value["客户信息整理"] = customer_brief(results["00"])
        value["商品理解"] = results["01"]
        value.update(refs)
        return value
    value = {"制作参数": results.get("有效制作参数", original["制作参数"]), "商品理解": results["01"], "编剧稿": results["02"],
             "主播 skill": original.get("主播 skill", "ecommerce-hosts"),
             "场地 skill": original.get("场地 skill", "ecommerce-locations"),
             "导演 skill": original.get("导演 skill", "overseas-ecommerce-director"),
             "补充素材生图提示词": "是" if image_prompt_setting(original) else "否"}
    if results.get("编剧稿问题"):
        value["编剧稿问题"] = results["编剧稿问题"]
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
    return state.get("workflow_mode") == "review-once" and stage in {"02", "03"}


def adopted_document(stage, text):
    try:
        value = strict_json(text)
    except DshError:
        return text
    if stage == "03" and isinstance(value, dict) and isinstance(value.get("详细分镜剧本"), str):
        return value["详细分镜剧本"]
    return json.dumps(value, ensure_ascii=False, indent=2)


def inspect_text(run_dir, state, stage, text):
    issues = []
    try:
        value = strict_json(text)
    except DshError as exc:
        return None, [str(exc)]
    if not isinstance(value, dict):
        return None, ["阶段回复不是 JSON 对象；原文仍会交给下游模型"]
    original = read_json(run_dir / "input.json")
    product = read_json(run_dir / state["steps"]["01"]["result"])
    writer_step = state["steps"].get("02", {})
    writer = read_json(run_dir / writer_step["result"]) if stage == "03" and writer_step.get("result") else None
    production = (read_json(run_dir / writer_step["effective_production"])
                  if stage == "03" and writer_step.get("effective_production") else original["制作参数"])
    try:
        status = validate_output(stage, value, image_prompt_setting(original) if stage == "03" else False,
                                 production, product, writer)
        if status != "completed":
            issues.append("模型返回受限或不正常状态，保留原文与阻断原因")
        if stage == "02" and status == "completed":
            ids = used_matching_ids(value)
            if set(ids) - {x["id"] for x in state.get("matching_images", [])}:
                issues.append("02 引用了不存在的搭配图")
            brief = customer_brief(read_json(run_dir / state["steps"]["00"]["result"]))
            if brief.get("搭配要求") and not value.get("本片展示搭配"):
                issues.append("02 未承接客户搭配要求")
            effective = effective_production(original["制作参数"], value["制作参数调整"])
            if video_settings(effective) != state.get("video_settings", video_settings(original["制作参数"])):
                issues.append("02 修改了锁定的视频设置")
            else:
                validate_writer_speech(effective, value)
    except (DshError, KeyError, TypeError, ValueError) as exc:
        issues.append("机器检查：" + str(exc))
    return value, issues


def adopt_text(run_dir, state, stage, text, extra_issues=()):
    step = state["steps"][stage]
    attempt = run_dir / step["attempt"]
    (attempt / "adopted.txt").write_text(text, encoding="utf-8")
    value, issues = inspect_text(run_dir, state, stage, text)
    step["issues"] = list(dict.fromkeys([*issues, *extra_issues]))
    if value is not None:
        path = attempt / "adopted-result.json"
        save_json(path, value)
        step["result"] = str(path.relative_to(run_dir))
    else:
        step.pop("result", None)
    if stage == "02":
        original = read_json(run_dir / "input.json")["制作参数"]
        effective = normalize_production(original)
        try:
            if value is not None and isinstance(value.get("制作参数调整"), dict):
                candidate = effective_production(original, value["制作参数调整"])
                if video_settings(candidate) != state.get("video_settings", video_settings(original)):
                    raise DshError("制作参数调整改变锁定视频设置")
                effective = candidate
            elif value is not None:
                step["issues"].append("制作参数调整不可用，沿用客户原始制作参数")
        except (DshError, KeyError, TypeError, ValueError) as exc:
            step["issues"].append("制作参数调整未采用：" + str(exc))
        path = attempt / "effective-production.json"
        save_json(path, effective)
        step["effective_production"] = str(path.relative_to(run_dir))
    if stage == "03":
        document = adopted_document(stage, text)
        if document.strip():
            (attempt / "director.md").write_text(document, encoding="utf-8")
        else:
            step["issues"].append("导演稿没有可用文本")
    save_json(run_dir / "state.json", state)


def review_input(run_dir, state, stage):
    original = read_json(run_dir / "input.json")
    step = state["steps"][stage]
    brief = customer_brief(read_json(run_dir / state["steps"]["00"]["result"]))
    product = read_json(run_dir / state["steps"]["01"]["result"])
    document = adopted_document(stage, (run_dir / step["attempt"] / "adopted.txt").read_text(encoding="utf-8"))
    payload = {"阶段": stage, "稿件文本": document,
               "客户要求": {key: original.get(key, "") for key in ("创作要求", "商品详情", "搭配要求")},
               "操作依据": brief.get("商品操作流程", []), "商品理解": product.get("商品", {}),
               "机器检查提示": step.get("issues", [])}
    if step.get("review_focus"):
        payload["已知疑点"] = step["review_focus"]
    parallel = [line.strip() for line in document.splitlines() if
                not line.lstrip().startswith(("- **拍摄", "- **台词")) and
                re.search(r"(?:双手|两手|两只手).{0,160}(?:同时|分别|各自)|(?:同时|分别|各自).{0,160}(?:双手|两手|两只手)", line)]
    if parallel:
        payload["并行操作核对片段"] = parallel[:6]
    if stage == "03":
        upstream = state["steps"]["02"]
        writer = (read_json(run_dir / upstream["result"]) if upstream.get("result") else
                  (run_dir / upstream["attempt"] / "adopted.txt").read_text(encoding="utf-8"))
        payload["上游编剧稿"] = ({key: writer[key] for key in ("剧情设计", "口播字幕与配时") if key in writer}
                           if isinstance(writer, dict) else writer)
        payload["上游遗留问题"] = upstream.get("issues", [])
    return payload


def submit_review(client, run_dir, state, stage):
    step = state["steps"][stage]
    if "review" not in state.get("stage_models", {}):
        raise DshError("该 run 初始化时没有审修模型快照，请新建 run")
    attempt = run_dir / step["attempt"] / "review"
    attempt.mkdir(mode=0o700, exist_ok=True)
    if "review" not in step and (attempt / "request.json").is_file():
        raise DshError("审修目录已有提交记录但状态缺失；先在 DSH 会话核对，不要重复提交")
    prompt_path = ROOT / "prompts/v2/02_03_一次审修.md"
    if not prompt_path.is_file():
        raise DshError("缺少审修提示词：" + str(prompt_path))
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


def apply_replacements(document, replacements):
    if not isinstance(replacements, list):
        raise DshError("审修替换必须是数组")
    spans = []
    seen = set()
    for item in replacements:
        if (not isinstance(item, dict) or set(item) != {"原文", "改为"} or
                not all(isinstance(item[key], str) for key in ("原文", "改为")) or
                not item["原文"] or item["原文"] == item["改为"] or document.count(item["原文"]) != 1):
            raise DshError("审修原文不能唯一定位或替换内容无效")
        pair = (item["原文"], item["改为"])
        if pair in seen:
            continue
        seen.add(pair)
        start = document.index(item["原文"])
        spans.append((start, start + len(item["原文"]), item["改为"]))
    spans.sort()
    if any(left[1] > right[0] for left, right in zip(spans, spans[1:])):
        raise DshError("审修替换范围互相重叠")
    for start, end, replacement in reversed(spans):
        document = document[:start] + replacement + document[end:]
    return document


def check_new_action_windows(before, after):
    """Keep edited scene substeps inside their stated shot, without judging hand technique."""
    heading = re.compile(r"^### 镜头\d+\s*[｜|]\s*(\d+(?:\.\d+)?)\s*[–—−-]\s*(\d+(?:\.\d+)?)秒")
    substep = re.compile(r"^\s*[-*+]\s+\*\*[^\n*｜|]+[｜|](\d+(?:\.\d+)?)\s*[–—−-]\s*(\d+(?:\.\d+)?)秒")
    bounds = None
    for line in after.splitlines():
        title = heading.match(line)
        if title:
            bounds = (float(title[1]), float(title[2]))
        elif line.startswith("### "):
            bounds = None
        item = substep.match(line)
        if bounds and item and (float(item[1]) < bounds[0] - 0.01 or float(item[2]) > bounds[1] + 0.01):
            raise DshError(f"改稿的镜内动作超出镜头时间：{item[1]}–{item[2]}秒；须同步镜头标题")


def require_previous(state, stage):
    for previous in PE_NAMES:
        if previous >= stage:
            break
        step = state["steps"].get(previous, {})
        if step.get("status") != "completed" or ((review_enabled(state, previous) or step.get("review")) and
                step.get("review", {}).get("status") != "completed"):
            raise DshError(f"Stage {previous} must complete its generation and review before {stage}")


def wait_and_save(client, run_dir, state, stage, seconds, readonly_legacy=False):
    step = state["steps"][stage]
    attempt = run_dir / step["attempt"]
    deadline = time.monotonic() + seconds
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            print("等待期限已到，DSH 任务可能仍在运行。使用 collect 继续查询，不要重复运行。")
            return
        reply = client.request("session/wait", {"sessionId": state["session_id"], "afterSeq": step["after_seq"],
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
        history = get_history(client, state["session_id"], step["after_seq"])
        save_json(attempt / "events.json", history)
        text = latest_text(reply["output"]["records"])
        (attempt / "raw.txt").write_text(text, encoding="utf-8")
        endings = [event for event in history if event["type"] == "turn/end"]
        finish = endings[-1]["data"].get("reason", {}).get("kind") if endings else None
        step["finish_reason"] = finish
        if review_enabled(state, stage) and finish == "completed" and text.strip():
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
            value = strict_json(text)
            original_input = read_json(run_dir / "input.json") if (run_dir / "input.json").exists() else None
            if readonly_legacy and original_input is not None and type(original_input.get("补充素材生图提示词")) is bool:
                original_input = deepcopy(original_input)
                original_input["补充素材生图提示词"] = "是" if original_input["补充素材生图提示词"] else "否"
            image_prompts = image_prompt_setting(original_input) if stage == "03" and original_input is not None else False
            production = original_input["制作参数"] if stage == "02" and original_input is not None else None
            product = writer = None
            if stage in {"02", "03"}:
                product_step = state["steps"].get("01", {})
                if product_step.get("result"):
                    product = read_json(run_dir / product_step["result"])
            if stage == "03":
                writer_step = state["steps"].get("02", {})
                if writer_step.get("result"):
                    writer = read_json(run_dir / writer_step["result"])
                if writer_step.get("effective_production"):
                    production = read_json(run_dir / writer_step["effective_production"])
            if readonly_legacy and production is not None:
                production = collection_production(production)
            step["status"] = validate_output(stage, value, image_prompts, production, product, writer)
            if stage == "00":
                original = read_json(run_dir / "input.json")
                brief = customer_brief(value)
                validate_customer_provenance(brief, original, len(state["images"]),
                                             [x["id"] for x in state.get("matching_images", [])])
                if value["状态"] == "正常" and original.get("搭配要求", "").strip() and not brief.get("搭配要求"):
                    raise DshError("00 omitted the customer's matching requirement")
            if stage == "01" and step["status"] == "completed":
                validate_matching_knowledge(value.get("搭配参考", []), [x["id"] for x in state.get("matching_images", [])])
            if stage == "02" and step["status"] == "completed":
                ids = used_matching_ids(value)
                if set(ids) - {x["id"] for x in state.get("matching_images", [])}:
                    raise DshError("02 referenced a nonexistent matching image")
                brief = customer_brief(read_json(run_dir / state["steps"]["00"]["result"]))
                if brief.get("搭配要求") and not value.get("本片展示搭配"):
                    raise DshError("02 omitted the adopted matching arrangement")
            save_json(attempt / "result.json", value)
            step["result"] = str((attempt / "result.json").relative_to(run_dir))
            if stage == "00" and step["status"] == "completed":
                materialize_images(client, run_dir, state, attempt, value, save_json)
            if stage == "02" and step["status"] == "completed":
                original = read_json(run_dir / "input.json")["制作参数"]
                if readonly_legacy:
                    original = collection_production(original)
                effective = effective_production(original, value["制作参数调整"])
                settings = video_settings(effective)
                if state.get("video_settings") and settings != state["video_settings"]:
                    raise DshError("Writer changed locked video settings")
                validate_writer_speech(effective, value)
                relative = attempt / "effective-production.json"
                save_json(relative, effective)
                step["effective_production"] = str(relative.relative_to(run_dir))
            if stage == "03" and step["status"] == "completed":
                (attempt / "director.md").write_text(value["详细分镜剧本"], encoding="utf-8")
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
            return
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
        original = (run_dir / step["attempt"] / "adopted.txt").read_text(encoding="utf-8")
        issues = []
        try:
            if review["finish_reason"] != "completed":
                raise DshError("审修回合未正常完成：" + str(review["finish_reason"]))
            value = strict_json(text)
            if not isinstance(value, dict) or not isinstance(value.get("替换"), list):
                raise DshError("审修回复没有可用的替换数组")
            issues = value.get("遗留问题", [])
            if not isinstance(issues, list) or any(not isinstance(x, str) or not x.strip() for x in issues):
                issues = ["审修遗留问题列表格式不正确，已按可用替换处理"]
            if step.get("review_focus"):
                issues = [*issues, "已知疑点需按采用稿复核：" + step["review_focus"]]
            document = adopted_document(stage, original)
            changed = apply_replacements(document, value["替换"])
            if changed != document:
                if stage == "03":
                    check_new_action_windows(document, changed)
                if stage == "03":
                    try:
                        parsed = strict_json(original)
                    except DshError:
                        parsed = None
                    if isinstance(parsed, dict) and isinstance(parsed.get("详细分镜剧本"), str):
                        parsed["详细分镜剧本"] = changed
                        revised = json.dumps(parsed, ensure_ascii=False, indent=2)
                    else:
                        revised = changed
                else:
                    revised = changed
                # A non-JSON or non-contract result is still useful text; report it, do not retry.
                adopt_text(run_dir, state, stage, revised, issues)
            else:
                adopt_text(run_dir, state, stage, original, issues)
            save_json(attempt / "result.json", value)
        except (DshError, KeyError, TypeError, ValueError) as exc:
            review["error"] = str(exc)
            focus = ["已知疑点需按采用稿复核：" + step["review_focus"]] if step.get("review_focus") else []
            adopt_text(run_dir, state, stage, original, [*issues, *focus, "一次审修未应用：" + str(exc)])
        review["status"] = "completed"
        save_json(run_dir / "state.json", state)
        print(f"阶段 {stage} 已完成一次审修；采用稿：{run_dir / step['attempt'] / 'adopted.txt'}；遗留问题：{len(step['issues'])} 项")
        return
    print("审修仍在运行；使用 collect 继续查询，不要重新提交。")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default=DEFAULT_URL)
    parser.add_argument("--cookies", type=Path, default=ROOT / ".local" / "dsh" / "cookies.txt")
    commands = parser.add_subparsers(dest="command", required=True)
    login = commands.add_parser("login")
    login.add_argument("--link-file", type=Path, help="Private file containing the login link; never pass tokens on argv")
    commands.add_parser("doctor")
    init = commands.add_parser("init")
    init.add_argument("--case", type=Path, help="Reusable case manifest: cases/<name>/case.json")
    init.add_argument("--input", type=Path)
    init.add_argument("--image", action="append", type=Path)
    init.add_argument("--server-cwd", help="Remote task-specific workspace; local default: runs/<run_id>/workspace")
    init.add_argument("--stage-models", type=Path, default=ROOT / "config" / "stage_models.json")
    init.add_argument("--provider", help="Override the provider for all three stages")
    init.add_argument("--model", help="Override the model for all three stages")
    init.add_argument("--reasoning-effort", help="Override the reasoning effort for all three stages")
    for command in ["run", "collect", "review", "show"]:
        sub = commands.add_parser(command)
        sub.add_argument("run_id")
        if command != "show":
            sub.add_argument("stage", choices=["02", "03"] if command == "review" else [*PE_NAMES, "04"])
            sub.add_argument("--wait", type=float, default=600)
        if command == "run":
            sub.add_argument("--retry", action="store_true", help="Explicitly retry a terminal failed/blocked step")
        if command == "review":
            sub.add_argument("--review-model", help="Only this independent review session uses this model")
            sub.add_argument("--review-effort", help="Reasoning level supported by the review model")
            sub.add_argument("--focus", help="A known issue to verify, not a replacement for independent review")
    prepare = commands.add_parser("prepare")
    prepare.add_argument("run_id")
    prepare.add_argument("stage", choices=["04"])
    prepare.add_argument("--product-index", type=int, action="append", help="1-based product image index; repeat for each selected product image (required)")
    prepare.add_argument("--user-prompt-file", type=Path, default=ROOT / "prompts" / "v2" / "04_视频生成用户提示词.md")
    prepare.add_argument("--matching-assets", type=Path, help="Optional JSON manifest of supplemental matching images linked to 03 suggestions")
    prepare.add_argument("--reselect", action="store_true", help="Explicitly replace a prepared 04 selection that has not been submitted")
    reconcile = commands.add_parser("reconcile", help="Explicitly bind an already-created video task after console verification; never generate")
    reconcile.add_argument("run_id")
    reconcile.add_argument("stage", choices=["04"])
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
        normalize_production(original["制作参数"])
        settings = video_settings(original["制作参数"])
        fixed = locked_production(original["制作参数"])
        images = [image.resolve(strict=True) for image in args.image]
        schedule = load_stage_models(args.stage_models, args.provider, args.model, args.reasoning_effort)
        catalog = client.rpc("session/modelCatalog", {})
        require_available_models(catalog, schedule)
        client.rpc("health", {}, channel="ads-video")
        if matching and client.rpc("video/health", {}, channel="ads-video").get("matchingReferences") is not True:
            raise DshError("DSH plugin lacks matching reference support; install the current plugin before starting this case")
        run_id = "ads-" + uuid.uuid4().hex[:16]
        run_dir = ROOT / "runs" / run_id
        run_dir.mkdir(parents=True, mode=0o700)
        server_cwd = prepare_workspace(run_dir, client.base, args.server_cwd)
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
        created = client.request("session/create", {"cwd": server_cwd, "sessionId": run_id})
        state = {"run_id": run_id, "session_id": created["sessionId"], "url": client.base,
                 "server_cwd": server_cwd, "stage_models": schedule,
                 "video_settings": settings, "locked_production": fixed, "input_sha256": input_fingerprint(original),
                 "workflow_mode": "review-once", "images": snapshot_images, "product_images": product_snapshots, "steps": {}}
        if matching_snapshots:
            state["matching_images"] = matching_snapshots
        save_json(run_dir / "state.json", state)
        # Native selectModel also saves the deployment default. This endpoint
        # changes only our task's Session and leaves other Web users unchanged.
        select_stage_model(client, state, "00")
        skills = client.request("skills/list", {"sessionId": state["session_id"]})
        save_json(run_dir / "skills.json", skills)
        missing = set(SKILLS) - {skill["name"] for skill in skills["skills"]}
        if missing:
            raise DshError("DSH did not discover required skills: " + ", ".join(sorted(missing)))
        print(f"run_id: {run_id}\nsession_id: {state['session_id']}\n未执行模型。下一步：run {run_id} 00")
        return
    if not re.fullmatch(r"ads-[a-f0-9]{16}", args.run_id):
        raise DshError("Invalid run_id")
    run_dir = ROOT / "runs" / args.run_id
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
            require_previous(state, "04")
            prepare_video(client, ROOT, run_dir, state, args.product_index,
                          args.user_prompt_file.resolve(strict=True), save_json, args.matching_assets, reselect=args.reselect)
            return
        if args.command == "reconcile":
            require_previous(state, "04")
            reconcile_video(client, run_dir, state, args.task_id, args.confirm, save_json)
            return
        if not 0 < args.wait <= 86400:
            raise DshError("--wait must be between 0 and 86400 seconds")
        stage = args.stage
        require_previous(state, stage)
        if args.command == "review":
            step = state["steps"].get(stage, {})
            pending = step.get("review") or {}
            if pending.get("status") in {"submitted", "submission-unknown"}:
                wait_review(client, run_dir, state, stage, args.wait)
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
        if stage == "04":
            if args.command == "collect":
                collect_video(client, run_dir, state, save_json)
            else:
                submit_video(client, run_dir, state, save_json)
            return
        previous = state["steps"].get(stage)
        if args.command == "collect":
            if previous and previous.get("status") == "completed" and (review_enabled(state, stage) or previous.get("review")):
                review = previous.get("review", {})
                if review.get("status") in {"submitted", "submission-unknown"}:
                    wait_review(client, run_dir, state, stage, args.wait)
                elif not review:
                    submit_review(client, run_dir, state, stage)
                    wait_review(client, run_dir, state, stage, args.wait)
                else:
                    raise DshError("There is no pending review to collect")
                return
            if not previous or previous["status"] not in {"submitted", "submission-unknown"}:
                raise DshError("There is no pending submission to collect")
            wait_and_save(client, run_dir, state, stage, args.wait, readonly_legacy=True)
            return
        if previous:
            if previous["status"] in {"submitted", "submission-unknown"}:
                raise DshError("Submission may still be running; use collect instead")
            if previous["status"] == "completed" or not args.retry:
                raise DshError("This stage already ran; failed/blocked stages require explicit --retry")
        if any(key > stage for key in state["steps"]):
            raise DshError("Later stages already exist; initialize a new run for upstream revisions")
        if stage in {"00", "01"}:
            checked_product_files(run_dir, state, require_effective=stage == "01")
        server_state = client.request("session/state", {"sessionId": state["session_id"]})
        if server_state["running"] or server_state.get("pendingInput") or server_state.get("queue"):
            raise DshError("Session is busy or awaiting input; handle it in DSH Web first")
        selection = select_stage_model(client, state, stage)
        print(f"阶段 {stage} 使用 {selection['provider']} / {selection['model']}，推理等级 {selection['reasoning_effort']}", flush=True)
        original = read_json(run_dir / "input.json")
        results = {key: read_json(run_dir / item["result"]) for key, item in state["steps"].items()
                   if item["status"] == "completed" and item.get("result")}
        if stage == "03":
            writer_step = state["steps"]["02"]
            if "02" not in results and review_enabled(state, "02"):
                results["02"] = (run_dir / writer_step["attempt"] / "adopted.txt").read_text(encoding="utf-8")
            if review_enabled(state, "02"):
                results["编剧稿问题"] = writer_step.get("issues", [])
            effective_path = writer_step.get("effective_production")
            if not effective_path:
                raise DshError("Stage 02 has no effective production snapshot")
            results["有效制作参数"] = read_json(run_dir / effective_path)
            if not review_enabled(state, "02"):
                if normalize_production(results["有效制作参数"]) != effective_production(original["制作参数"], results["02"]["制作参数调整"]):
                    raise DshError("Effective production snapshot differs from the adopted writer adjustments")
            if state.get("locked_production") is not None and locked_production(results["有效制作参数"]) != state["locked_production"]:
                raise DshError("Effective production differs from the initialized locked settings")
        payload = stage_input(stage, original, results, matching_input(state))
        prompt = (ROOT / "prompts" / "v2" / PE_NAMES[stage]).read_text(encoding="utf-8")
        installed = client.rpc("stage", {"sessionId": state["session_id"], "stage": stage, "prompt": prompt}, channel="ads-video")
        prompt_hash = hashlib.sha256(prompt.encode()).hexdigest()
        if installed.get("promptSha256") != prompt_hash:
            raise DshError("Server stage-prompt hash mismatch")
        attempt = run_dir / "attempts" / (stage + "-" + uuid.uuid4().hex[:10])
        attempt.mkdir(parents=True)
        (attempt / "system.md").write_text(prompt, encoding="utf-8")
        save_json(attempt / "input.json", payload)
        save_json(attempt / "model.json", selection)
        content = [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}]
        if stage in {"00", "01"}:
            if stage == "01" and len(state.get("effective_images", [])) != len(state["images"]):
                raise DshError("Stage 00 has no complete effective image list")
            images_for_stage = state["images"] if stage == "00" else state.get("effective_images", state["images"])
            if stage == "00":
                content[0]["text"] += "\n原始图片编号与文件名：" + json.dumps(
                    [{"index": i, "filename": Path(name).name} for i, name in enumerate(images_for_stage, 1)], ensure_ascii=False)
            content += [client.upload_image(state["session_id"], run_dir / image) for image in images_for_stage]
            matching_for_stage = state.get("matching_images", []) if stage == "00" else state.get("effective_matching_images", [])
            if len(matching_for_stage) != len(state.get("matching_images", [])):
                raise DshError("Stage 00 has no complete effective matching image list")
            if matching_for_stage:
                content.append({"type": "text", "text": "以下为搭配参考图，不是售卖商品图；顺序：" +
                                json.dumps(matching_input(state), ensure_ascii=False)})
                content += [client.upload_image(state["session_id"], run_dir / row["file"]) for row in matching_for_stage]
        # A durable request id is recorded before sending. Never auto-resubmit on timeout.
        request = {"sessionId": state["session_id"], "requestId": str(uuid.uuid4()), "mode": "queue",
                   "content": content, "clientTimeZone": "Asia/Shanghai"}
        save_json(attempt / "request.json", request)
        state["steps"][stage] = {"status": "submission-unknown", "request_id": request["requestId"],
                                  "after_seq": server_state["cursor"], "prompt_sha256": prompt_hash,
                                  "attempt": str(attempt.relative_to(run_dir)), "model_selection": selection}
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
