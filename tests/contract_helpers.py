"""Offline contract checks used only by tests; never imported by the pipeline."""
from contracts import validate_stage_output
from lean_contracts import validate_lean_stage_output


def validate_output(stage, value, image_prompts_enabled=False, production=None, product=None,
                    writer=None, prompt_set="vip/v20261201"):
    if prompt_set in {"lean/v20261201", "lean_20261201"} and stage in {"step2", "step4"}:
        return validate_lean_stage_output(stage, value, production, writer, image_prompts_enabled)
    return validate_stage_output(stage, value, image_prompts_enabled, production, product, writer)
