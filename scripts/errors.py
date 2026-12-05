"""Shared exception type for the DSH-free ai_for_ads_gemini pipeline."""
from __future__ import annotations


class PipelineError(RuntimeError):
    def __init__(self, message: str, code: str | None = None):
        super().__init__(message)
        self.code = code


# Backwards-compatible alias for helper modules (production, matching, contracts, video_stage)
DshError = PipelineError
