"""Client orchestration for the DSH server-managed Seedance stage."""
from __future__ import annotations

import base64
import hashlib
import json
import mimetypes
import os
import re
import shutil
import uuid
from pathlib import Path

from dsh_web import DshError
from production import effective_production, locked_production, normalize_production, selection_of, video_settings
from matching import checked_matching_files, used_matching_ids
from video_models import reference_token, resolve_profile
from input_stage import checked_product_files


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def _video_config(root: Path):
    value = read_json(root / "config" / "video_stage.json")
    if value.get("provider") != "volcengine-ark" or not value.get("model"):
        raise DshError("Invalid video-stage provider/model configuration")
    bucket = value.get("tosBucket")
    if not isinstance(bucket, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]", bucket):
        raise DshError("config/video_stage.json must declare tosBucket matching the DSH plugin configuration")
    return value


def _review_enabled(state, stage):
    if state.get("workflow_mode") != "review-once":
        return False
    return stage in state.get("review_stages", ["step2", "step4"])


def _director(run_dir: Path, state: dict) -> str:
    step = state.get("steps", {}).get("step4", {})
    if step.get("status") != "completed":
        raise DshError("step4 must complete before preparing video")
    if (_review_enabled(state, "step4") or step.get("review")) and step.get("review", {}).get("status") != "completed":
        raise DshError("step4 review must finish before preparing video")
    attempt = run_dir / step["attempt"]
    markdown = attempt / "director.md"
    if markdown.is_file():
        text = markdown.read_text(encoding="utf-8")
        if not text.strip():
            raise DshError("Completed stage step4 has an empty director snapshot")
        return text
    result = read_json(run_dir / step["result"])
    text = result.get("详细分镜剧本")
    if not isinstance(text, str) or not text.strip():
        raise DshError("Completed stage step4 has no readable director script")
    return text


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


def required_creative_asset_ids(effective: dict, selection: dict):
    """Skill assets stage step_final will request, in submission order, before availability checks."""
    host_id = selection.get("主播", "")
    outfit_id = selection.get("穿搭", "")
    location_id = selection.get("场地", "")
    if not isinstance(location_id, str) or not re.fullmatch(r"P\d{3}", location_id):
        raise DshError("step_final requires an installed scene-skill image with a valid P identifier; register a new scene first")
    rows = [("ecommerce-locations", f"{location_id}-room-image", "room", "reference_image")]
    if effective.get("主播是否出镜") != "否" and outfit_id:
        if not host_id:
            raise DshError("Selected outfit needs a host identifier")
        rows.insert(0, ("ecommerce-hosts", f"{host_id}-{outfit_id}-look-image", "host", "reference_image"))
    if effective["主播是否口播"] == "是":
        if not host_id:
            raise DshError("Spoken video needs a voice identity")
        rows.append(("ecommerce-hosts", f"{host_id}-voice-audio", "voice", "reference_audio"))
    return rows


def selected_creative_assets(host_manifest: dict, location_manifest: dict, effective: dict, selection: dict):
    manifests = {"ecommerce-hosts": host_manifest, "ecommerce-locations": location_manifest}
    assets = [{"skill": skill, "assetId": asset_id, "role": role, "label": label}
              for skill, asset_id, label, role in required_creative_asset_ids(effective, selection)]
    for asset in assets:
        if asset["assetId"] not in manifests[asset["skill"]].get("assets", {}):
            raise DshError("Selected skill media is unavailable: " + asset["assetId"])
    for asset in assets:
        if asset["label"] == "host" and host_manifest["assets"][asset["assetId"]].get("kind") not in {"lineart", "masked_photo"}:
            raise DshError("Selected host reference has an unsupported image kind")
    return assets


def render_user_prompt(template: str, creative_assets: list, product_ids: list, matching_assets=(), host_kind=None,
                       matching_details=False, profile=None, node_ids=None):
    """Refer to the exact image/audio order sent in Seedance content."""
    references = []
    image_number = audio_number = 0
    for asset in [*creative_assets, *({"assetId": item, "label": "product", "role": "reference_image"} for item in product_ids),
                  *({"assetId": x["id"], "label": "matching", "role": "reference_image", "说明": x["说明"]} for x in matching_assets)]:
        if asset["role"] == "reference_image":
            image_number += 1
            medium, number = "图片", image_number
        else:
            audio_number += 1
            medium, number = "音频", audio_number
        references.append({"assetId": asset["assetId"], "label": asset["label"], "medium": medium, "number": number,
                           **({"说明": asset["说明"]} if "说明" in asset else {})})
    def token(item):
        return reference_token(profile, item, node_ids)

    def indices(label, medium):
        return [token(item) for item in references if item["label"] == label and item["medium"] == medium]
    hosts, rooms, products, voices = (indices(label, medium) for label, medium in
                                      (("host", "图片"), ("room", "图片"), ("product", "图片"), ("voice", "音频")))
    if len(hosts) > 1 or not rooms or not products or len(voices) > 1:
        raise DshError("step_final needs location and product references, with at most one host and one voice reference")
    host_note = "参考图中的线稿笔触只用于识别，不带入成片。" if hosts and host_kind == "lineart" else ""
    host_suffix = ""
    if host_note and "{线稿参考说明}" not in template:
        host_suffix = "；参考图中的线稿笔触只用于识别，不带入成片"
    lines = ([f"- {hosts[0]}：主播身份与基础造型参考{host_suffix}。"] if hosts else []) + [
             f"- {'、'.join(rooms)}：拍摄场地参考。",
             f"- {'、'.join(products)}：商品参考，只参考图中的商品及结构；颜色以导演稿为准，不带入模特、椅子、道具、背景、文字或尺寸标注。"]
    if voices:
        lines.append(f"- {voices[0]}：对应主播音色参考。")
    for item in references:
        if item["label"] == "matching":
            text = str(item.get("说明", "")).strip()
            if not matching_details:
                match = re.search(r"参考对象：(.+?)。", text)
                if match:
                    label = re.sub(r"（[^）]*）", "", match.group(1)).strip()
                    text = f"参考对象：{label}" if label else "参考对象：指定搭配物"
            lines.append(f"- {token(item)}：{text or '参考对象：指定搭配物'}")
    if template.count("{参考素材清单}") != 1:
        raise DshError("step_final user prompt template has missing or duplicate placeholders")
    remaining_template = re.sub(r"\{(?:参考素材清单|主播参考说明|主播图片编号|线稿参考说明|搭配图边界)\}", "", template)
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
    prompt = prompt.replace("{参考素材清单}", "\n".join(lines))
    return prompt, references


def matching_for_video(run_dir, state, writer, supplemental_file=None):
    effective = checked_matching_files(run_dir, state)
    if len(effective) != len(state.get("matching_images", [])):
        raise DshError("Stage step0 has no complete effective matching image list")
    by_id = {x["id"]: x for x in effective}
    adopted = used_matching_ids(writer)
    if set(adopted) - set(by_id):
        raise DshError("Writer selected an unavailable matching reference")
    matching = [dict(by_id[asset_id]) for asset_id in adopted]
    for row in matching:
        uses = []
        for x in writer["本片展示搭配"]:
            if row["id"] not in x["参考素材"]:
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
        suggestions = read_json(run_dir / state["steps"]["step4"]["result"]).get("创作资产补充建议", [])
        suggestions = {x["补充编号"]: x for x in suggestions}
        seen = set()
        seen_suggestions = set()
        if not isinstance(supplemental, list):
            raise DshError("Supplemental matching assets must be a JSON list")
        for row in supplemental:
            if (not isinstance(row, dict) or not {"id", "file", "补充编号"} <= set(row) or
                    set(row) - {"id", "file", "说明", "补充编号"} or
                    any(not isinstance(row[k], str) or not row[k].strip() for k in ("id", "file", "补充编号")) or
                    not isinstance(row.get("说明", ""), str) or
                    not re.fullmatch(r"generated-\d{2}", row["id"]) or row["id"] in seen or
                    row["补充编号"] not in suggestions):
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
            suggestion = suggestions[row["补充编号"]]
            if suggestion.get("类别") == "场地":
                raise DshError("Scene images must come from the scene skill; supplemental scenes are not supported")
            purpose = [f"{key}：{suggestion[key]}" for key in ("名称", "内容要求", "沿用依据与限制")
                       if isinstance(suggestion.get(key), str) and suggestion[key].strip()]
            row["说明"] = (row.get("说明", "").strip() + f" 对应补充建议 {row['补充编号']}。" + "；".join(purpose)).strip()
        matching += supplemental
    return matching, adopted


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
    order = [item["assetId"] for item in request["creativeAssets"]] + request["products"] + [x["assetId"] for x in request.get("matching", [])]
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
    for filename, key in (("system.md", "director"), ("user-prompt-template.md", "template"), ("user-prompt.txt", "prompt")):
        (attempt / filename).write_text(media[key], encoding="utf-8")
    full_prompt = f"【完整导演稿；本片创作依据】\n\n{media['director']}\n\n【本次用户生成要求】\n\n{media['prompt']}"
    (attempt / "prompt.txt").write_text(full_prompt, encoding="utf-8")
    save_state(attempt / "media-map.json", {"references": media["references"], "note": "Image and audio numbering are independent and match Seedance content order"})
    receipts = [_upload_product(client, state["run_id"], state["session_id"], attempt.name, f"product-{row['index']:02d}",
                                run_dir / row["file"], row["file"], expected_hash=row["sha256"]) for row in products]
    matching_receipts = [{**_upload_product(client, state["run_id"], state["session_id"], attempt.name, row["id"],
                                            run_dir / row["file"], row["file"], expected_hash=row["sha256"]), "说明": row["说明"]}
                         for row in matching]
    request = {"runId": state["run_id"], "sessionId": state["session_id"], "attemptId": attempt.name,
               "director": media["director"], "userPrompt": media["prompt"], "products": [x["asset_id"] for x in receipts],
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


def prepare_video(client, root: Path, run_dir: Path, state: dict, product_indices, prompt_file, save_state, matching_assets_file=None, reselect=False):
    """Upload client-owned products and snapshot installed skill assets; no generation call."""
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
    if settings != video_settings(original) or settings != state.get("video_settings"):
        raise DshError("Run video settings differ from the original locked production settings")
    if state.get("locked_production") is not None and locked_production(effective) != state["locked_production"]:
        raise DshError("Effective production differs from the initialized locked settings")
    previous = state.get("steps", {}).get("step_final")
    if previous:
        if previous.get("status") == "completed":
            raise DshError("Stage step_final is already complete; start a new run to preserve that result")
        if previous.get("status") in {"prepared", "preparation-unknown"}:
            if not reselect:
                raise DshError("Stage step_final is prepared; use prepare step_final --reselect to change unsubmitted references")
            if not previous.get("server_managed") or previous.get("task_id"):
                raise DshError("Cannot reselect a submitted or unmanaged video attempt; use collect")
        elif previous.get("status") not in {"failed", "cancelled", "expired", "abandoned"}:
            raise DshError("Stage step_final may be active or its submission is unknown; use collect, not reselect")
    config = _video_config(root)
    profile = resolve_profile(root, {**config, "video_profile": state.get("video_profile") or config.get("video_profile")})
    health = client.rpc("video/health", {}, channel="ads-video")
    if profile.provider == "volcengine-ark" and health.get("tosBucket") != config["tosBucket"]:
        raise DshError("DSH TOS bucket differs from config/video_stage.json; fix the configuration drift before preparing")
    selected = product_indices or []
    if not 1 <= len(selected) <= 7 or len(set(selected)) != len(selected):
        raise DshError("Choose 1-7 distinct --product-index values")
    if any(type(index) is not int or index < 1 or index > len(state.get("images", [])) for index in selected):
        raise DshError("A selected product index is outside this run's input images")
    if len(state.get("effective_images", [])) != len(state["images"]):
        raise DshError("Stage step0 has no complete effective image list")
    writer_step = state["steps"]["step2"]
    writer = {}
    if writer_step.get("result"):
        try:
            writer = read_json(run_dir / writer_step["result"])
        except (DshError, OSError, ValueError):
            writer = {}
    if not isinstance(writer, dict):
        writer = {}
    product_step = state.get("steps", {}).get("step1", {})
    product = None
    if product_step.get("result"):
        try:
            product = read_json(run_dir / product_step["result"])
        except (DshError, OSError, ValueError):
            product = None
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
    selected_assets = selected_creative_assets(*local_manifests.values(), effective, selection)
    image_count = sum(x["role"] == "reference_image" for x in selected_assets) + len(selected) + len(matching)
    if image_count > 9:
        raise DshError("Selected references exceed 9 images; reduce product views or supplemental images without dropping adopted matching references")
    if matching and health.get("matchingReferences") is not True:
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
    prompt, references = render_user_prompt(
        template, selected_assets, product_ids, matching, host_kind=host_kind,
        matching_details=matching_details, profile=profile)
    director = _director(run_dir, state)
    product_versions = checked_product_files(run_dir, state, require_effective=True)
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
            "video_profile": profile.name}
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


def submit_video(client, run_dir: Path, state: dict, save_state):
    step = state.get("steps", {}).get("step_final", {})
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


def collect_video(client, run_dir: Path, state: dict, save_state):
    step = state.get("steps", {}).get("step_final", {})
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
