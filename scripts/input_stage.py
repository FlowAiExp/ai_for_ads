"""Stage step0: materialize one effective image per customer image."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
from pathlib import Path

from errors import PipelineError as DshError
from matching import checked_matching_files


def validate_face_result(value, count):
    if not isinstance(value, dict) or set(value) != {"images"} or not isinstance(value["images"], list):
        raise DshError("Stage step0 must return an images list")
    if (any(not isinstance(item, dict) or set(item) != {"index", "faces"} or type(item["index"]) is not int
            for item in value["images"]) or
            [item["index"] for item in value["images"]] != list(range(1, count + 1))):
        raise DshError("Stage step0 must return every image once in original order")
    for item in value["images"]:
        faces = item.get("faces")
        if not isinstance(faces, list) or len(faces) > 20:
            raise DshError("Invalid stage-step0 face list")
        for box in faces:
            if (not isinstance(box, list) or len(box) != 4 or
                any(type(n) is not int or n < 0 or n > 1000 for n in box) or
                box[0] >= box[2] or box[1] >= box[3]):
                raise DshError("Invalid stage-step0 face box")


def checked_product_files(run_dir: Path, state: dict, require_effective=False):
    """Validate run-owned originals and the adopted stage-step0 image versions."""
    root = run_dir.resolve(strict=True)
    names = state.get("images", [])
    originals = state.get("product_images", [])
    if not isinstance(names, list) or not names:
        raise DshError("Run has no product image list")
    if originals and (not isinstance(originals, list) or
                      any(not isinstance(row, dict) or type(row.get("index")) is not int for row in originals) or
                      [row.get("index") for row in originals if isinstance(row, dict)] != list(range(1, len(names) + 1)) or
                      [row.get("file") for row in originals if isinstance(row, dict)] != names):
        raise DshError("Product image identities differ from the initialized snapshot")

    def checked(name, expected=None):
        if not isinstance(name, str) or not name or Path(name).is_absolute():
            raise DshError("Product image must be a relative run-owned file")
        try:
            file = (root / name).resolve(strict=True)
        except OSError as exc:
            raise DshError("Run product image is missing: " + name) from exc
        if root not in file.parents or not file.is_file():
            raise DshError("Product image escapes its run: " + name)
        digest = hashlib.sha256(file.read_bytes()).hexdigest()
        if expected is not None and (not isinstance(expected, str) or
                                     not re.fullmatch(r"[a-f0-9]{64}", expected) or digest != expected):
            raise DshError("Product image differs from its run snapshot: " + name)
        return digest

    original_hashes = []
    for index, name in enumerate(names):
        expected = originals[index].get("sha256") if originals else None
        if originals and expected is None:
            raise DshError("Initialized product image has no checksum")
        original_hashes.append(checked(name, expected))
    if not require_effective:
        return [{"index": i, "file": name, "sha256": digest}
                for i, (name, digest) in enumerate(zip(names, original_hashes), 1)]

    effective = state.get("effective_images", [])
    if len(effective) != len(names):
        raise DshError("Stage step0 has no complete effective image list")
    records = state.get("effective_product_images", [])
    step = state.get("steps", {}).get("step0", {})
    if step.get("attempt"):
        relative = step["attempt"]
        if not isinstance(relative, str) or Path(relative).is_absolute():
            raise DshError("Stage-step0 manifest must be inside its run")
        manifest = (root / relative / "image-manifest.json").resolve()
        if root not in manifest.parents:
            raise DshError("Stage-step0 manifest escapes its run")
        if manifest.is_file():
            canonical = json.loads(manifest.read_text(encoding="utf-8")).get("images", [])
            if records and records != canonical:
                raise DshError("Effective product metadata differs from the stage-step0 manifest")
            records = canonical
    if originals and not records:
        raise DshError("Stage step0 has no effective product version manifest")
    if records and (not isinstance(records, list) or len(records) != len(names) or
                    any(not isinstance(row, dict) or type(row.get("index")) is not int or
                        row["index"] != i or row.get("original") != names[i - 1] or
                        row.get("effective") != effective[i - 1] for i, row in enumerate(records, 1))):
        raise DshError("Effective product versions differ from the stage-step0 mapping")
    result = []
    for i, name in enumerate(effective, 1):
        row = records[i - 1] if records else {}
        if records and "sha256" not in row:
            raise DshError("Effective product version has no checksum")
        if row.get("original_sha256") is not None and row["original_sha256"] != original_hashes[i - 1]:
            raise DshError("Original product image changed after stage step0")
        result.append({"index": i, "file": name, "sha256": checked(name, row.get("sha256"))})
    return result


def _valid_boxes(boxes):
    if not isinstance(boxes, list):
        return []
    return [box for box in boxes
            if (isinstance(box, list) and len(box) == 4 and all(type(x) is int for x in box)
                and all(0 <= x <= 1000 for x in box) and box[0] < box[2] and box[1] < box[3])]


def _json_attempts(text):
    stripped = text.strip()
    fenced = re.sub(r"^```(?:json)?\s*", "", stripped)
    fenced = re.sub(r"\s*```$", "", fenced)
    candidates = [stripped, fenced]
    first, last = fenced.find("{"), fenced.rfind("}")
    if first != -1 and last > first:
        candidates.append(fenced[first:last + 1])
    for candidate in candidates:
        try:
            return json.loads(candidate)
        except ValueError:
            continue
    return None


def _array_after(text, key):
    match = re.search(r'"%s"\s*:\s*\[' % key, text)
    if not match:
        return None
    start = text.index("[", match.start())
    depth = 0
    for index in range(start, len(text)):
        if text[index] == "[":
            depth += 1
        elif text[index] == "]":
            depth -= 1
            if depth == 0:
                return text[start:index + 1]
    return None


def best_effort_faces(text, product_count, matching_ids):
    images = [{"index": index, "faces": []} for index in range(1, product_count + 1)]
    matching = [{"id": asset_id, "faces": []} for asset_id in matching_ids]
    if not isinstance(text, str) or len(text) > 5 * 1024 * 1024:
        return {"images": images, "matching_images": matching}
    value = _json_attempts(text)
    if isinstance(value, dict):
        if isinstance(value.get("images"), list):
            for row in value["images"]:
                if isinstance(row, dict) and type(row.get("index")) is int and 1 <= row["index"] <= product_count:
                    images[row["index"] - 1]["faces"] = _valid_boxes(row.get("faces"))
        if isinstance(value.get("matching_images"), list):
            by_id = {row["id"]: row for row in matching}
            for row in value["matching_images"]:
                if isinstance(row, dict) and row.get("id") in by_id:
                    by_id[row["id"]]["faces"] = _valid_boxes(row.get("faces"))
        return {"images": images, "matching_images": matching}
    for key, rows in (("images", images), ("matching_images", matching)):
        block = _array_after(text, key)
        if not block:
            continue
        try:
            parsed = json.loads(block)
        except ValueError:
            continue
        if not isinstance(parsed, list):
            continue
        for row in parsed:
            if not isinstance(row, dict):
                continue
            if key == "images" and type(row.get("index")) is int and 1 <= row["index"] <= product_count:
                rows[row["index"] - 1]["faces"] = _valid_boxes(row.get("faces"))
            elif key == "matching_images" and row.get("id") in {item["id"] for item in rows}:
                next(item for item in rows if item["id"] == row["id"])["faces"] = _valid_boxes(row.get("faces"))
    return {"images": images, "matching_images": matching}


def materialize_images(client, run_dir: Path, state: dict, attempt: Path, value, text: str, save_json, mask_faces=False):
    from video_stage import _upload_product

    issues = []
    if not state.get("images"):
        save_json(attempt / "image-manifest.json", {"images": [], "matching_images": []})
        state["effective_images"] = []
        state["effective_product_images"] = []
        return issues
    checked_product_files(run_dir, state)
    checked_matching_files(run_dir, state)
    originals = state.get("matching_images", [])
    faces = best_effort_faces(text, len(state["images"]), [x["id"] for x in originals])
    if mask_faces and isinstance(value, dict):
        if isinstance(value.get("images"), list):
            for row in value["images"]:
                if isinstance(row, dict) and type(row.get("index")) is int and 1 <= row["index"] <= len(state["images"]):
                    faces["images"][row["index"] - 1]["faces"] = _valid_boxes(row.get("faces"))
        if isinstance(value.get("matching_images"), list):
            by_id = {row["id"]: row for row in faces["matching_images"]}
            for row in value["matching_images"]:
                if isinstance(row, dict) and row.get("id") in by_id:
                    by_id[row["id"]]["faces"] = _valid_boxes(row.get("faces"))
    effective = []
    records = []
    matching_records = []
    rows = [{**x, "id": f"product-{x['index']:02d}", "original": state["images"][x["index"] - 1]}
            for x in faces["images"]]
    rows += [{**x, "original": original["file"], "说明": original["说明"]}
             for x, original in zip(faces["matching_images"], originals)]
    for item in rows:
        source = run_dir / item["original"]
        original_hash = hashlib.sha256(source.read_bytes()).hexdigest()
        faces_for_item = item["faces"]
        chosen = source
        asset_id = item["id"]
        if mask_faces and faces_for_item and os.environ.get("ADS_SKIP_FACE_MASK") != "1":
            try:
                _upload_product(client, state["run_id"], state["session_id"], attempt.name, asset_id, source,
                                str(source.relative_to(run_dir)), expected_hash=original_hash)
                identity = {"runId": state["run_id"], "sessionId": state["session_id"], "attemptId": attempt.name, "assetId": asset_id}
                reply = client.rpc("video/mask", {**identity, "faces": faces_for_item}, channel="ads-video", timeout=90)
                chosen = attempt / "processed" / f"{asset_id}.png"
                chosen.parent.mkdir(parents=True, exist_ok=True)
                part = chosen.with_suffix(".part")
                digest = hashlib.sha256()
                offset = 0
                with part.open("wb") as stream:
                    while offset < reply["bytes"]:
                        chunk = client.rpc("video/read-mask", {**identity, "offset": offset}, channel="ads-video", timeout=60)
                        data = base64.b64decode(chunk["data"], validate=True)
                        if not data or chunk["offset"] != offset or chunk["sha256"] != reply["sha256"]:
                            raise DshError("Stage-step0 image transfer mismatch")
                        stream.write(data)
                        digest.update(data)
                        offset += len(data)
                if offset != reply["bytes"] or digest.hexdigest() != reply["sha256"]:
                    raise DshError("Stage-step0 image checksum mismatch")
                part.replace(chosen)
            except (DshError, OSError, KeyError, ValueError) as exc:
                issues.append(f"{asset_id} 未遮脸：" + str(exc))
                chosen = source
        if hashlib.sha256(source.read_bytes()).hexdigest() != original_hash:
            raise DshError("Original image changed during stage-step0 processing")
        relative = str(chosen.relative_to(run_dir))
        chosen_hash = hashlib.sha256(chosen.read_bytes()).hexdigest()
        record = {"original": item["original"], "effective": relative, "faces": faces_for_item,
                  "original_sha256": original_hash,
                  "changed": chosen_hash != original_hash, "sha256": chosen_hash}
        if "index" in item:
            effective.append(relative)
            records.append({"index": item["index"], **record})
        else:
            matching_records.append({"id": asset_id, "说明": item["说明"], "file": relative, **record})
    checked_product_files(run_dir, state)
    checked_matching_files(run_dir, state)
    save_json(attempt / "image-manifest.json", {"images": records, "matching_images": matching_records})
    state["effective_images"] = effective
    state["effective_product_images"] = records
    if originals:
        state["effective_matching_images"] = matching_records
    return issues
