"""Direct (non-DSH) text stage execution.

Shares PE files, payload assembly, contracts and on-disk artifacts with the DSH
path; only the "hand the prompt to a model and read the reply" part differs.
Currently covers step0 and step1; step2/step4/review still run through DSH.
"""
from __future__ import annotations

import hashlib
import json
import uuid
from pathlib import Path

import run_pipeline as rp
from direct_llm import create_direct_client
from yy_video import file_lock

SUPPORTED_STAGES = ("step0", "step1")


def _materialize_images_local(run_dir: Path, state: dict, attempt: Path) -> None:
    """Record which images later stages may read, without any upload step.

    The DSH path uploads originals to the server so the agent can open them; the
    direct path keeps local files and only snapshots their hashes.
    """
    images = list(state.get("images") or [])
    matching = list(state.get("matching_images") or [])
    manifest = {
        "images": [
            {"index": idx, "file": name, "sha256": hashlib.sha256((run_dir / name).read_bytes()).hexdigest()}
            for idx, name in enumerate(images, 1)
        ],
        "matching_images": [
            {"id": row["id"], "file": row["file"],
             "sha256": hashlib.sha256((run_dir / row["file"]).read_bytes()).hexdigest()}
            for row in matching
        ],
    }
    rp.save_json(attempt / "image-manifest.json", manifest)
    state["effective_images"] = images
    state["effective_product_images"] = images
    state["effective_matching_images"] = matching


def run_direct_stage(run_dir: Path, state: dict, stage: str, save_json=rp.save_json) -> None:
    if stage not in SUPPORTED_STAGES:
        raise rp.DshError(
            "direct 后端暂只支持 step0/step1；" + stage + " 仍请使用 DSH 后端"
        )

    rp.require_previous(state, stage)
    rp.require_unsubmitted_text(state, stage)
    if any(key > stage for key in state["steps"]):
        raise rp.DshError("Later stages already exist; initialize a new run for upstream revisions")
    rp.checked_product_files(run_dir, state, require_effective=stage == "step1")

    selection = rp.model_for_stage(state, stage)
    original = rp.read_json(run_dir / "input.json")
    results = {
        key: rp.load_result(run_dir, item)
        for key, item in state["steps"].items()
        if item.get("status") == "completed" and item.get("result")
    }
    payload = rp.stage_input(
        stage, original, results, rp.matching_input(state),
        mode=rp.run_mode(state), rules=state.get("production_rules", "legacy-ten"),
    )
    prompt = rp.stage_prompt_file(state, stage).read_text(encoding="utf-8")

    with file_lock(run_dir / ".lock"):
        attempt = run_dir / "attempts" / (stage + "-direct-" + uuid.uuid4().hex[:10])
        attempt.mkdir(parents=True)
        (attempt / "system.md").write_text(prompt, encoding="utf-8")
        save_json(attempt / "input.json", payload)

        user_text = json.dumps(payload, ensure_ascii=False)
        images: list[Path] = []
        if stage in {"step0", "step1"}:
            if stage == "step1":
                if len(state.get("effective_images", [])) != len(state.get("images", [])):
                    raise rp.DshError("step0 has no complete effective image list")
                names = state.get("effective_images", state.get("images", []))
            else:
                names = state.get("images", [])
            if stage == "step0":
                user_text += "\n原始图片编号与文件名：" + json.dumps(
                    [{"index": i, "filename": Path(name).name} for i, name in enumerate(names, 1)],
                    ensure_ascii=False,
                )
            images = [run_dir / name for name in names]
            matching = state.get("matching_images", []) if stage == "step0" else state.get("effective_matching_images", [])
            if stage == "step0" and matching:
                user_text += "\n以下为搭配参考图，不是售卖商品图；顺序：" + json.dumps(
                    rp.matching_input(state), ensure_ascii=False
                )
                images += [run_dir / row["file"] for row in matching]

        step = {
            "status": "submission-unknown",
            "attempt": str(attempt.relative_to(run_dir)),
            "model_selection": selection,
        }
        state["steps"][stage] = step
        save_json(run_dir / "state.json", state)

        client = create_direct_client(selection.get("provider"))
        try:
            reply = client.generate(
                model=selection["model"],
                system_instruction=prompt,
                user_text=user_text,
                images=images,
                response_json=True,
                temperature=0.3 if stage in {"step0", "step1"} else 0.5,
                max_output_tokens=32768,
                reasoning_effort=selection.get("reasoning_effort", "off"),
            )
        finally:
            client.close()

        save_json(attempt / "model.json", {
            "provider": selection.get("provider"),
            "model": selection["model"],
            "reasoning_effort": selection.get("reasoning_effort"),
            "used_model": reply.get("model"),
            "usage": reply.get("usage"),
            "finish_reason": reply.get("finish_reason"),
        })
        text = reply["text"]
        (attempt / "raw.txt").write_text(text, encoding="utf-8")
        step["finish_reason"] = reply.get("finish_reason")

        value, issues = rp.inspect_text(run_dir, state, stage, text)
        step["issues"] = list(dict.fromkeys([*issues, *step.get("issues", [])]))
        if value is None:
            result_path = attempt / "result.txt"
            result_path.write_text(text, encoding="utf-8")
            step["result"] = str(result_path.relative_to(run_dir))
        else:
            save_json(attempt / "result.json", value)
            step["result"] = str((attempt / "result.json").relative_to(run_dir))
            if value.get("状态") == "不正常":
                step["issues"].append("模型返回不正常状态；保留原稿供后续和日志核对")
        step["status"] = "completed"

        if stage == "step0":
            _materialize_images_local(run_dir, state, attempt)

        save_json(run_dir / "state.json", state)
        print("阶段 %s 已完成（direct / %s / %s）" % (stage, selection.get("provider"), reply.get("model")), flush=True)
