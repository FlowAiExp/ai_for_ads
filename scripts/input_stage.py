"""Stage 00: materialize one effective image per customer image."""
from __future__ import annotations

import base64
import hashlib
from pathlib import Path

from dsh_web import DshError
from video_stage import _upload_product


def validate_face_result(value, count):
    if not isinstance(value, dict) or set(value) != {"images"} or not isinstance(value["images"], list):
        raise DshError("Stage 00 must return an images list")
    if [item.get("index") for item in value["images"] if isinstance(item, dict)] != list(range(1, count + 1)):
        raise DshError("Stage 00 must return every image once in original order")
    for item in value["images"]:
        faces = item.get("faces")
        if not isinstance(faces, list) or len(faces) > 20:
            raise DshError("Invalid stage-00 face list")
        for box in faces:
            if (not isinstance(box, list) or len(box) != 4 or
                any(type(n) is not int or n < 0 or n > 1000 for n in box) or
                box[0] >= box[2] or box[1] >= box[3]):
                raise DshError("Invalid stage-00 face box")


def materialize_images(client, run_dir: Path, state: dict, attempt: Path, value: dict, save_json):
    validate_face_result(value, len(state["images"]))
    effective = []
    records = []
    for item in value["images"]:
        index = item["index"]
        source = run_dir / state["images"][index - 1]
        faces = item["faces"]
        chosen = source
        if faces:
            asset_id = f"product-{index:02d}"
            _upload_product(client, state["run_id"], state["session_id"], attempt.name, asset_id, source,
                            str(source.relative_to(run_dir)))
            identity = {"runId": state["run_id"], "sessionId": state["session_id"], "attemptId": attempt.name, "assetId": asset_id}
            reply = client.rpc("video/mask", {**identity, "faces": faces}, channel="ads-video", timeout=90)
            chosen = attempt / "processed" / f"{asset_id}.png"
            chosen.parent.mkdir(exist_ok=True)
            part = chosen.with_suffix(".part")
            digest = hashlib.sha256()
            offset = 0
            with part.open("wb") as stream:
                while offset < reply["bytes"]:
                    chunk = client.rpc("video/read-mask", {**identity, "offset": offset}, channel="ads-video", timeout=60)
                    data = base64.b64decode(chunk["data"], validate=True)
                    if not data or chunk["offset"] != offset or chunk["sha256"] != reply["sha256"]:
                        raise DshError("Stage-00 image transfer mismatch")
                    stream.write(data)
                    digest.update(data)
                    offset += len(data)
            if offset != reply["bytes"] or digest.hexdigest() != reply["sha256"]:
                raise DshError("Stage-00 image checksum mismatch")
            part.replace(chosen)
        relative = str(chosen.relative_to(run_dir))
        effective.append(relative)
        records.append({"index": index, "original": state["images"][index - 1], "effective": relative,
                        "faces": faces, "changed": bool(faces), "sha256": hashlib.sha256(chosen.read_bytes()).hexdigest()})
    save_json(attempt / "image-manifest.json", {"images": records})
    state["effective_images"] = effective
