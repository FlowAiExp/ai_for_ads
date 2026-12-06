"""Direct (non-DSH) text stage execution.

Shares PE files, payload assembly, contracts and on-disk artifacts with the DSH
path; only "hand the prompt to a model and read the reply" differs. Skill and
reference profiles that DSH reads through tools are injected as prompt text.

Scope: text stages only (step0/1/2/review/4/5). Video stays on the YY route — its
prepare/submit/collect already upload to TOS and reference public URLs without
DSH. Ark Seedance video needs the DSH plugin and is intentionally unsupported on
this backend; run_pipeline rejects that combination at init time.
"""
from __future__ import annotations

import hashlib
import json
import uuid
from pathlib import Path

import run_pipeline as rp
from direct_llm import DirectError, create_direct_client
from skill_loader import load_stage_skills

SUPPORTED_STAGES = ("step0", "step1", "step2", "step4", "step5")

STEP4_CLOSING = (
    "请严格遵循系统指令第五节「输出要求」，**只输出**包含以下两个键的合法 JSON 对象"
    "（严禁输出 `状态`、`共用设定`、`口播全文与配时`、`分镜导演稿`、`客户要求与配时校核` 等其他顶层键）：\n"
    '1. `"详细分镜剧本"`：完整的精简 Markdown 字符串，以 `### 全片设定` 开头，随后按镜号输出 '
    "`### 镜头01｜0.00–实际结束秒｜镜头作用`，每镜恰好只写 `- 画面：`、`- 台词：`、`- 拍摄：` 三个一级列表项；\n"
    '2. `"创作资产补充建议"`：数组（无补充建议时输出 `[]`）。'
)
DEFAULT_CLOSING = "请严格遵循系统指令，直接输出本阶段要求的 JSON 对象。"
STEP5_CLOSING = (
    "请严格遵循系统指令，**只输出**包含 `详细分镜剧本` 和 `重做反馈落实情况` 两个键的合法 JSON 对象；"
    "前者是完整 Markdown 字符串，后者按反馈逐条写处理结果。"
)


def _materialize_images_local(run_dir: Path, state: dict, attempt: Path) -> None:
    """Record which images later stages may read, without any upload step."""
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


def _skill_context(run_dir: Path, state: dict, stage: str) -> str:
    """Profile text DSH would have read with tools, injected for direct calls."""
    if stage not in {"step2", "step4"}:
        return ""
    prompt_set = str(state.get("prompt_set") or "anchor/lean/v20261201")
    lean = "lean" in prompt_set
    include_host = (state.get("stage_chain") or {}).get("mode") != "enhance"
    return load_stage_skills(
        rp.ROOT, stage, state.get("selection") or {}, include_host=include_host, lean=lean
    )


def _compose_user_text(payload: dict, skill_context: str, stage: str) -> str:
    parts = []
    if skill_context:
        parts.append(skill_context)
    parts.append(
        "## 本阶段业务输入（JSON）\n\n```json\n"
        + json.dumps(payload, ensure_ascii=False, indent=2)
        + "\n```\n\n"
        + (STEP4_CLOSING if stage == "step4" else STEP5_CLOSING if stage == "step5" else DEFAULT_CLOSING)
    )
    return "\n\n".join(parts)


def _post_process(run_dir: Path, state: dict, stage: str, step: dict, value, text: str, attempt: Path) -> None:
    """Mirror the DSH path's per-stage side effects."""
    if stage == "step0":
        _materialize_images_local(run_dir, state, attempt)
    if stage == "step2":
        original = rp.read_json(run_dir / "input.json")["制作参数"]
        mode = rp.run_mode(state)
        effective = rp.normalized_for_mode(original, mode, state.get("production_rules", "legacy-ten"))
        if isinstance(value, dict) and isinstance(value.get("制作参数调整"), dict):
            try:
                effective = rp.effective_for_mode(
                    original, value["制作参数调整"], mode, state.get("production_rules", "legacy-ten")
                )
            except (rp.DshError, KeyError, TypeError, ValueError) as exc:
                step["issues"].append("制作参数调整未采用：" + str(exc))
        rp.save_json(attempt / "effective-production.json", effective)
        step["effective_production"] = str((attempt / "effective-production.json").relative_to(run_dir))
    if stage in {"step4", "step5"} and isinstance(value, dict):
        document = value.get("详细分镜剧本")
        if isinstance(document, str) and document.strip():
            (attempt / "director.md").write_text(rp.unescape_text(document), encoding="utf-8")
        if stage == "step5":
            state["redo_revision"] = int(state.get("redo_revision", 0)) + 1
            step["revision"] = state["redo_revision"]


def run_direct_stage(run_dir: Path, state: dict, stage: str, save_json=rp.save_json) -> None:
    if stage not in SUPPORTED_STAGES:
        raise rp.DshError("direct 后端暂不支持该阶段：" + stage)

    if stage == "step5":
        if (state.get("stage_chain") or {}).get("redo") != "step5":
            raise rp.DshError("This prompt set has no step5 redo stage")
        feedback = state.get("redo_feedback") or rp.read_json(run_dir / "input.json").get("重做反馈")
        if not isinstance(feedback, str) or not feedback.strip():
            raise rp.DshError("step5 requires a non-empty 重做反馈；用 --feedback 传入")
        state["redo_feedback"] = feedback.strip()
        if state["steps"].get("step4", {}).get("status") != "completed":
            raise rp.DshError("step5 requires a completed step4 director script")
        pending = state["steps"].get("step5") or {}
        if pending.get("status") in {"submitted", "submission-unknown"}:
            raise rp.DshError("上一次 step5 可能仍在运行；先 collect step5，不要重提")
    rp.require_previous(state, stage)
    if stage != "step5":
        rp.require_unsubmitted_text(state, stage)
    if stage == "step5" and state["steps"].get("step5"):
        state.setdefault("redo_history", []).append(dict(state["steps"]["step5"]))
    if stage != "step5" and any(key > stage for key in state["steps"]):
        raise rp.DshError("Later stages already exist; initialize a new run for upstream revisions")
    rp.checked_product_files(run_dir, state, require_effective=stage == "step1")

    selection = rp.model_for_stage(state, stage)
    payload = rp.build_stage_payload(run_dir, state, stage)
    prompt = rp.stage_prompt_file(state, stage).read_text(encoding="utf-8")
    skill_context = _skill_context(run_dir, state, stage)

    attempt = run_dir / "attempts" / (stage + "-direct-" + uuid.uuid4().hex[:10])
    attempt.mkdir(parents=True)
    (attempt / "system.md").write_text(prompt, encoding="utf-8")
    if skill_context:
        (attempt / "skill-context.md").write_text(skill_context, encoding="utf-8")
    save_json(attempt / "input.json", payload)

    user_text = _compose_user_text(payload, skill_context, stage)
    images: list[Path] = []
    if stage == "step0":
        names = state.get("images", [])
        user_text += "\n原始图片编号与文件名：" + json.dumps(
            [{"index": i, "filename": Path(name).name} for i, name in enumerate(names, 1)],
            ensure_ascii=False,
        )
        images = [run_dir / name for name in names]
        matching = state.get("matching_images", [])
        if matching:
            user_text += "\n以下为搭配参考图，不是售卖商品图；顺序：" + json.dumps(
                rp.matching_input(state), ensure_ascii=False
            )
            images += [run_dir / row["file"] for row in matching]
    elif stage == "step1":
        if len(state.get("effective_images", [])) != len(state.get("images", [])):
            raise rp.DshError("step0 has no complete effective image list")
        images = [run_dir / name for name in state.get("effective_images", [])]
        images += [run_dir / row["file"] for row in state.get("effective_matching_images", [])]

    step = {
        "status": "submission-unknown",
        "attempt": str(attempt.relative_to(run_dir)),
        "model_selection": selection,
    }
    if skill_context:
        step["skill_context"] = [line for line in skill_context.splitlines() if line.startswith("### ")][:8]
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

    try:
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
        _post_process(run_dir, state, stage, step, value, text, attempt)
        if stage == "step2" and rp.review_enabled(state, stage):
            save_json(run_dir / "state.json", state)
            run_direct_review(run_dir, state, stage, save_json)
            return
    except rp.DshError as exc:
        step["status"] = "failed"
        step["error"] = str(exc)
        save_json(run_dir / "state.json", state)
        raise
    save_json(run_dir / "state.json", state)
    print("阶段 %s 已完成（direct / %s / %s）" % (stage, selection.get("provider"), reply.get("model")), flush=True)


def run_direct_review(run_dir: Path, state: dict, stage: str, save_json=rp.save_json) -> None:
    """One review turn for the given stage, mirroring submit_review's artifacts."""
    step = state["steps"][stage]
    if step.get("review", {}).get("status") == "completed":
        print("阶段 %s 的审修已完成，跳过" % stage, flush=True)
        return
    prompt_dir = rp.prompt_dir_for(state)
    prompt_name = rp.step3_prompt_name(prompt_dir)
    if not prompt_name:
        raise rp.DshError("缺少审修提示词：" + str(prompt_dir / rp.STEP3_PROMPT_NAMES[0]))
    prompt_path = prompt_dir / prompt_name
    prompt = prompt_path.read_text(encoding="utf-8")
    payload = rp.review_input(run_dir, state, stage)
    review_dir = run_dir / step["attempt"] / "review"
    review_dir.mkdir(parents=True, exist_ok=True)
    save_json(review_dir / "input.json", payload)
    (review_dir / "system.md").write_text(prompt, encoding="utf-8")

    selection = rp.model_for_stage(state, "review")
    user_text = (
        "## 待审修稿件与核对依据（JSON）\n\n```json\n"
        + json.dumps(payload, ensure_ascii=False, indent=2)
        + "\n```\n\n请按审修指令审核并直接输出修订后的完整 JSON 稿件。"
    )
    client = create_direct_client(selection.get("provider"))
    try:
        reply = client.generate(
            model=selection["model"],
            system_instruction=prompt,
            user_text=user_text,
            response_json=True,
            temperature=0.2,
            max_output_tokens=32768,
            reasoning_effort=selection.get("reasoning_effort", "off"),
        )
    except DirectError as exc:
        # Mirrors the DSH path: a failed review keeps the draft instead of killing the run.
        step["review"] = {"status": "completed", "error": "审修请求失败，保留初稿：" + str(exc)}
        save_json(run_dir / "state.json", state)
        print(step["review"]["error"], flush=True)
        return
    finally:
        client.close()

    text = reply["text"]
    if not text.strip():
        step["review"] = {"status": "completed", "error": "审修返回空文本，保留初稿"}
        save_json(run_dir / "state.json", state)
        print(step["review"]["error"], flush=True)
        return
    try:
        rp.strict_json(text)
    except rp.DshError as exc:
        step["review"] = {"status": "completed", "error": "审修未返回 JSON，保留初稿：" + str(exc)}
        (review_dir / "raw.txt").write_text(text, encoding="utf-8")
        save_json(run_dir / "state.json", state)
        print(step["review"]["error"], flush=True)
        return
    (review_dir / "raw.txt").write_text(text, encoding="utf-8")
    save_json(review_dir / "model.json", {
        "provider": selection.get("provider"),
        "model": selection["model"],
        "used_model": reply.get("model"),
        "usage": reply.get("usage"),
        "finish_reason": reply.get("finish_reason"),
    })
    rp.adopt_text(run_dir, state, stage, text)
    step["review"] = {
        "status": "completed",
        "attempt": str(review_dir.relative_to(run_dir)),
        "model": reply.get("model"),
        "usage": reply.get("usage"),
        "finish_reason": reply.get("finish_reason"),
    }
    save_json(run_dir / "state.json", state)
    print("阶段 %s 已完成一次审修（direct / %s）" % (stage, reply.get("model")), flush=True)
