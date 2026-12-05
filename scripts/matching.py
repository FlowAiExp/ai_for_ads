"""Matching references retain their identity and purpose across all stages."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from errors import PipelineError as DshError


def matching_sources(spec, case_dir):
    case_dir = case_dir.resolve(strict=True)
    rows = spec.get("matching_images", [])
    if not isinstance(rows, list):
        raise DshError("matching_images must be a list")
    seen = set()
    result = []
    for row in rows:
        if (not isinstance(row, dict) or not {"id", "file"} <= set(row) or set(row) - {"id", "file", "说明"} or
                any(not isinstance(row[k], str) for k in row) or
                not re.fullmatch(r"matching-\d{2}", row["id"]) or row["id"] in seen or not row["file"]):
            raise DshError("Each matching image needs a unique matching-NN id and file; 说明 is optional text")
        file = (case_dir / row["file"]).resolve(strict=True)
        if case_dir not in file.parents or not file.is_file():
            raise DshError("Matching images must be files inside the case directory")
        seen.add(row["id"])
        result.append({**row, "file": file, "说明": row.get("说明", "")})
    return result


def matching_input(state):
    return [{"素材编号": x["id"], "说明": x["说明"]} for x in state.get("matching_images", [])]


def validate_matching_knowledge(rows, ids):
    keys = {"素材编号", "对象", "可见描述", "用途", "局限"}
    if not isinstance(rows, list) or len(rows) != len(ids):
        raise DshError("step1 must describe every matching reference once")
    if any(not isinstance(x, dict) or set(x) != keys or
           any(not isinstance(v, str) for v in x.values()) or
           not x["可见描述"].strip() for x in rows):
        raise DshError("Invalid matching reference description")
    if [x["素材编号"] for x in rows] != ids:
        raise DshError("step1 matching reference IDs differ from the input order")


def used_matching_ids(writer):
    rows = writer.get("本片展示搭配", [])
    if not isinstance(rows, list):
        raise DshError("本片展示搭配 must be a list")
    keys = {"对象", "选择来源", "外观", "使用关系", "初始状态", "变化安排", "参考素材", "保持要求"}
    result = []
    for row in rows:
        if (not isinstance(row, dict) or set(row) != keys or
                any(not isinstance(row[k], str) for k in keys - {"参考素材", "保持要求"}) or
                any(not row[k].strip() for k in ("对象", "外观", "使用关系", "初始状态")) or
                row["选择来源"] not in {"客户指定", "自主选配"}):
            raise DshError("Invalid 本片展示搭配 entry")
        for key in ("参考素材", "保持要求"):
            if not isinstance(row[key], list) or any(not isinstance(v, str) or not v.strip() for v in row[key]):
                raise DshError("Matching references and requirements must be text lists")
        for asset_id in row["参考素材"]:
            if not re.fullmatch(r"matching-\d{2}", asset_id):
                raise DshError("Writer referenced an invalid matching asset ID")
            if asset_id not in result:
                result.append(asset_id)
    return result


def runtime_matching_rows(writer, available_ids):
    """Read usable reference metadata without imposing the offline PE schema."""
    rows = writer.get("本片展示搭配", []) if isinstance(writer, dict) else []
    issues, result = [], []
    if not isinstance(rows, list):
        return [], ["搭配交接不是列表，未采用其中的参考图；完整导演稿仍保留"]
    for number, source in enumerate(rows, 1):
        label = f"搭配交接第{number}项"
        if not isinstance(source, dict):
            issues.append(label + "不是对象，已跳过")
            continue
        row = {}
        for key in ("对象", "使用关系", "初始状态", "变化安排"):
            if key not in source:
                issues.append(label + "缺少" + key + "，未补写该字段")
            value = source.get(key, "")
            if not isinstance(value, str):
                issues.append(label + "的" + key + "不是文本，未采用该字段")
                value = ""
            row[key] = value
        for key in ("参考素材", "保持要求"):
            value = source.get(key, [])
            if isinstance(value, str):
                value = [value] if value.strip() else []
                issues.append(label + "的" + key + "已按一条文本读取")
            if not isinstance(value, list):
                issues.append(label + "的" + key + "无法读取，已跳过")
                value = []
            row[key] = []
            for item in value:
                if not isinstance(item, str) or not item.strip():
                    issues.append(label + "的" + key + "有非文本条目，已跳过")
                    continue
                if key == "参考素材" and item not in available_ids:
                    issues.append(label + "引用了本次未提供的素材 " + item + "，已跳过")
                    continue
                row[key].append(item)
        result.append(row)
    return result, issues


def record_content_issues(run_dir, state, issues):
    if not issues:
        return
    existing = state.setdefault("content_issues", [])
    new = [issue for issue in dict.fromkeys(issues) if issue not in existing]
    if new:
        existing.extend(new)
        report = run_dir / "reports" / "content-issues.log"
        report.parent.mkdir(parents=True, exist_ok=True)
        with report.open("a", encoding="utf-8") as stream:
            stream.write("\n".join(new) + "\n")


def checked_matching_files(run_dir, state):
    """Verify run-owned content and the adopted stage-step0 matching mapping."""
    root = run_dir.resolve(strict=True)
    rows = state.get("matching_images", [])
    effective = state.get("effective_matching_images", [])
    for pool in (rows, effective):
        if (not isinstance(pool, list) or any(not isinstance(row, dict) or
                not isinstance(row.get("id"), str) or not re.fullmatch(r"matching-\d{2}", row["id"]) or
                not isinstance(row.get("说明"), str) for row in pool) or
                len({row["id"] for row in pool}) != len(pool)):
            raise DshError("Invalid matching image identities or descriptions")
    if effective and [x["id"] for x in effective] != [x["id"] for x in rows]:
        raise DshError("Effective matching image identities differ from the input")
    step = state.get("steps", {}).get("step0", {})
    if step.get("attempt"):
        relative = step["attempt"]
        if not isinstance(relative, str) or Path(relative).is_absolute():
            raise DshError("Stage-step0 manifest must be inside its run")
        manifest = (root / relative / "image-manifest.json").resolve()
        if root not in manifest.parents:
            raise DshError("Stage-step0 manifest escapes its run")
        if manifest.is_file():
            canonical = json.loads(manifest.read_text(encoding="utf-8")).get("matching_images", [])
            if canonical != effective:
                raise DshError("Effective matching metadata differs from the stage-step0 manifest")
    originals = {row["id"]: row for row in rows}
    for row in [*rows, *effective]:
        if (not isinstance(row.get("file"), str) or not row["file"] or Path(row["file"]).is_absolute() or
                not isinstance(row.get("sha256"), str) or not re.fullmatch(r"[a-f0-9]{64}", row["sha256"])):
            raise DshError("Matching image must have a relative run-owned file and checksum")
        file = (root / row["file"]).resolve(strict=True)
        if root not in file.parents or not file.is_file() or hashlib.sha256(file.read_bytes()).hexdigest() != row["sha256"]:
            raise DshError("Matching image differs from its run snapshot: " + row["id"])
    for row in effective:
        original = originals[row["id"]]
        if (row["说明"] != original["说明"] or
                ("original" in row and row["original"] != original["file"]) or
                ("original_sha256" in row and row["original_sha256"] != original["sha256"]) or
                ("effective" in row and row["effective"] != row["file"])):
            raise DshError("Effective matching mapping differs from its original: " + row["id"])
    return effective
