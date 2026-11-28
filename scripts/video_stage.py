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
from production import locked_production, video_settings
from matching import checked_matching_files, used_matching_ids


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


def _director(run_dir: Path, state: dict) -> str:
    step = state.get("steps", {}).get("03", {})
    if step.get("status") != "completed":
        raise DshError("Stage 03 must complete before preparing video")
    attempt = run_dir / step["attempt"]
    markdown = attempt / "director.md"
    if markdown.is_file():
        return markdown.read_text(encoding="utf-8")
    result = read_json(run_dir / step["result"])
    text = result.get("详细分镜剧本")
    if not isinstance(text, str) or not text.strip():
        raise DshError("Completed stage 03 has no readable director script")
    return text


def _upload_product(client, run_id, session_id, attempt_id, asset_id, path, source_rel):
    """Upload a product, matching or supplemental image via video/upload RPC.

    Distinct from dsh_web.upload_image: that one attaches prompt images to a
    chat session; this one snapshots durable attempt assets on the server."""
    media_type = mimetypes.guess_type(path.name)[0]
    # Trust content over extension: cases often contain JPEGs named *.png.
    with path.open("rb") as fh:
        magic = fh.read(12)
    if magic.startswith(b"\x89PNG\r\n\x1a\n"):
        media_type = "image/png"
    elif magic.startswith(b"\xff\xd8\xff"):
        media_type = "image/jpeg"
    elif magic[:4] == b"RIFF" and magic[8:12] == b"WEBP":
        media_type = "image/webp"
    if media_type not in {"image/png", "image/jpeg", "image/webp"}:
        raise DshError(f"Unsupported product image type: {path.name}")
    data = path.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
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


def selected_creative_assets(writer: dict, host_manifest: dict, location_manifest: dict):
    base = writer.get("本片创作基础", {})
    host, outfit, location = (base.get(key, {}) for key in ("主播", "基础穿搭", "场地"))
    if not all(isinstance(item, dict) for item in (host, outfit, location)):
        raise DshError("Writer creative foundation is incomplete")
    host_id, outfit_id, location_id = host.get("编号", ""), outfit.get("编号", ""), location.get("编号", "")
    if not isinstance(location_id, str) or not location_id:
        raise DshError("04 needs an actual location reference image; proposed new-scene images are not generated yet")
    assets = [{"skill": "ecommerce-locations", "assetId": f"{location_id}-room-image", "role": "reference_image", "label": "room"}]
    if outfit.get("是否启用") == "是":
        if host.get("是否启用") != "是" or not host_id or outfit.get("归属主播编号") != host_id or not outfit_id:
            raise DshError("Writer outfit does not belong to selected host")
        assets.insert(0, {"skill": "ecommerce-hosts", "assetId": f"{host_id}-{outfit_id}-look-image", "role": "reference_image", "label": "host"})
    voice_used = bool(writer.get("口播字幕与配时", {}).get("口播全文", "").strip())
    if voice_used:
        if host.get("是否启用") != "是" or not host_id:
            raise DshError("Spoken video needs an enabled voice identity")
        assets.append({"skill": "ecommerce-hosts", "assetId": f"{host_id}-voice-audio", "role": "reference_audio", "label": "voice"})
    manifests = {"ecommerce-hosts": host_manifest, "ecommerce-locations": location_manifest}
    for asset in assets:
        if asset["assetId"] not in manifests[asset["skill"]].get("assets", {}):
            raise DshError("Selected skill media is unavailable: " + asset["assetId"])
    for asset in assets:
        if asset["label"] == "host" and host_manifest["assets"][asset["assetId"]].get("kind") not in {"lineart", "masked_photo"}:
            raise DshError("Selected host reference has an unsupported image kind")
    return assets


def render_user_prompt(template: str, creative_assets: list, product_ids: list, matching_assets=()):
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
    def indices(label, medium):
        return [f"{item['medium']}{item['number']}" for item in references if item["label"] == label and item["medium"] == medium]
    hosts, rooms, products, voices = (indices(label, medium) for label, medium in
                                      (("host", "图片"), ("room", "图片"), ("product", "图片"), ("voice", "音频")))
    if len(hosts) > 1 or not rooms or not products or len(voices) > 1:
        raise DshError("04 needs location and product references, with at most one host and one voice reference")
    lines = ([f"- {hosts[0]}：主播参考。"] if hosts else []) + [
             f"- {'、'.join(rooms)}：拍摄场地参考。",
             f"- {'、'.join(products)}：选中商品参考。"]
    if voices:
        lines.append(f"- {voices[0]}：对应主播音色参考。")
    for item in references:
        if item["label"] == "matching":
            lines.append(f"- 图片{item['number']}（{item['assetId']}）：搭配参考。{item['说明']}")
    if template.count("{参考素材清单}") != 1:
        raise DshError("04 user prompt template has missing or duplicate placeholders")
    remaining_template = re.sub(r"\{(?:参考素材清单|主播参考说明|主播图片编号)\}", "", template)
    if re.search(r"\{[^{}]+\}", remaining_template):
        raise DshError("04 user prompt template has an unknown placeholder")
    if template.count("{主播参考说明}") == 1 and "{主播图片编号}" not in template:
        host_text = f"主播参考为{hosts[0]}。" if hosts else "本次不使用主播定妆图。"
        prompt = template.replace("{主播参考说明}", host_text)
    elif template.count("{主播图片编号}") == 1 and "{主播参考说明}" not in template and hosts:
        prompt = template.replace("{主播图片编号}", str(next(item["number"] for item in references if item["label"] == "host")))
    else:
        raise DshError("04 template needs one 主播参考说明 placeholder (or legacy 主播图片编号 with a host reference)")
    prompt = prompt.replace("{参考素材清单}", "\n".join(lines))
    return prompt, references


def matching_for_video(run_dir, state, writer, supplemental_file=None):
    effective = checked_matching_files(run_dir, state)
    if len(effective) != len(state.get("matching_images", [])):
        raise DshError("Stage 00 has no complete effective matching image list")
    by_id = {x["id"]: x for x in effective}
    adopted = used_matching_ids(writer)
    if set(adopted) - set(by_id):
        raise DshError("Writer selected an unavailable matching reference")
    matching = [dict(by_id[asset_id]) for asset_id in adopted]
    for row in matching:
        uses = [f"{x['对象']}：{x['外观']}；{x['使用关系']}；初始状态：{x['初始状态']}；变化：{x['变化安排']}；保持：{'、'.join(x['保持要求'])}"
                for x in writer["本片展示搭配"] if row["id"] in x["参考素材"]]
        row["说明"] += " 本片采用：" + "；".join(uses)
    supplemental = []
    if supplemental_file:
        manifest_file = Path(supplemental_file).resolve(strict=True)
        supplemental = read_json(manifest_file)
        suggestions = read_json(run_dir / state["steps"]["03"]["result"]).get("创作资产补充建议", [])
        suggestions = {x["补充编号"]: x for x in suggestions}
        seen = set()
        if not isinstance(supplemental, list):
            raise DshError("Supplemental matching assets must be a JSON list")
        for row in supplemental:
            if (not isinstance(row, dict) or not {"id", "file", "补充编号"} <= set(row) or
                    set(row) - {"id", "file", "说明", "补充编号"} or
                    any(not isinstance(row[k], str) or not row[k].strip() for k in ("id", "file", "补充编号")) or
                    not isinstance(row.get("说明", ""), str) or
                    not re.fullmatch(r"generated-\d{2}", row["id"]) or row["id"] in seen or
                    row["补充编号"] not in suggestions):
                raise DshError("Supplemental image needs a unique generated-NN id, file and an existing 03 补充编号; 说明 is optional text")
            seen.add(row["id"])
            row["file"] = (manifest_file.parent / row["file"]).resolve(strict=True)
            if not row["file"].is_file():
                raise DshError("Supplemental reference is not a file")
            row["sha256"] = hashlib.sha256(row["file"].read_bytes()).hexdigest()
            suggestion = suggestions[row["补充编号"]]
            purpose = [f"{key}：{suggestion[key]}" for key in ("名称", "内容要求", "沿用依据与限制")
                       if isinstance(suggestion.get(key), str) and suggestion[key].strip()]
            row["说明"] = (row.get("说明", "").strip() + f" 对应补充建议 {row['补充编号']}。" + "；".join(purpose)).strip()
        matching += supplemental
    return matching, adopted


def prepare_video(client, root: Path, run_dir: Path, state: dict, product_indices, prompt_file, save_state, matching_assets_file=None):
    """Upload client-owned products and snapshot installed skill assets; no generation call."""
    source = read_json(run_dir / "input.json")
    if source.get("主播 skill", "ecommerce-hosts") != "ecommerce-hosts" or source.get("场地 skill", "ecommerce-locations") != "ecommerce-locations":
        raise DshError("Stage 04 currently supports media from ecommerce-hosts and ecommerce-locations only")
    original = source["制作参数"]
    effective_path = state.get("steps", {}).get("02", {}).get("effective_production")
    if not effective_path:
        raise DshError("Stage 02 has no effective production snapshot")
    effective = read_json(run_dir / effective_path)
    settings = video_settings(effective)
    if settings != video_settings(original) or settings != state.get("video_settings"):
        raise DshError("Run video settings differ from the original locked production settings")
    if state.get("locked_production") is not None and locked_production(effective) != state["locked_production"]:
        raise DshError("Effective production differs from the initialized locked settings")
    previous = state.get("steps", {}).get("04")
    if previous:
        if previous.get("status") == "completed":
            raise DshError("Stage 04 is already complete; start a new run to preserve that result")
        if previous.get("status") not in {"failed", "cancelled", "expired"}:
            raise DshError("Stage 04 already has an active attempt; use collect")
    config = _video_config(root)
    health = client.rpc("video/health", {}, channel="ads-video")
    if health.get("tosBucket") != config["tosBucket"]:
        raise DshError("DSH TOS bucket differs from config/video_stage.json; fix the configuration drift before preparing")
    selected = product_indices or []
    if not 1 <= len(selected) <= 7 or len(set(selected)) != len(selected):
        raise DshError("Choose 1-7 distinct --product-index values")
    if any(type(index) is not int or index < 1 or index > len(state.get("images", [])) for index in selected):
        raise DshError("A selected product index is outside this run's input images")
    if len(state.get("effective_images", [])) != len(state["images"]):
        raise DshError("Stage 00 has no complete effective image list")
    writer = read_json(run_dir / state["steps"]["02"]["result"])
    matching, adopted = matching_for_video(run_dir, state, writer, matching_assets_file)
    local_manifests = {
        "ecommerce-hosts": read_json(root / ".agents" / "skills" / "ecommerce-hosts" / "assets.json"),
        "ecommerce-locations": read_json(root / ".agents" / "skills" / "ecommerce-locations" / "assets.json")
    }
    selected_assets = selected_creative_assets(writer, *local_manifests.values())
    image_count = sum(x["role"] == "reference_image" for x in selected_assets) + len(selected) + len(matching)
    if image_count > 9:
        raise DshError("Selected references exceed 9 images; reduce product views or supplemental images without dropping adopted matching references")
    if matching and health.get("matchingReferences") is not True:
        raise DshError("DSH plugin lacks matching reference support; install the current plugin and restart the existing Web instance")
    if not settings["generate_audio"] and any(item["role"] == "reference_audio" for item in selected_assets):
        raise DshError("Video audio is disabled but the writer included spoken lines")
    template = prompt_file.read_text(encoding="utf-8")
    product_ids = [f"product-{index:02d}" for index in selected]
    prompt, references = render_user_prompt(template, selected_assets, product_ids, matching)
    director = _director(run_dir, state)
    attempt_id = "04-dsh-" + uuid.uuid4().hex[:12]
    attempt = run_dir / "attempts" / attempt_id
    attempt.mkdir(parents=True, mode=0o700)
    for row in matching:
        if row["id"].startswith("generated-"):
            source_file = row["file"]
            target = attempt / "supplemental" / (row["id"] + source_file.suffix.lower())
            target.parent.mkdir(exist_ok=True)
            shutil.copyfile(source_file, target)
            row["file"] = str(target.relative_to(run_dir))
            if hashlib.sha256(target.read_bytes()).hexdigest() != row["sha256"]:
                raise DshError("Supplemental reference changed while taking its snapshot")
    (attempt / "system.md").write_text(director, encoding="utf-8")
    (attempt / "user-prompt-template.md").write_text(template, encoding="utf-8")
    (attempt / "user-prompt.txt").write_text(prompt, encoding="utf-8")
    full_prompt = f"【完整导演稿；本片创作依据】\n\n{director}\n\n【本次用户生成要求】\n\n{prompt}"
    (attempt / "prompt.txt").write_text(full_prompt, encoding="utf-8")
    save_state(attempt / "media-map.json", {"references": references, "note": "Image and audio numbering are independent and match Seedance content order"})
    product_receipts = []
    for index in selected:
        image = run_dir / state.get("effective_images", state["images"])[index - 1]
        if not image.is_file():
            raise DshError(f"Run product image is missing: {image}")
        product_id = f"product-{index:02d}"
        product_receipts.append(_upload_product(client, state["run_id"], state["session_id"], attempt_id, product_id, image,
                                                str(image.relative_to(run_dir))))
    request = {"runId": state["run_id"], "sessionId": state["session_id"], "attemptId": attempt_id,
               "director": director, "userPrompt": prompt, "products": [item["asset_id"] for item in product_receipts],
               "creativeAssets": selected_assets, "settings": settings}
    matching_receipts = []
    for row in matching:
        file = run_dir / row["file"]
        receipt = _upload_product(client, state["run_id"], state["session_id"], attempt_id, row["id"], file, row["file"])
        if receipt["sha256"] != row["sha256"]:
            raise DshError("Matching reference changed during preparation")
        matching_receipts.append({**receipt, "说明": row["说明"]})
    if matching_receipts:
        request["matching"] = [{"assetId": x["asset_id"], "说明": x["说明"]} for x in matching_receipts]
    save_state(attempt / "matching-selection.json", {"adopted": adopted,
               "unused": [x["id"] for x in state.get("matching_images", []) if x["id"] not in adopted],
               "supplemental": [{"id": x["id"], "补充编号": x["补充编号"], "file": x["file"]} for x in matching if x["id"].startswith("generated-")]})
    save_state(attempt / "uploaded-matching.json", matching_receipts)
    (attempt / "prepare-request.json").write_text(json.dumps(request, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (attempt / "uploaded-products.json").write_text(json.dumps(product_receipts, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    reply = client.rpc("video/prepare", request, channel="ads-video", timeout=120)
    if reply.get("provider") != config["provider"] or reply.get("model") != config["model"] or reply.get("settings") != settings:
        raise DshError("DSH video configuration does not match this run's stage snapshot")
    expected = {item["assetId"]: local_manifests[item["skill"]]["assets"][item["assetId"]] for item in selected_assets}
    actual = {asset.get("assetId"): asset for asset in reply.get("assets", [])}
    expected_order = [item["assetId"] for item in selected_assets] + product_ids + [x["asset_id"] for x in matching_receipts]
    if [asset.get("assetId") for asset in reply.get("assets", [])] != expected_order:
        raise DshError("DSH media order differs from the numbered user prompt")
    for asset_id, metadata in expected.items():
        asset = actual.get(asset_id)
        if not asset or asset.get("sha256") != metadata["sha256"] or asset.get("bytes") != metadata["bytes"]:
            raise DshError(f"DSH installed skill asset differs from this project source: {asset_id}")
    for receipt in [*product_receipts, *matching_receipts]:
        asset = actual.get(receipt["asset_id"])
        if not asset or asset.get("sha256") != receipt["sha256"] or asset.get("bytes") != receipt["bytes"]:
            raise DshError(f"DSH product snapshot differs from uploaded file: {receipt['asset_id']}")
    save_state(attempt / "media-map.json", {
        "references": [{**item, "sha256": actual[item["assetId"]]["sha256"],
                        "bytes": actual[item["assetId"]]["bytes"],
                        "source": actual[item["assetId"]].get("source")}
                       for item in references],
        "note": "Image and audio numbering are independent and match Seedance content order"})
    (attempt / "prepared.json").write_text(json.dumps(reply, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (attempt / "assets.json").write_text(json.dumps(reply["assets"], ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    state.setdefault("steps", {})["04"] = {
        "status": "prepared", "attempt": str(attempt.relative_to(run_dir)), "server_managed": True,
        "settings": settings, "creative_assets": selected_assets, "product_indices": selected,
        "provider": config["provider"], "model": config["model"]
    }
    save_state(run_dir / "state.json", state)
    print(f"04 已准备：{attempt}\n服务器 skills 媒体与商品图已快照；尚未提交生成任务。确认后运行：run {state['run_id']} 04")


def submit_video(client, run_dir: Path, state: dict, save_state):
    step = state.get("steps", {}).get("04", {})
    if step.get("status") != "prepared" or not step.get("server_managed"):
        raise DshError("Prepare stage 04 first; submit only a prepared DSH attempt")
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
    print(f"04 已提交：状态 {step['status']}；task_id {step.get('task_id', '等待回查')}。使用 collect {state['run_id']} 04 查询，不要重复提交。")


def collect_video(client, run_dir: Path, state: dict, save_state):
    step = state.get("steps", {}).get("04", {})
    if not step.get("server_managed") or not step.get("attempt"):
        raise DshError("No DSH-managed video attempt exists; prepare stage 04 first")
    args = {"runId": state["run_id"], "sessionId": state["session_id"],
            "attemptId": Path(step["attempt"]).name}
    attempt = run_dir / step["attempt"]
    reply = client.rpc("video/status", args, channel="ads-video", timeout=60)
    (attempt / "task-latest.json").write_text(json.dumps(reply, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    step["status"] = reply.get("status", "unknown")
    step["task_id"] = reply.get("taskId", step.get("task_id"))
    if step["status"] in {"failed", "cancelled", "expired"}:
        (attempt / "result.json").write_text(json.dumps(reply, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        save_state(run_dir / "state.json", state)
        print(f"04 结束状态：{step['status']}；详情：{attempt / 'task-latest.json'}")
        return
    if step["status"] != "succeeded":
        save_state(run_dir / "state.json", state)
        print(f"04 仍在生成：{step['status']}；task_id {step.get('task_id', '服务端待确认')}")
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
    print(f"04 已完成：{target}\nSHA256: {actual}")
