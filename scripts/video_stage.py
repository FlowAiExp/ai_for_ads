"""Client orchestration for the DSH server-managed Seedance stage."""
from __future__ import annotations

import base64
import hashlib
import json
import mimetypes
import os
import re
import shutil
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

from dsh_web import DshError
from production import enhance_production, locked_production, selection_of, video_settings
from matching import checked_matching_files, runtime_matching_rows, record_content_issues
import model_router
from video_models import reference_token, resolve_profile
from input_stage import checked_product_files
import yy_video as yy_route
import haomao_video as haomao_route


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def _video_config(root: Path):
    value = read_json(root / "config" / "video_stage.json")
    provider = value.get("provider")
    if provider not in {"volcengine-ark", "yy", "haomao"} or not value.get("model"):
        raise DshError("Invalid video-stage provider/model configuration")
    env_bucket = (os.environ.get("TOS_BUCKET") or "").strip()
    if env_bucket:
        value = {**value, "tosBucket": env_bucket}
    bucket = value.get("tosBucket")
    if not isinstance(bucket, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]", bucket):
        raise DshError("config/video_stage.json must declare tosBucket")
    return value


def _review_enabled(state, stage):
    if stage != "step2" or state.get("workflow_mode") != "review-once":
        return False
    return "step2" in state.get("review_stages", ["step2"])


def attempt_blocks_new_prepare(previous, redo_revision: int = 0) -> bool:
    """A completed video attempt only blocks a new prepare until a newer redo is adopted."""
    return bool(previous and previous.get("status") == "completed"
                and previous.get("revision", 0) >= redo_revision)


INTERNAL_NOTE_RE = re.compile(r"\s*受限：[^。]*。?")


def strip_internal_notes(text: str) -> str:
    """Drop writer/director notes addressed to humans, not to the video model."""
    return INTERNAL_NOTE_RE.sub("", text)


def _director(run_dir: Path, state: dict) -> str:
    step = state.get("steps", {}).get("step5") or {}
    if step.get("status") != "completed":
        step = state.get("steps", {}).get("step4", {})
    if step.get("status") != "completed":
        raise DshError("step4 must complete before preparing video")
    attempt = run_dir / step["attempt"]
    markdown = attempt / "director.md"
    if markdown.is_file():
        text = markdown.read_text(encoding="utf-8")
        if not text.strip():
            raise DshError("Completed stage step4 has an empty director snapshot")
        return strip_internal_notes(text)
    if step.get("result"):
        path = run_dir / step["result"]
        try:
            result = read_json(path)
            text = result.get("详细分镜剧本") if isinstance(result, dict) else None
            if isinstance(text, str) and text.strip():
                return strip_internal_notes(text)
        except (OSError, ValueError):
            pass
    for name in ("adopted.txt", "raw.txt"):
        path = attempt / name
        if path.is_file() and path.read_text(encoding="utf-8").strip():
            return strip_internal_notes(path.read_text(encoding="utf-8"))
    raise DshError("Completed stage step4 has no readable director text")


def _upload_product(client, run_id, session_id, attempt_id, asset_id, path, source_rel, expected_hash=None):
    """Upload a product, matching or supplemental image via video/upload RPC.

    Distinct from dsh_web.upload_image: that one attaches prompt images to a
    chat session; this one snapshots durable attempt assets on the server."""
    media_type = mimetypes.guess_type(path.name)[0]
    # Use one byte snapshot for both format detection and version verification.
    data = path.read_bytes()
    magic = data[:12]
    if magic.startswith(b"\x89PNG\r\n\x1a\n"):
        media_type = "image/png"
    elif magic.startswith(b"\xff\xd8\xff"):
        media_type = "image/jpeg"
    elif magic[:4] == b"RIFF" and magic[8:12] == b"WEBP":
        media_type = "image/webp"
    if media_type not in {"image/png", "image/jpeg", "image/webp"}:
        raise DshError(f"Unsupported product image type: {path.name}")
    digest = hashlib.sha256(data).hexdigest()
    if not data or expected_hash is not None and digest != expected_hash:
        raise DshError("Image changed before upload or is empty: " + asset_id)
    offset = 0
    while offset < len(data):
        chunk = data[offset:offset + 360 * 1024]
        receipt = client.rpc("video/upload", {
            "runId": run_id, "sessionId": session_id, "attemptId": attempt_id,
            "assetId": asset_id, "mediaType": media_type, "total": len(data),
            "offset": offset, "sha256": digest,
            "data": base64.b64encode(chunk).decode("ascii")
        }, channel="ads-video", timeout=120)
        offset += len(chunk)
        # The server short-circuits immutable re-uploads with the full byte count.
        if receipt.get("complete"):
            if receipt.get("received") != len(data):
                raise DshError(f"DSH product upload receipt disagrees with file size: {asset_id}")
            offset = len(data)
            break
        if receipt.get("received") != offset:
            raise DshError(f"DSH product upload offset mismatch for {asset_id}")
    if not receipt.get("complete"):
        raise DshError(f"DSH did not finalize product upload: {asset_id}")
    return {"asset_id": asset_id, "file_name": path.name, "sha256": digest,
            "bytes": len(data), "media_type": media_type, "source": source_rel}


def required_creative_asset_ids(effective: dict, selection: dict, face_masking: bool = False,
                               allow_empty: bool = False):
    """Skill assets stage step_final will request, in submission order, before availability checks."""
    if allow_empty:
        return []
    host_id = selection.get("主播", "")
    outfit_id = selection.get("穿搭", "")
    location_id = selection.get("场地", "")
    if not isinstance(location_id, str) or not re.fullmatch(r"P\d{3}", location_id):
        raise DshError("step_final requires an installed scene-skill image with a valid P identifier; register a new scene first")
    rows = [("ecommerce-locations", f"{location_id}-room-image", "room", "reference_image")]
    if effective.get("主播是否出镜") != "否" and outfit_id:
        if not host_id:
            raise DshError("Selected outfit needs a host identifier")
        rows.insert(0, ("ecommerce-hosts", f"{host_id}-{outfit_id}-" + ("look-image" if face_masking else "original-image"), "host", "reference_image"))
    if effective["主播是否口播"] == "是":
        if not host_id:
            raise DshError("Spoken video needs a voice identity")
        rows.append(("ecommerce-hosts", f"{host_id}-voice-audio", "voice", "reference_audio"))
    return rows


def selected_creative_assets(host_manifest: dict, location_manifest: dict, effective: dict, selection: dict,
                             face_masking: bool = False, allow_empty: bool = False):
    manifests = {"ecommerce-hosts": host_manifest, "ecommerce-locations": location_manifest}
    assets = [{"skill": skill, "assetId": asset_id, "role": role, "label": label}
              for skill, asset_id, label, role in required_creative_asset_ids(effective, selection, face_masking, allow_empty)]
    for asset in assets:
        if asset["assetId"] not in manifests[asset["skill"]].get("assets", {}):
            raise DshError("Selected skill media is unavailable: " + asset["assetId"])
    for asset in assets:
        if asset["label"] == "host" and host_manifest["assets"][asset["assetId"]].get("kind") not in {"lineart", "masked_photo", "original"}:
            raise DshError("Selected host reference has an unsupported image kind")
    return assets


_INTERNAL_CODE = re.compile(r"(?<![A-Za-z0-9-])[CZP]\d{3}(?![0-9-])")
_INTERNAL_CODE_ATTRIBUTIVE = re.compile(r"(?<![A-Za-z0-9-])[CZP]\d{3}\s*的")


def public_reference_text(text: str) -> str:
    """Keep customer-facing descriptions while removing internal asset identifiers.

    Selection codes (Z001/C002/P001) are standalone tokens in the prose. They are
    removed whatever follows them, because a space or ASCII punctuation after the
    code used to leave the code in the final prompt. Hyphenated asset ids such as
    ``Z001-C002-original-image`` stay intact instead of being cut in half.
    """
    text = _INTERNAL_CODE_ATTRIBUTIVE.sub("", text)
    text = _INTERNAL_CODE.sub("", text)
    text = re.sub(r"穿\s*：", "穿这套：", text)
    text = re.sub(r"(?<=[\u4e00-\u9fff])[ \t]+(?=[：，。；、！？）])", "", text)
    text = re.sub(r"(?<=[\u4e00-\u9fff])[ \t]+(?=[\u4e00-\u9fff])", "", text)
    text = re.sub(r"[ \t]{2,}", " ", text)
    return text.strip()


def compact_paragraphs(text: str) -> str:
    """Keep the prompt compact without deleting content."""
    return re.sub(r"\n{2,}", "\n", text).strip()


def _matching_line(text: str) -> str:
    text = public_reference_text(text)
    if not text:
        text = "参考对象：指定搭配物"
    if text.startswith("参考对象："):
        end = text.find("。")
        head = text[:end] if end >= 0 else text
        tail = text[end:] if end >= 0 else ""
        head = head.replace("（客户指定）", "（客户指定的搭配物，非售卖商品）")
        if "客户指定的搭配物" not in head and "自主选配的搭配物" not in head:
            head += "（客户指定的搭配物，非售卖商品）"
        text = head + tail
    elif "本片用法：" in text:
        text = "参考对象：指定搭配物（客户指定的搭配物，非售卖商品）。" + text
    else:
        text = "参考对象：" + text + "（客户指定的搭配物，非售卖商品）。"
    return text


def _pool_lines(pool: list, references: list, marker) -> list:
    """Keep each product view's purpose visible in the v2 reference list."""
    def marks(rows):
        wanted = {row["index"] for row in rows}
        return "、".join(marker(item) for item in references
                         if item["label"] == "pool" and item.get("index") in wanted)

    def matching_subject(row):
        note = str(row.get("note") or "")
        if "参考对象：" in note:
            note = note.split("参考对象：", 1)[1]
        note = re.sub(r"（[^）]*）", "", note.split("。")[0]).strip(" ，、")
        return note

    lines = []
    products = [row for row in pool if set(row["roles"]) & {"primary", "supplement"}]
    for row in products:
        role = "商品主参考" if "primary" in row["roles"] else "商品补充参考"
        notes = [role]
        # Step1 owns the image's visible side and limits. Step2 notes are only a
        # fallback for older runs, so the final list does not repeat both.
        for value in (row.get("product_note") or row.get("usage"),):
            if isinstance(value, str) and value.strip():
                notes.append(value.strip().rstrip("。； "))
        subject = matching_subject(row) if "matching" in row["roles"] else ""
        if subject:
            notes.append("图里的" + subject + "是本片搭配物")
        lines.append(f"- {marks([row])} ：{'；'.join(notes)}。")
    others = [row for row in pool if "other" in row["roles"]]
    if others:
        lines.append(f"- {marks(others)} ：环境参考，不作为商品或搭配依据。")
    return lines


def render_user_prompt(template: str, creative_assets: list, product_ids: list, matching_assets=(), host_kind=None,
                       matching_details=False, profile=None, node_ids=None, require_room=True, pool=None,
                       fixed_structures=None):
    """Render references in the fixed customer-facing order and wording.

    ``pool`` is the v2 mixed image pool: every image ships once, in pool order,
    and its line states the role step1/step2 gave it.
    """
    creative = [*creative_assets]
    host_assets = [x for x in creative if x["label"] == "host" and x["role"] == "reference_image"]
    room_assets = [x for x in creative if x["label"] == "room" and x["role"] == "reference_image"]
    voice_assets = [x for x in creative if x["label"] == "voice"]
    if pool is None:
        product_assets = [{"assetId": item, "label": "product", "role": "reference_image"} for item in product_ids]
        matching_items = [{"assetId": x["id"], "label": "matching", "role": "reference_image", "说明": x["说明"]}
                          for x in matching_assets]
        ordered = [*host_assets, *product_assets, *room_assets, *matching_items, *voice_assets]
    else:
        pool_items = [{"assetId": f"product-{row['index']:02d}", "label": "pool", "role": "reference_image",
                       "index": row["index"]} for row in pool]
        ordered = [*host_assets, *pool_items, *room_assets, *voice_assets]
    references = []
    image_number = audio_number = 0
    for asset in ordered:
        if asset["role"] == "reference_image":
            image_number += 1
            medium, number = "图片", image_number
        else:
            audio_number += 1
            medium, number = "音频", audio_number
        references.append({"assetId": asset["assetId"], "label": asset["label"], "medium": medium, "number": number,
                           **({"说明": asset["说明"]} if "说明" in asset else {}),
                           **({"index": asset["index"]} if "index" in asset else {})})
    def token(item):
        return reference_token(profile, item, node_ids)

    def marker(item):
        value = token(item)
        return f"@{value}" if value.startswith(("图片", "音频")) else value

    def indices(label, medium):
        return [marker(item) for item in references if item["label"] == label and item["medium"] == medium]
    hosts, rooms, products, voices = (indices(label, medium) for label, medium in
                                      (("host", "图片"), ("room", "图片"), ("product", "图片"), ("voice", "音频")))
    if pool is not None:
        products = [marker(item) for item in references if item["label"] == "pool"]
    if len(hosts) > 1 or not products or len(voices) > 1 or (require_room and not rooms):
        raise DshError("step_final needs product references, with at most one host and one voice reference")
    host_note = "参考图中的线稿笔触只用于识别，不带入成片。" if hosts and host_kind == "lineart" else ""
    host_suffix = ""
    if host_note and "{线稿参考说明}" not in template:
        host_suffix = "；参考图中的线稿笔触只用于识别，不带入成片"
    elif hosts and host_kind == "masked_photo":
        host_suffix = "；遮脸标记不带入成片"
    lines = []
    if hosts:
        lines.append(f"- {hosts[0]} ：主播身份与基础造型参考；仅参考身份、脸型、肤色、发型、体态，服装按导演稿{host_suffix}。")
    if pool is not None:
        lines += _pool_lines(pool, references, marker)
    if rooms:
        lines.append(f"- {'、'.join(rooms)} ：拍摄场地参考；只参考结构、材质、自然光，不带入图中没有的人物或道具。")
    if pool is None and products:
        lines.append(f"- {products[0]} ：商品主参考，本片使用的颜色与外观以此图为准；只参考商品、结构与位置，不带入配色、模特、椅子、背景、文字或尺寸。")
        if len(products) > 1:
            lines.append(f"- {'、'.join(products[1:])} ：商品补充参考，只参考其展示的结构、固定方式与部件位置；颜色以主参考和导演稿为准，不带入图中配色、文字、尺寸数字、模特、椅子或背景。")
    if voices:
        lines.append(f"- {voices[0]} ：主播音色参考；只参考音色、吐字，表演按导演稿执行。")
    for item in references:
        if item["label"] == "matching":
            text = str(item.get("说明", "")).strip()
            if not matching_details:
                match = re.search(r"参考对象：(.+?)。", text)
                if match:
                    label = re.sub(r"（[^）]*）", "", match.group(1)).strip()
                    text = f"参考对象：{label}" if label else "参考对象：指定搭配物"
            line = _matching_line(text)
            if not matching_details:
                if line.endswith("。"):
                    line = line[:-1] + "；只参考其结构与外观，不带入图中其他人物、道具、背景或文字。"
                else:
                    line += "；只参考其结构与外观，不带入图中其他人物、道具、背景或文字。"
            lines.append(f"- {marker(item)} ：{line}")
    if template.count("{参考素材清单}") != 1:
        raise DshError("step_final user prompt template has missing or duplicate placeholders")
    remaining_template = re.sub(r"\{(?:参考素材清单|固定结构清单|主播参考说明|主播图片编号|线稿参考说明|搭配图边界)\}", "", template)
    if re.search(r"\{[^{}]+\}", remaining_template):
        raise DshError("step_final user prompt template has an unknown placeholder")
    optional = ("{主播参考说明}", "{主播图片编号}", "{线稿参考说明}", "{搭配图边界}")
    if any(template.count(field) > 1 for field in optional):
        raise DshError("step_final template has duplicate conditional placeholders")
    if "{主播参考说明}" in template and "{主播图片编号}" in template:
        raise DshError("step_final template must not mix current and legacy host placeholders")
    prompt = template
    if "{主播参考说明}" in template:
        host_text = f"主播参考为{hosts[0]}。" if hosts else "本次不使用主播定妆图。"
        prompt = prompt.replace("{主播参考说明}", host_text)
    elif "{主播图片编号}" in template:
        if not hosts:
            raise DshError("Legacy 主播图片编号 requires an actual host image")
        prompt = prompt.replace("{主播图片编号}", str(next(item["number"] for item in references if item["label"] == "host")))
    prompt = prompt.replace("{线稿参考说明}", host_note)
    prompt = prompt.replace("{搭配图边界}", "- 搭配图：只参考清单指定的对象和特征，不扩大售卖范围。\n" if matching_assets else "")
    struct_lines = []
    for row in fixed_structures or []:
        if not isinstance(row, dict):
            continue
        name = str(row.get("部件") or "").strip()
        if not name:
            continue
        bits = [f"{k}：{str(row.get(k) or '').strip()}" for k in ("位置", "形态", "连接", "可见性")
                if str(row.get(k) or "").strip()]
        struct_lines.append(f"- {name}（" + "；".join(bits) + "）")
    if "{固定结构清单}" in prompt:
        prompt = prompt.replace("{固定结构清单}", "\n".join(struct_lines) or "- 本次商品未提供固定结构信息")
    prompt = prompt.replace("{参考素材清单}", "\n".join(lines))
    return prompt, references


def matching_for_video(run_dir, state, writer, supplemental_file=None):
    """v1 only: resolve the separate matching references a writer adopted."""
    effective = checked_matching_files(run_dir, state)
    if len(effective) != len(state.get("matching_images", [])):
        raise DshError("Stage step0 has no complete effective matching image list")
    by_id = {x["id"]: x for x in effective}
    rows, issues = runtime_matching_rows(writer, by_id)
    record_content_issues(run_dir, state, issues)
    adopted = list(dict.fromkeys(asset_id for row in rows for asset_id in row["参考素材"]))
    matching = [dict(by_id[asset_id]) for asset_id in adopted]
    for row in matching:
        uses = []
        for x in rows:
            if row["id"] not in x["参考素材"] or not x["对象"].strip():
                continue
            details = list(dict.fromkeys(part.strip("；。 ") for part in
                                         (x["使用关系"], x["初始状态"], x["变化安排"]) if part.strip("；。 ")))
            note = f"参考对象：{x['对象'].strip()}。本片用法：{'；'.join(details)}。"
            requirements = list(dict.fromkeys(part.strip() for part in x["保持要求"]))
            if requirements:
                note += "保持要求：" + "；".join(requirements)
                if not note.endswith(("。", "！", "？", ".", "!", "?")):
                    note += "。"
            if note not in uses:
                uses.append(note)
        row["说明"] = (row["说明"].strip() + " " + " ".join(uses)).strip()
    supplemental = []
    if supplemental_file:
        manifest_file = Path(supplemental_file).resolve(strict=True)
        supplemental = read_json(manifest_file)
        try:
            result = read_json(run_dir / state["steps"]["step4"]["result"])
            suggestions = result.get("创作资产补充建议", []) if isinstance(result, dict) else []
        except (DshError, KeyError, ValueError):
            suggestions = []
        suggestions = {x["补充编号"]: x for x in suggestions
                       if isinstance(x, dict) and isinstance(x.get("补充编号"), str)} if isinstance(suggestions, list) else {}
        seen = set()
        seen_suggestions = set()
        if not isinstance(supplemental, list):
            raise DshError("Supplemental matching assets must be a JSON list")
        adopted_supplemental = []
        for row in supplemental:
            if (not isinstance(row, dict) or not {"id", "file", "补充编号"} <= set(row) or
                    set(row) - {"id", "file", "说明", "补充编号"} or
                    any(not isinstance(row[k], str) or not row[k].strip() for k in ("id", "file", "补充编号")) or
                    not isinstance(row.get("说明", ""), str) or
                    not re.fullmatch(r"generated-\d{2}", row["id"]) or row["id"] in seen):
                raise DshError("Supplemental image needs a unique generated-NN id, file and an existing step4 补充编号; 说明 is optional text")
            if row["补充编号"] in seen_suggestions:
                raise DshError("Each B suggestion may provide only one supplemental image")
            seen.add(row["id"])
            seen_suggestions.add(row["补充编号"])
            if Path(row["file"]).is_absolute():
                raise DshError("Supplemental file must be relative to its manifest directory")
            row["file"] = (manifest_file.parent / row["file"]).resolve(strict=True)
            if manifest_file.parent not in row["file"].parents or not row["file"].is_file():
                raise DshError("Supplemental reference must remain inside its manifest directory")
            row["sha256"] = hashlib.sha256(row["file"].read_bytes()).hexdigest()
            if row["补充编号"] not in suggestions:
                record_content_issues(run_dir, state, ["补图 " + row["id"] + " 找不到有效建议 " + row["补充编号"] + "，未采用"])
                continue
            suggestion = suggestions[row["补充编号"]]
            if suggestion.get("类别") == "场地":
                record_content_issues(run_dir, state, ["补图 " + row["id"] + " 标为场地，未采用；场地仍使用选定的 skill 素材"])
                continue
            purpose = [f"{key}：{suggestion[key]}" for key in ("名称", "内容要求", "沿用依据与限制")
                       if isinstance(suggestion.get(key), str) and suggestion[key].strip()]
            row["说明"] = (row.get("说明", "").strip() + f" 对应补充建议 {row['补充编号']}。" + "；".join(purpose)).strip()
            adopted_supplemental.append(row)
        matching += adopted_supplemental
    return matching, adopted


def _stage_result(run_dir: Path, state: dict, stage: str) -> dict:
    step = state.get("steps", {}).get(stage) or {}
    if not step.get("result"):
        return {}
    try:
        value = read_json(run_dir / step["result"])
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _pool_numbers(values, count: int, where: str, issues: list) -> list:
    """Keep the in-range image numbers; record every reference that cannot be used."""
    result = []
    for item in values if isinstance(values, list) else []:
        number = item if type(item) is int else (int(item) if isinstance(item, str) and item.strip().isdigit() else None)
        if number is None or not 1 <= number <= count:
            issues.append(f"{where} 引用了无效图片序号 {item!r}，未采用")
            continue
        if number not in result:
            result.append(number)
    return result


def _v2_matching_note(row: dict) -> str:
    obj = str(row.get("对象", "")).strip() or "指定搭配物"
    source_label = ("自主选配的搭配物，非售卖商品" if row.get("选择来源") == "自主选配"
                    else "客户指定的搭配物，非售卖商品")
    details = list(dict.fromkeys(part.strip("；。 ") for part in
                                 (row.get("使用关系"), row.get("初始状态"), row.get("变化安排"))
                                 if isinstance(part, str) and part.strip("；。 ")))
    note = f"参考对象：{obj}（{source_label}）。" + (f"本片用法：{'；'.join(details)}。" if details else "")
    requirements = list(dict.fromkeys(part.strip() for part in row.get("保持要求") or []
                                      if isinstance(part, str) and part.strip()))
    if requirements:
        note += "保持要求：" + "；".join(requirements) + "。"
    return note


def v2_pool_roles(run_dir: Path, state: dict):
    """Group every image of the v2 mixed pool for step_final; never blocks the run.

    Roles come from step1 (商品参考图/搭配参考/其他) and step2 (主参考图片序号 and
    本片展示搭配.参考素材). Every pool image ships; problems become content issues.
    """
    count = len(state.get("images", []))
    issues: list[str] = []
    brief = _stage_result(run_dir, state, "step0")
    product = _stage_result(run_dir, state, "step1")
    writer = _stage_result(run_dir, state, "step2")
    roles = product.get("图片角色") if isinstance(product.get("图片角色"), dict) else {}
    product_numbers = _pool_numbers(roles.get("商品参考图"), count, "step1 图片角色.商品参考图", issues)
    other_numbers = _pool_numbers(roles.get("其他"), count, "step1 图片角色.其他", issues)
    allowed_matching: set[int] = set()
    for row in roles.get("搭配参考") or []:
        if isinstance(row, dict):
            allowed_matching.update(_pool_numbers(row.get("图片序号"), count, "step1 图片角色.搭配参考", issues))

    settings = writer.get("本片设定") if isinstance(writer.get("本片设定"), dict) else {}
    primary_raw = settings.get("主参考图片序号")
    if type(primary_raw) is int:
        primary_raw = [primary_raw]
    primary = [number for number in _pool_numbers(primary_raw, count, "step2 本片设定.主参考图片序号", issues)
               if number in product_numbers]
    if not primary and count:
        primary = product_numbers[:1] or [1]
        issues.append(f"step2 没有有效主参考图片序号，改用图片 {primary[0]}")

    matching_notes: dict[int, list[str]] = {}
    for row in writer.get("本片展示搭配") or []:
        if not isinstance(row, dict):
            issues.append("step2 本片展示搭配 有一项不是对象，未采用")
            continue
        for number in _pool_numbers(row.get("参考素材"), count, "step2 本片展示搭配.参考素材", issues):
            if number not in allowed_matching:
                issues.append(f"step2 搭配参考素材 {number} 不在 step1 图片角色.搭配参考 里，未采用")
                continue
            note = _v2_matching_note(row)
            notes = matching_notes.setdefault(number, [])
            if note not in notes:
                notes.append(note)

    usage: dict[int, str] = {}
    for row in settings.get("参考图说明") or []:
        if not isinstance(row, dict):
            continue
        parts = [str(row[key]).strip().rstrip("。") for key in ("用途", "限制")
                 if isinstance(row.get(key), str) and row[key].strip()]
        for number in _pool_numbers([row.get("图片序号")], count, "step2 本片设定.参考图说明", issues):
            if parts:
                usage[number] = "。".join(parts) + "。"

    product_notes: dict[int, str] = {}
    product_note_rows = roles.get("商品图说明") or []
    if not isinstance(product_note_rows, list):
        issues.append("step1 图片角色.商品图说明 不是数组，未采用")
        product_note_rows = []
    for row in product_note_rows:
        if not isinstance(row, dict):
            issues.append("step1 图片角色.商品图说明 有一项不是对象，未采用")
            continue
        numbers = _pool_numbers([row.get("图片序号")], count, "step1 图片角色.商品图说明", issues)
        if not numbers:
            continue
        number = numbers[0]
        if number not in product_numbers:
            issues.append(f"商品图说明 {number} 不在 step1 商品参考图里，未采用")
            continue
        parts = [str(row[key]).strip().rstrip("。； ") for key in ("用途", "限制")
                 if isinstance(row.get(key), str) and row[key].strip()]
        if parts:
            product_notes[number] = "；".join(parts)

    visible = {}
    for row in brief.get("图片清单") or []:
        if not isinstance(row, dict):
            continue
        for number in _pool_numbers([row.get("index")], count, "", []):
            visible[number] = str(row.get("可见内容", "")).strip()

    pool = []
    for index in range(1, count + 1):
        row_roles = []
        if index in primary:
            row_roles.append("primary")
        elif index in product_numbers:
            row_roles.append("supplement")
        if index in matching_notes:
            if index in other_numbers:
                issues.append(f"图片 {index} 被 step1 判为其他，未作为搭配参考")
            else:
                row_roles.append("matching")
        if not row_roles:
            row_roles.append("other")
            if index not in other_numbers:
                issues.append(f"图片 {index} 没有被 step1 分类，按其他参考图处理")
        pool.append({"index": index, "roles": row_roles,
                     "note": " ".join(matching_notes.get(index, [])),
                     "visible": visible.get(index, ""),
                     "product_note": product_notes.get(index, ""),
                     "usage": usage.get(index, "")})
    return pool, issues


def _accept_prepared(reply, attempt, step, save_state, recovering=False):
    request = read_json(attempt / "prepare-request.json")
    expected = read_json(attempt / "expected-assets.json")
    allowed = {"prepared", "queued", "running", "succeeded", "failed", "cancelled", "expired", "submission-unknown"} if recovering else {"prepared"}
    if reply.get("status") not in allowed or any(reply.get(key) != request[key] for key in ("runId", "sessionId", "attemptId")):
        raise DshError("DSH preparation identity or status mismatch")
    if reply.get("provider") != step["provider"] or reply.get("model") != step["model"] or reply.get("settings") != step["settings"]:
        raise DshError("DSH video configuration does not match this attempt's snapshot")
    if reply["status"] == "prepared" and reply.get("taskId"):
        raise DshError("Prepared DSH attempt unexpectedly has a generation task")
    order = ([item["assetId"] for item in request["creativeAssets"] if item.get("label") == "host"] +
             request["products"] +
             [item["assetId"] for item in request["creativeAssets"] if item.get("label") == "room"] +
             [x["assetId"] for x in request.get("matching", [])] +
             [item["assetId"] for item in request["creativeAssets"] if item.get("role") != "reference_image"])
    assets = reply.get("assets", [])
    if not isinstance(assets, list) or any(not isinstance(row, dict) for row in assets) or [x.get("assetId") for x in assets] != order:
        raise DshError("DSH media order differs from the numbered user prompt")
    actual = {row["assetId"]: row for row in assets}
    for asset_id, metadata in expected.items():
        row = actual.get(asset_id)
        if not row or row.get("sha256") != metadata["sha256"] or row.get("bytes") != metadata["bytes"]:
            raise DshError("DSH asset snapshot differs from the prepared version: " + asset_id)
    mapping = read_json(attempt / "media-map.json")
    mapping["references"] = [{**row, "sha256": actual[row["assetId"]]["sha256"],
                              "bytes": actual[row["assetId"]]["bytes"], "source": actual[row["assetId"]].get("source")}
                             for row in mapping["references"]]
    save_state(attempt / "media-map.json", mapping)
    save_state(attempt / "prepared.json", reply)
    save_state(attempt / "assets.json", assets)
    step.update(status=reply["status"], server_managed=True)
    if reply.get("taskId"):
        step["task_id"] = reply["taskId"]
    step.pop("error", None)


def _prepare_video_attempt(client, run_dir, state, attempt, products, matching, adopted, manifests, media, save_state):
    step = state["steps"]["step_final"]
    for row in matching:
        if row["id"].startswith("generated-"):
            source = row["file"]
            target = attempt / "supplemental" / (row["id"] + source.suffix.lower())
            target.parent.mkdir(exist_ok=True)
            shutil.copyfile(source, target)
            row["file"] = str(target.relative_to(run_dir))
            if hashlib.sha256(target.read_bytes()).hexdigest() != row["sha256"]:
                raise DshError("Supplemental reference changed while taking its snapshot")
    director_text = public_reference_text(media["director"])
    director_prompt = compact_paragraphs(director_text)
    user_prompt_text = public_reference_text(media["prompt"])
    for filename, text in (("system.md", director_text), ("user-prompt-template.md", media["template"]),
                           ("user-prompt.txt", user_prompt_text)):
        (attempt / filename).write_text(text, encoding="utf-8")
    full_prompt = f"{director_prompt}\n\n{user_prompt_text}"
    (attempt / "prompt.txt").write_text(full_prompt, encoding="utf-8")
    save_state(attempt / "media-map.json", {"references": media["references"], "note": "Image and audio numbering are independent and match Seedance content order"})
    receipts = [_upload_product(client, state["run_id"], state["session_id"], attempt.name, f"product-{row['index']:02d}",
                                run_dir / row["file"], row["file"], expected_hash=row["sha256"]) for row in products]
    matching_receipts = [{**_upload_product(client, state["run_id"], state["session_id"], attempt.name, row["id"],
                                            run_dir / row["file"], row["file"], expected_hash=row["sha256"]), "说明": row["说明"]}
                         for row in matching]
    request = {"runId": state["run_id"], "sessionId": state["session_id"], "attemptId": attempt.name,
               "director": director_prompt, "userPrompt": user_prompt_text, "products": [x["asset_id"] for x in receipts],
               "creativeAssets": step["creative_assets"], "settings": step["settings"]}
    if matching_receipts:
        request["matching"] = [{"assetId": row["asset_id"], "说明": row["说明"]} for row in matching_receipts]
    expected = {row["assetId"]: manifests[row["skill"]]["assets"][row["assetId"]] for row in step["creative_assets"]}
    expected.update({row["asset_id"]: {"sha256": row["sha256"], "bytes": row["bytes"]} for row in [*receipts, *matching_receipts]})
    save_state(attempt / "expected-assets.json", expected)
    save_state(attempt / "matching-selection.json", {"adopted": adopted,
               "unused": [x["id"] for x in state.get("matching_images", []) if x["id"] not in adopted],
               "supplemental": [{"id": x["id"], "补充编号": x["补充编号"], "file": x["file"]} for x in matching if x["id"].startswith("generated-")]})
    save_state(attempt / "uploaded-products.json", receipts)
    save_state(attempt / "uploaded-matching.json", matching_receipts)
    save_state(attempt / "prepare-request.json", request)
    step.update(status="preparation-unknown", server_managed=True)
    save_state(run_dir / "state.json", state)
    reply = client.rpc("video/prepare", request, channel="ads-video", timeout=120)
    _accept_prepared(reply, attempt, step, save_state)


def _yy_reference_paths(root: Path, run_dir: Path, selected_assets: list, products: list,
                        selected: list, matching: list, manifests: dict):
    def creative_item(item):
        row = manifests[item["skill"]]["assets"][item["assetId"]]
        entry = {"path": str(root / ".agents" / "skills" / item["skill"] / row["file"])}
        key = row.get("tos_key")
        if isinstance(key, str) and key:
            entry["tos_key"] = key  # manifest address: verify and sign, do not re-upload
        return entry

    host = [creative_item(x) for x in selected_assets if x["role"] == "reference_image" and x["label"] == "host"]
    room = [creative_item(x) for x in selected_assets if x["role"] == "reference_image" and x["label"] == "room"]
    voice = [creative_item(x) for x in selected_assets if x["role"] == "reference_audio"]
    product_files = [{"path": str(run_dir / products[index - 1]["file"])} for index in selected]
    matching_files = [{"path": str(run_dir / row["file"])} for row in matching]
    return [*host, *product_files, *room, *matching_files], voice


LOCAL_PROVIDERS = ("yy", "haomao")


def _local_route(provider: str):
    """Provider module for the routes ai_for_ads can submit to without the DSH server."""
    if provider == "yy":
        return yy_route
    if provider == "haomao":
        return haomao_route
    raise DshError(f"Unsupported local video provider: {provider}")


def _local_client(provider: str, root: Path):
    route = _local_route(provider)
    config = route.load_config(root)
    key = route._api_key(SimpleNamespace(api_key=None), config)
    if provider == "haomao":
        return route.client_from_config(config, key)
    return route.YYClient(config["base_url"], key)


def _yy_client(root: Path):
    return _local_client("yy", root)


def _client_for(provider: str, root: Path):
    """Keep the YY client hook (`_yy_client`) patchable for existing callers and tests."""
    return _yy_client(root) if provider == "yy" else _local_client(provider, root)


def _prepare_yy_attempt(root: Path, run_dir: Path, state: dict, profile, selected_assets: list,
                        products: list, selected: list, matching: list, prompt: str, director: str,
                        settings: dict, save_state, reselect: bool, model_id: str | None = None,
                        preferred_model: str | None = None):
    previous = state.get("steps", {}).get("step_final")
    if previous:
        if previous.get("provider") == "yy" and previous.get("status") == "prepared":
            yy_dir = run_dir / previous["attempt"] / "yy"
            if any((yy_dir / name).exists() for name in ("task.json", "submission.json", "submit-error.json")):
                previous["status"] = "submission-unknown"
                save_state(run_dir / "state.json", state)
                raise DshError("已有 YY 提交记录，先用 collect 查询原任务，不能重选或重发")
        if attempt_blocks_new_prepare(previous, state.get("redo_revision", 0)):
            raise DshError("Stage step_final is already complete; start a new run to preserve that result")
        if previous.get("status") in {"submitted", "submission-unknown"}:
            raise DshError("Stage step_final submission may still be running; use collect, not reselect")
        if previous.get("status") not in {"prepared", "failed", "cancelled", "expired", "abandoned", "completed"}:
            raise DshError("Stage step_final is active; use collect")
        if previous.get("status") == "prepared" and not reselect:
            raise DshError("Stage step_final is prepared; use prepare step_final --reselect to change it")
        history = state.setdefault("video_history", [])
        if not any(row.get("attempt") == previous.get("attempt") for row in history):
            history.append(dict(previous))
        previous["status"] = "abandoned"
        save_state(run_dir / "state.json", state)

    yy_config = yy_route.load_config(root)
    director_prompt = compact_paragraphs(public_reference_text(director))
    user_prompt = public_reference_text(prompt)
    full_prompt = f"{director_prompt}\n\n{user_prompt}"
    manifests = {
        "ecommerce-hosts": read_json(root / ".agents" / "skills" / "ecommerce-hosts" / "assets.json"),
        "ecommerce-locations": read_json(root / ".agents" / "skills" / "ecommerce-locations" / "assets.json"),
    }
    images, audios = _yy_reference_paths(root, run_dir, selected_assets, products, selected, matching, manifests)
    tos = yy_route._tos_for(SimpleNamespace(inline=False, tos_expires=None), yy_config)
    # The request decides which models can run it; the policy only orders the ones that can.
    request = {"duration": settings["duration"], "ratio": settings["ratio"], "resolution": settings["resolution"],
               "prompt_chars": len(full_prompt), "images": len(images), "audios": len(audios)}
    try:
        selection = model_router.plan(yy_config, explicit_model=model_id, preferred_model=preferred_model,
                                      request=request)
    except model_router.RouterError as exc:
        raise DshError("YY 模型无法满足本次请求：" + str(exc)) from exc
    if not selection["candidates"]:
        raise DshError("没有支持本次请求的 YY 模型（" + json.dumps(request, ensure_ascii=False) + "）：\n"
                       + model_router.describe(selection))
    chosen = selection["candidates"][0]
    spec = yy_route.resolve_model(yy_config, chosen.model_id)
    if model_id:
        model_source = "explicit"
    elif selection["preferred"] and selection["preferred"]["accepted"]:
        model_source = "preferred"
    else:
        model_source = "policy"
    model_settings = spec.settings(settings["duration"], settings["ratio"], settings["resolution"])
    body = yy_route.build_body(spec, full_prompt, settings["duration"], settings["ratio"],
                               settings["resolution"], images=images, audios=audios, tos=tos)
    attempt = run_dir / "attempts" / ("step_final-yy-" + uuid.uuid4().hex[:12])
    attempt.mkdir(parents=True, mode=0o700)
    prepared = yy_route.prepare_attempt(root, state["run_id"], attempt.name, spec, full_prompt, body)
    (attempt / "prompt.txt").write_text(full_prompt, encoding="utf-8")
    save_state(attempt / "prepare-request.json", {
        "provider": "yy", "model": spec.model_id, "model_key": spec.key,
        "settings": model_settings, "images": len(images), "audios": len(audios),
        "transport": "tos", "request_hash": prepared["request_hash"],
        "model_plan": [item.model_id for item in selection["candidates"]],
    })
    step = {"status": "prepared", "attempt": str(attempt.relative_to(run_dir)), "server_managed": False,
            "settings": model_settings, "creative_assets": selected_assets, "product_indices": selected,
            "provider": "yy", "model": spec.model_id, "model_key": spec.key,
            "revision": state.get("redo_revision", 0),
            "model_source": model_source,
            "preferred_model": preferred_model or None,
            "model_plan": [{"model_id": item.model_id, "family": item.family, "price_yuan": item.price_yuan}
                           for item in selection["candidates"]],
            "model_rejected": selection["rejected"],
            "video_profile": profile.name, "request_hash": prepared["request_hash"]}
    state.setdefault("steps", {})["step_final"] = step
    save_state(run_dir / "state.json", state)
    print(f"step_final 已准备（YY）：{attempt}\n{len(full_prompt)} 字符，{len(images)} 图 + {len(audios)} 音频，TOS；尚未提交。\n确认后运行：run {state['run_id']} step_final")


def _prepare_haomao_attempt(root: Path, run_dir: Path, state: dict, profile, selected_assets: list,
                             products: list, selected: list, matching: list, prompt: str, director: str,
                             settings: dict, save_state, reselect: bool, model_id: str | None = None,
                             preferred_model: str | None = None):
    """Prepare a Haomao (volc route) attempt: TOS references + content[] body, no generation call."""
    previous = state.get("steps", {}).get("step_final")
    if previous:
        if previous.get("provider") == "haomao" and previous.get("status") == "prepared":
            probe = run_dir / previous["attempt"] / "haomao"
            if any((probe / name).exists() for name in ("task.json", "submission.json", "submit-error.json")):
                previous["status"] = "submission-unknown"
                save_state(run_dir / "state.json", state)
                raise DshError("已有好猫提交记录，先用 collect 查询原任务，不能重选或重发")
        if attempt_blocks_new_prepare(previous, state.get("redo_revision", 0)):
            raise DshError("Stage step_final is already complete; start a new run to preserve that result")
        if previous.get("status") in {"submitted", "submission-unknown"}:
            raise DshError("Stage step_final submission may still be running; use collect, not reselect")
        if previous.get("status") not in {"prepared", "failed", "cancelled", "expired", "abandoned", "completed"}:
            raise DshError("Stage step_final is active; use collect")
        if previous.get("status") == "prepared" and not reselect:
            raise DshError("Stage step_final is prepared; use prepare step_final --reselect to change it")
        history = state.setdefault("video_history", [])
        if not any(row.get("attempt") == previous.get("attempt") for row in history):
            history.append(dict(previous))
        previous["status"] = "abandoned"
        save_state(run_dir / "state.json", state)

    hm_config = haomao_route.load_config(root)
    director_prompt = compact_paragraphs(public_reference_text(director))
    user_prompt = public_reference_text(prompt)
    full_prompt = f"{director_prompt}\n\n{user_prompt}"
    manifests = {
        "ecommerce-hosts": read_json(root / ".agents" / "skills" / "ecommerce-hosts" / "assets.json"),
        "ecommerce-locations": read_json(root / ".agents" / "skills" / "ecommerce-locations" / "assets.json"),
    }
    images, audios = _yy_reference_paths(root, run_dir, selected_assets, products, selected, matching, manifests)
    tos = haomao_route._tos_for(SimpleNamespace(inline=False, tos_expires=None), hm_config)
    spec = haomao_route.resolve_model(hm_config, model_id or preferred_model or hm_config.get("default_model"))
    model_settings = spec.settings(settings["duration"], settings["ratio"], settings["resolution"])
    body = haomao_route.build_body(spec, full_prompt, settings["duration"], settings["ratio"],
                                   settings["resolution"], images=images, audios=audios, tos=tos,
                                   generate_audio=bool(settings.get("generate_audio", True)))
    attempt = run_dir / "attempts" / ("step_final-haomao-" + uuid.uuid4().hex[:12])
    attempt.mkdir(parents=True, mode=0o700)
    prepared = haomao_route.prepare_attempt(root, state["run_id"], attempt.name, spec, full_prompt, body)
    (attempt / "prompt.txt").write_text(full_prompt, encoding="utf-8")
    save_state(attempt / "prepare-request.json", {
        "provider": "haomao", "model": spec.model_id, "model_key": spec.key,
        "settings": model_settings, "images": len(images), "audios": len(audios),
        "transport": "tos", "request_hash": prepared["request_hash"],
    })
    step = {"status": "prepared", "attempt": str(attempt.relative_to(run_dir)), "server_managed": False,
            "settings": model_settings, "creative_assets": selected_assets, "product_indices": selected,
            "provider": "haomao", "model": spec.model_id, "model_key": spec.key,
            "revision": state.get("redo_revision", 0),
            "model_source": "explicit" if model_id else "config",
            "preferred_model": preferred_model or None,
            "video_profile": profile.name, "request_hash": prepared["request_hash"]}
    state.setdefault("steps", {})["step_final"] = step
    save_state(run_dir / "state.json", state)
    print(f"step_final 已准备（好猫）：{attempt}\n{len(full_prompt)} 字符，{len(images)} 图 + {len(audios)} 音频，"
          f"{spec.model_id} {model_settings['resolution']}；尚未提交。\n确认后运行：run {state['run_id']} step_final")


def prepare_video(client, root: Path, run_dir: Path, state: dict, product_indices, prompt_file, save_state, matching_assets_file=None, reselect=False, model_id=None, preferred_model=None):
    """Upload client-owned products and snapshot installed skill assets; no generation call.

    ``model_id`` is authoritative (one candidate, no fallback); ``preferred_model``
    is the customer's 视频模型id and only moves to the front of the policy chain.
    """
    source = read_json(run_dir / "input.json")
    for field, default in (("主播 skill", "ecommerce-hosts"), ("场地 skill", "ecommerce-locations")):
        value = source.get(field, default)
        if not isinstance(value, str) or value.strip() not in {"", default}:
            raise DshError("Stage step_final currently supports media from ecommerce-hosts and ecommerce-locations only")
    original = source["制作参数"]
    effective_path = state.get("steps", {}).get("step2", {}).get("effective_production")
    if not effective_path:
        raise DshError("Stage step2 has no effective production snapshot")
    effective = read_json(run_dir / effective_path)
    settings = video_settings(effective)
    enhance = (state.get("stage_chain") or {}).get("mode") == "enhance"
    locked_values = (enhance_production if enhance else
                     lambda value: locked_production(value, state.get("production_rules", "legacy-ten")))
    locked = locked_values(original)
    if state.get("locked_production") is not None and locked_values(effective) != state["locked_production"]:
        raise DshError("Effective production differs from the initialized locked settings")
    if locked_values(effective) != locked:
        raise DshError("Run video settings differ from the customer-chosen lock values")
    previous = state.get("steps", {}).get("step_final")
    if previous:
        if attempt_blocks_new_prepare(previous, state.get("redo_revision", 0)):
            raise DshError("Stage step_final is already complete; start a new run to preserve that result")
        if previous.get("status") in {"prepared", "preparation-unknown"}:
            if not reselect:
                raise DshError("Stage step_final is prepared; use prepare step_final --reselect to change unsubmitted references")
            if previous.get("task_id"):
                raise DshError("Cannot reselect a submitted video attempt; use collect")
            if not previous.get("server_managed") and previous.get("provider") not in LOCAL_PROVIDERS:
                raise DshError("Cannot reselect an unmanaged video attempt; use collect")
        elif previous.get("status") not in {"failed", "cancelled", "expired", "abandoned", "completed"}:
            raise DshError("Stage step_final may be active or its submission is unknown; use collect, not reselect")
    config = _video_config(root)
    profile = resolve_profile(root, {**config, "video_profile": state.get("video_profile") or config.get("video_profile")})
    route_provider = config.get("provider") if config.get("provider") in LOCAL_PROVIDERS else profile.provider
    is_yy = route_provider == "yy"
    is_local = route_provider in LOCAL_PROVIDERS
    health = {} if is_local else client.rpc("video/health", {}, channel="ads-video")
    if not is_local and profile.provider == "volcengine-ark" and health.get("tosBucket") != config["tosBucket"]:
        raise DshError("DSH TOS bucket differs from config/video_stage.json; fix the configuration drift before preparing")
    v2 = (state.get("stage_chain") or {}).get("spec") == "v2"
    pool = None
    if len(state.get("effective_images", [])) != len(state["images"]):
        raise DshError("Stage step0 has no complete effective image list")
    if v2:
        # One mixed pool: every image ships, step1/step2 decide the role of each one.
        if product_indices:
            state["product_index_ignored"] = list(product_indices)
        pool, pool_issues = v2_pool_roles(run_dir, state)
        if matching_assets_file:
            pool_issues.append("v2 不使用 --matching-assets 补图清单，未采用")
        record_content_issues(run_dir, state, pool_issues)
        # Persist the findings now: a later failure must not lose them.
        save_state(run_dir / "state.json", state)
        selected = list(range(1, len(state["images"]) + 1))
        matching, adopted = [], []
    else:
        selected = product_indices or []
        if not 1 <= len(selected) <= 7 or len(set(selected)) != len(selected):
            raise DshError("Choose 1-7 distinct --product-index values")
        if any(type(index) is not int or index < 1 or index > len(state.get("images", [])) for index in selected):
            raise DshError("A selected product index is outside this run's input images")
        # The first index is the on-screen color; every other customer product image still ships as a
        # structure/fixing reference so the model can see parts the chosen color photo does not show.
        selected = [*selected, *(index for index in range(1, len(state["images"]) + 1) if index not in selected)]
        writer_step = state["steps"]["step2"]
        writer = {}
        if writer_step.get("result"):
            try:
                writer = read_json(run_dir / writer_step["result"])
            except (DshError, OSError, ValueError):
                writer = {}
        if not isinstance(writer, dict):
            writer = {}
        # Fall back only to identities explicitly selected by the customer; never invent media.
        base = writer.setdefault("本片创作基础", {})
        if not isinstance(base, dict):
            base = writer["本片创作基础"] = {}
        host_id = source.get("客户指定主播")
        outfit_id = source.get("客户指定主播基础穿搭")
        scene_id = source.get("场地名字")
        if "主播" not in base and host_id:
            base["主播"] = {"是否启用": "是", "编号": host_id}
        if "基础穿搭" not in base and outfit_id:
            base["基础穿搭"] = {"是否启用": "是", "编号": outfit_id, "归属主播编号": host_id}
        if "场地" not in base and scene_id:
            base["场地"] = {"编号": scene_id}
        if "本片展示搭配" not in writer:
            writer["本片展示搭配"] = []
        matching, adopted = matching_for_video(run_dir, state, writer, matching_assets_file)
    local_manifests = {
        "ecommerce-hosts": read_json(root / ".agents" / "skills" / "ecommerce-hosts" / "assets.json"),
        "ecommerce-locations": read_json(root / ".agents" / "skills" / "ecommerce-locations" / "assets.json")
    }
    selection = state.get("selection") or selection_of(source)
    selected_assets = selected_creative_assets(*local_manifests.values(), effective, selection,
                                               face_masking=state.get("face_masking", False),
                                               allow_empty=enhance)
    image_count = sum(x["role"] == "reference_image" for x in selected_assets) + len(selected) + len(matching)
    if image_count > profile.max_images:
        raise DshError(f"Selected references exceed {profile.max_images} images for {profile.name}")
    if not is_local and matching and health.get("matchingReferences") is not True:
        raise DshError("DSH plugin lacks matching reference support; install the current plugin and restart the existing Web instance")
    if not settings["generate_audio"] and any(item["role"] == "reference_audio" for item in selected_assets):
        raise DshError("Video audio is disabled but the writer included spoken lines")
    template = prompt_file.read_text(encoding="utf-8")
    product_ids = [f"product-{index:02d}" for index in selected]
    host_asset = next((item for item in selected_assets if item["label"] == "host"), None)
    host_kind = (local_manifests["ecommerce-hosts"]["assets"][host_asset["assetId"]].get("kind")
                 if host_asset else None)
    policy = state.get("prompt_policy") or {}
    matching_details = policy.get("matching_detail") == "full"
    fixed_structures = []
    try:
        step1_dir = (state.get("steps") or {}).get("step1") or {}
        if step1_dir.get("result"):
            step1_value = json.loads((run_dir / step1_dir["result"]).read_text(encoding="utf-8"))
            fixed_structures = step1_value.get("固定结构") or []
    except (OSError, ValueError):
        fixed_structures = []
    prompt, references = render_user_prompt(
        template, selected_assets, product_ids, matching, host_kind=host_kind,
        matching_details=matching_details, profile=profile, require_room=not enhance, pool=pool,
        fixed_structures=fixed_structures)
    director = _director(run_dir, state)
    product_versions = checked_product_files(run_dir, state, require_effective=True)
    if is_yy:
        _prepare_yy_attempt(root, run_dir, state, profile, selected_assets,
                            product_versions, selected, matching, prompt, director, settings, save_state, reselect,
                            model_id=model_id, preferred_model=preferred_model)
        return
    if route_provider == "haomao":
        _prepare_haomao_attempt(root, run_dir, state, profile, selected_assets,
                                product_versions, selected, matching, prompt, director, settings, save_state,
                                reselect, model_id=model_id, preferred_model=preferred_model)
        return
    if previous and previous.get("status") in {"prepared", "preparation-unknown"}:
        if health.get("preparationReselection") is not True:
            raise DshError("DSH lacks safe preparation reselection; install the current plugin first")
        args = {"runId": state["run_id"], "sessionId": state["session_id"], "attemptId": Path(previous["attempt"]).name}
        retired = client.rpc("video/abandon", args, channel="ads-video", timeout=60)
        if retired.get("status") != "abandoned" or retired.get("taskId"):
            raise DshError("DSH did not confirm the old preparation is unsubmitted and abandoned")
        previous["status"] = "abandoned"
    if previous:
        history = state.setdefault("video_history", [])
        if not any(row.get("attempt") == previous["attempt"] for row in history):
            history.append(dict(previous))
        save_state(run_dir / "state.json", state)
    attempt = run_dir / "attempts" / ("step_final-dsh-" + uuid.uuid4().hex[:12])
    attempt.mkdir(parents=True, mode=0o700)
    step = {"status": "preparing", "attempt": str(attempt.relative_to(run_dir)), "server_managed": False,
            "settings": settings, "creative_assets": selected_assets, "product_indices": selected,
            "provider": config["provider"], "model": config["model"],
            "video_profile": profile.name, "revision": state.get("redo_revision", 0)}
    state.setdefault("steps", {})["step_final"] = step
    save_state(run_dir / "state.json", state)
    media = {"director": director, "template": template, "prompt": prompt, "references": references}
    try:
        _prepare_video_attempt(client, run_dir, state, attempt, [product_versions[i - 1] for i in selected],
                               matching, adopted, local_manifests, media, save_state)
    except (DshError, OSError, ValueError, KeyError) as exc:
        if step["status"] == "preparing":
            step["status"] = "failed"
        step["error"] = str(exc)
        save_state(run_dir / "state.json", state)
        raise
    save_state(run_dir / "state.json", state)
    print(f"step_final 已准备：{attempt}\n服务器 skills 媒体与商品图已快照；尚未提交生成任务。确认后运行：run {state['run_id']} step_final")


def submit_video(client, run_dir: Path, state: dict, save_state, root: Path = None):
    step = state.get("steps", {}).get("step_final", {})
    provider = step.get("provider")
    if provider in LOCAL_PROVIDERS:
        label = "YY" if provider == "yy" else "好猫"
        root = Path(root) if root is not None else run_dir.parents[1]
        route = _local_route(provider)
        if step.get("status") != "prepared":
            raise DshError(f"Submit only a prepared {label} attempt; pending or unknown attempts require collect")
        attempt_id = Path(step["attempt"]).name
        local_client = _client_for(provider, root)
        step["status"] = "submission-unknown"
        save_state(run_dir / "state.json", state)
        task = route.submit_attempt(local_client, root, state["run_id"], attempt_id)
        step["status"] = task.get("status", "queued")
        step["task_id"] = task["id"]
        step["provider"] = provider
        save_state(run_dir / "state.json", state)
        print(f"step_final 已提交（{label}）：{step['status']}；task_id {step['task_id']}")
        return
    if step.get("status") != "prepared" or not step.get("server_managed"):
        raise DshError("Submit only a confirmed prepared attempt; pending or unknown attempts require collect step_final first")
    args = {"runId": state["run_id"], "sessionId": state["session_id"],
            "attemptId": Path(step["attempt"]).name}
    attempt = run_dir / step["attempt"]
    (attempt / "submit-request.json").write_text(json.dumps(args, indent=2) + "\n", encoding="utf-8")
    step["status"] = "submission-unknown"
    save_state(run_dir / "state.json", state)
    try:
        reply = client.rpc("video/submit", args, channel="ads-video", timeout=180)
    except DshError:
        raise
    (attempt / "submit-result.json").write_text(json.dumps(reply, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    step["status"] = reply.get("status", "queued")
    step["task_id"] = reply.get("taskId")
    save_state(run_dir / "state.json", state)
    print(f"step_final 已提交：状态 {step['status']}；task_id {step.get('task_id', '等待回查')}。使用 collect {state['run_id']} step_final 查询，不要重复提交。")


def reconcile_video(client, run_dir: Path, state: dict, task_id, confirmed, save_state):
    """Bind an explicitly verified existing provider task; never submit generation."""
    step = state.get("steps", {}).get("step_final", {})
    if step.get("provider") in LOCAL_PROVIDERS:
        raise DshError("Local provider attempts are resumed with status/collect by task_id; reconcile is only for DSH tasks")
    if not confirmed:
        raise DshError("Verify the provider task against this attempt's time, model, settings and prompt; then use --confirm")
    if not isinstance(task_id, str) or not re.fullmatch(r"cgt-[a-zA-Z0-9-]+", task_id):
        raise DshError("Invalid existing video task_id")
    step = state.get("steps", {}).get("step_final", {})
    if not step.get("server_managed") or step.get("status") != "submission-unknown" or step.get("task_id"):
        raise DshError("Only submission-unknown without a task_id can be manually reconciled; otherwise use collect")
    args = {"runId": state["run_id"], "sessionId": state["session_id"],
            "attemptId": Path(step["attempt"]).name, "taskId": task_id, "confirmed": True}
    attempt = run_dir / step["attempt"]
    save_state(attempt / "reconcile-request.json", args)
    reply = client.rpc("video/reconcile", args, channel="ads-video", timeout=120)
    if reply.get("taskId") != task_id or reply.get("status") not in {"queued", "running", "succeeded", "failed", "cancelled", "expired"}:
        raise DshError("DSH task reconciliation acknowledgement is inconsistent")
    save_state(attempt / "reconcile-result.json", reply)
    step["task_id"] = task_id
    step["status"] = reply["status"]
    save_state(run_dir / "state.json", state)
    print(f"step_final 已绑定核对过的任务 {task_id}；未创建新生成。继续使用 collect {state['run_id']} step_final。")


def collect_video(client, run_dir: Path, state: dict, save_state, wait: float = 0, root: Path = None):
    """Read the video task once, or poll it until it ends when ``wait`` seconds are given."""
    step = state.get("steps", {}).get("step_final", {})
    provider = step.get("provider")
    if provider in LOCAL_PROVIDERS:
        label = "YY" if provider == "yy" else "好猫"
        root = Path(root) if root is not None else run_dir.parents[1]
        route = _local_route(provider)
        if not step.get("attempt"):
            raise DshError(f"No {label} video attempt exists; prepare stage step_final first")
        attempt_id = Path(step["attempt"]).name
        provider_dir = run_dir / step["attempt"] / provider
        submitted = any((provider_dir / name).exists() for name in ("task.json", "submission.json", "submit-error.json"))
        if step.get("status") == "prepared" and not submitted:
            print(f"step_final 已准备但尚未提交（{label}）：{run_dir / step['attempt']}；运行 run {state['run_id']} step_final 提交")
            return
        local_client = _client_for(provider, root)
        try:
            interval = float(route.load_config(root).get("poll_interval_seconds", 30))
        except (DshError, route.YYError, OSError, ValueError):
            interval = 30.0
        deadline = time.monotonic() + max(0.0, float(wait))
        while True:
            current = route.status_attempt(local_client, root, state["run_id"], attempt_id)
            step["status"] = current.get("status", step.get("status"))
            step["task_id"] = current.get("id", step.get("task_id"))
            if step["status"] in {"completed", "succeeded"}:
                result = route.collect_attempt(local_client, root, state["run_id"], attempt_id)
                step["status"] = "completed"
                step["task_id"] = result.get("task_id", step.get("task_id"))
                step["result"] = str((run_dir / step["attempt"] / provider / "result.json").relative_to(run_dir))
                save_state(run_dir / "state.json", state)
                print(f"step_final 已完成（{label}）：{result['file']}\nSHA256: {result['sha256']}")
                return
            ended = step["status"] in {"failed", "cancelled", "expired", "abandoned"}
            save_state(run_dir / "state.json", state)
            remaining = deadline - time.monotonic()
            if ended or remaining <= 0:
                suffix = "" if ended else f"；{int(interval)} 秒后重试 collect"
                print(f"step_final {'已结束' if ended else '仍在运行'}（{label}）：{step['status']}；"
                      f"task_id {step.get('task_id')}{suffix}")
                return
            print(f"step_final 仍在运行（{label}）：{step['status']}，进度 {current.get('progress')}%；"
                  f"{int(interval)} 秒后重试……", flush=True)
            time.sleep(min(interval, remaining))
    if not step.get("server_managed") or not step.get("attempt"):
        raise DshError("No DSH-managed video attempt exists; prepare stage step_final first")
    args = {"runId": state["run_id"], "sessionId": state["session_id"],
            "attemptId": Path(step["attempt"]).name}
    attempt = run_dir / step["attempt"]
    recovering_preparation = step.get("status") == "preparation-unknown"
    try:
        reply = client.rpc("video/status", args, channel="ads-video", timeout=60)
    except DshError as exc:
        if not recovering_preparation or getattr(exc, "code", None) != "ads-video/task-missing":
            raise
        reply = client.rpc("video/prepare", read_json(attempt / "prepare-request.json"), channel="ads-video", timeout=120)
    if recovering_preparation:
        _accept_prepared(reply, attempt, step, save_state, recovering=True)
    (attempt / "task-latest.json").write_text(json.dumps(reply, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    status = reply.get("status")
    if status not in {"prepared", "submission-unknown", "queued", "running", "succeeded", "failed", "cancelled", "expired", "abandoned"}:
        raise DshError("DSH returned an unknown video status; preserved the previous state")
    step["status"] = status
    step["task_id"] = reply.get("taskId", step.get("task_id"))
    if step["status"] in {"failed", "cancelled", "expired", "abandoned"}:
        (attempt / "result.json").write_text(json.dumps(reply, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        save_state(run_dir / "state.json", state)
        print(f"step_final 结束状态：{step['status']}；详情：{attempt / 'task-latest.json'}")
        return
    if step["status"] != "succeeded":
        save_state(run_dir / "state.json", state)
        if step["status"] == "prepared":
            print(f"step_final 尚未提交生成；确认素材后运行 run {state['run_id']} step_final，或 prepare step_final --reselect 重选。")
        elif step["status"] == "submission-unknown":
            print(f"step_final 提交结果未知，不能重发或重选。证据：{attempt / 'submit-request.json'}；服务端提交时间：{reply.get('submittedAt', '待核对')}。")
            if not step.get("task_id"):
                print(f"在控制台核对已有任务后，可用 reconcile {state['run_id']} step_final --task-id 已核对的任务号 --confirm 绑定；该操作不新建生成。")
        else:
            print(f"step_final 仍在生成：{step['status']}；task_id {step.get('task_id', '服务端待确认')}")
        return
    downloaded = client.rpc("video/download", args, channel="ads-video", timeout=240)
    if not isinstance(downloaded.get("bytes"), int) or not isinstance(downloaded.get("sha256"), str):
        raise DshError("DSH download receipt is invalid")
    (attempt / "download.json").write_text(json.dumps(downloaded, indent=2) + "\n", encoding="utf-8")
    generated = attempt / "generated"
    if not generated.is_dir():
        generated.mkdir(exist_ok=True)
    target = generated / "video.mp4"
    part = target.with_suffix(".mp4.part")
    digest = hashlib.sha256()
    offset = 0
    with part.open("wb") as stream:
        while offset < downloaded["bytes"]:
            chunk = client.rpc("video/read", {**args, "offset": offset}, channel="ads-video", timeout=60)
            data = base64.b64decode(chunk["data"], validate=True)
            if chunk.get("offset") != offset or chunk.get("total") != downloaded["bytes"] or not data:
                raise DshError("DSH video chunk receipt is inconsistent")
            stream.write(data)
            digest.update(data)
            offset += len(data)
        stream.flush()
        os.fsync(stream.fileno())
    actual = digest.hexdigest()
    if offset != downloaded["bytes"] or actual != downloaded["sha256"]:
        part.unlink(missing_ok=True)
        raise DshError("Downloaded video size or SHA256 does not match DSH receipt")
    os.replace(part, target)
    result = {**downloaded, "file": str(target.relative_to(run_dir)), "status": "succeeded",
              "taskId": reply.get("taskId")}
    (attempt / "result.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    step["status"] = "completed"
    step["result"] = str((attempt / "result.json").relative_to(run_dir))
    step["task_id"] = reply.get("taskId")
    save_state(run_dir / "state.json", state)
    print(f"step_final 已完成：{target}\nSHA256: {actual}")
