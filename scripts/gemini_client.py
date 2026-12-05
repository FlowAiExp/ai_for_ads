"""Google Gemini HTTP client (modeled on ai_export_ads_video's HybridGoogleMediaProvider).

Supports:
- Direct Google AI Studio keys ("AIza..."), Vertex AI Express keys ("AQ."),
  and China-accessible Gemini relays (e.g. https://sapi.zly168.cn/v1beta).
- Multimodal image inlineData parts with automatic downscaling for oversized photos.
- Automatic candidate model fallback on 404/429/5xx and IPv4 transport retries.
"""
from __future__ import annotations

import base64
import io
import json
import os
import re
import time
from pathlib import Path
from typing import Any

try:
    import httpx
except ImportError:  # pragma: no cover - installed via requirements.txt in Docker
    httpx = None  # type: ignore

from errors import PipelineError

DEFAULT_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
DEFAULT_VL_MODEL = "gemini-3.1-pro-preview"
DEFAULT_LLM_MODEL = "gemini-3.8-flash"
MAX_VISION_EDGE = 2048
MAX_INLINE_IMAGE_BYTES = 4 * 1024 * 1024


def _sniff_mime(data: bytes, path: Path) -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    ext = path.suffix.lower()
    if ext == ".png":
        return "image/png"
    if ext == ".webp":
        return "image/webp"
    return "image/jpeg"


def _prepare_vision_image(path: Path) -> tuple[bytes, str]:
    raw = path.read_bytes()
    mime = _sniff_mime(raw, path)
    if len(raw) <= MAX_INLINE_IMAGE_BYTES:
        return raw, mime
    try:
        from PIL import Image, ImageOps

        img = Image.open(io.BytesIO(raw))
        img = ImageOps.exif_transpose(img)
        if img.mode in {"RGBA", "LA", "P"}:
            img = img.convert("RGBA")
            canvas = Image.new("RGB", img.size, (255, 255, 255))
            canvas.paste(img, mask=img.split()[-1])
            img = canvas
        else:
            img = img.convert("RGB")
        if max(img.size) > MAX_VISION_EDGE:
            ratio = MAX_VISION_EDGE / max(img.size)
            img = img.resize(
                (max(1, round(img.width * ratio)), max(1, round(img.height * ratio))),
                Image.LANCZOS,
            )
        out = io.BytesIO()
        img.save(out, format="JPEG", quality=88, optimize=True)
        return out.getvalue(), "image/jpeg"
    except Exception:
        return raw, mime


def extract_gemini_text(payload: dict[str, Any]) -> str:
    """Extract non-thought text chunks from a Gemini :generateContent response."""
    chunks: list[str] = []
    for cand in payload.get("candidates") or []:
        content = cand.get("content") or {}
        for part in content.get("parts") or []:
            if not isinstance(part, dict):
                continue
            if part.get("thought") is True:
                continue
            text = part.get("text")
            if isinstance(text, str) and text.strip():
                chunks.append(text.strip())
    return "\n".join(chunks).strip()


def extract_gemini_usage(payload: dict[str, Any]) -> dict[str, int]:
    meta = payload.get("usageMetadata") or {}
    return {
        "prompt_tokens": int(meta.get("promptTokenCount") or 0),
        "candidates_tokens": int(meta.get("candidatesTokenCount") or 0),
        "thoughts_tokens": int(meta.get("thoughtsTokenCount") or 0),
        "total_tokens": int(meta.get("totalTokenCount") or 0),
    }


def strip_json_fence(text: str) -> str:
    raw = text.strip()
    fenced = re.search(r"```(?:json)?\s*([\s\S]*?)```", raw, flags=re.IGNORECASE)
    if fenced:
        return fenced.group(1).strip()
    return raw


class GeminiClient:
    def __init__(
        self,
        api_key: str | None = None,
        base_url: str | None = None,
        proxy_url: str | None = None,
        timeout: float = 240.0,
    ):
        self.api_key = (api_key if api_key is not None else os.environ.get("GEMINI_API_KEY") or "").strip()
        if not self.api_key:
            raise PipelineError("GEMINI_API_KEY is not configured; set it in .env")
        raw_base = (base_url if base_url is not None else os.environ.get("GEMINI_BASE_URL") or "").strip().rstrip("/")
        self._is_vertex_express = (
            self.api_key.startswith("AQ.") or "aiplatform.googleapis.com" in raw_base
        )
        if self._is_vertex_express:
            if not raw_base or "generativelanguage.googleapis.com" in raw_base:
                self.base_url = "https://aiplatform.googleapis.com/v1/publishers/google"
            else:
                self.base_url = raw_base
        else:
            self.base_url = raw_base or DEFAULT_BASE_URL
        self.proxy_url = (
            proxy_url if proxy_url is not None else os.environ.get("GEMINI_PROXY_URL") or ""
        ).strip() or None
        self.timeout = timeout
        self._http = self._create_client()

    def _create_client(self):
        if httpx is None:
            raise PipelineError("httpx is required for Google Gemini API calls; pip install httpx")
        limits = httpx.Limits(max_keepalive_connections=10, max_connections=20, keepalive_expiry=15.0)
        if self.proxy_url:
            return httpx.Client(proxy=self.proxy_url, timeout=self.timeout, limits=limits, follow_redirects=True)
        has_env_proxy = any(
            (os.environ.get(k) or "").strip()
            for k in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy")
        )
        if has_env_proxy:
            return httpx.Client(timeout=self.timeout, limits=limits, follow_redirects=True)
        transport = httpx.HTTPTransport(local_address="0.0.0.0", retries=2)
        return httpx.Client(transport=transport, timeout=self.timeout, limits=limits, follow_redirects=True)

    def _reset_client(self) -> None:
        try:
            self._http.close()
        except Exception:
            pass
        self._http = self._create_client()

    def close(self) -> None:
        try:
            self._http.close()
        except Exception:
            pass

    def _model_url(self, model: str, action: str = "generateContent") -> str:
        base = self.base_url.rstrip("/")
        if base.endswith("/models"):
            return f"{base}/{model}:{action}"
        return f"{base}/models/{model}:{action}"

    def _request_with_retry(self, method: str, url: str, *, max_attempts: int = 4, **kwargs: Any) -> httpx.Response:
        last_exc: Exception | None = None
        for attempt in range(1, max_attempts + 1):
            try:
                return self._http.request(method, url, **kwargs)
            except (httpx.TransportError, OSError) as exc:
                last_exc = exc
                if attempt >= max_attempts:
                    break
                delay = min(2.0 * (2 ** (attempt - 1)), 12.0)
                self._reset_client()
                time.sleep(delay)
        raise PipelineError(f"Google Gemini network error after {max_attempts} attempts: {last_exc}")

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.api_key}",
            "x-goog-api-key": self.api_key,
            "Content-Type": "application/json",
        }

    def generate(
        self,
        *,
        model: str,
        system_instruction: str,
        user_text: str,
        images: list[Path] | None = None,
        response_json: bool = True,
        response_schema: dict[str, Any] | None = None,
        temperature: float = 0.4,
        max_output_tokens: int = 32768,
        fallback_models: list[str] | None = None,
    ) -> dict[str, Any]:
        parts: list[dict[str, Any]] = []
        for idx, img_path in enumerate(images or [], 1):
            img_bytes, mime = _prepare_vision_image(Path(img_path))
            parts.append({"text": f"[图片{idx}: {Path(img_path).name}]"})
            parts.append({"inlineData": {"mimeType": mime, "data": base64.b64encode(img_bytes).decode("ascii")}})
        parts.append({"text": user_text})

        gen_cfg: dict[str, Any] = {
            "temperature": temperature,
            "maxOutputTokens": max_output_tokens,
        }
        if response_json:
            gen_cfg["responseMimeType"] = "application/json"
            if response_schema:
                gen_cfg["responseSchema"] = response_schema

        body: dict[str, Any] = {
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": gen_cfg,
        }
        if system_instruction.strip():
            body["systemInstruction"] = {"parts": [{"text": system_instruction}]}

        candidates: list[str] = [model]
        for fb in fallback_models or []:
            if fb and fb not in candidates:
                candidates.append(fb)

        last_err: Exception | None = None
        for try_model in candidates:
            url = self._model_url(try_model, "generateContent")
            resp = self._request_with_retry("POST", url, headers=self._headers(), json=body)
            # Some third-party relays reject responseSchema with HTTP 400; retry once without it.
            if resp.status_code == 400 and response_schema and "responseSchema" in body.get("generationConfig", {}):
                fallback_body = {
                    **body,
                    "generationConfig": {k: v for k, v in gen_cfg.items() if k != "responseSchema"},
                }
                resp = self._request_with_retry("POST", url, headers=self._headers(), json=fallback_body)
            if resp.status_code in {404, 429, 500, 502, 503, 504}:
                last_err = PipelineError(
                    f"Google Gemini ({try_model}) HTTP {resp.status_code}: {resp.text[:400]}",
                    code=f"http_{resp.status_code}",
                )
                continue
            if resp.status_code >= 400:
                hint = ""
                if "User location is not supported" in resp.text:
                    hint = " [Hint: configure GEMINI_BASE_URL relay or GEMINI_PROXY_URL]"
                raise PipelineError(
                    f"Google Gemini ({try_model}) HTTP {resp.status_code}: {resp.text[:500]}{hint}",
                    code=f"http_{resp.status_code}",
                )
            try:
                payload = resp.json()
            except ValueError as exc:
                last_err = PipelineError(f"Google Gemini ({try_model}) invalid JSON response: {exc}")
                continue

            text = extract_gemini_text(payload)
            if not text:
                finish = ((payload.get("candidates") or [{}])[0]).get("finishReason")
                last_err = PipelineError(
                    f"Google Gemini ({try_model}) returned empty text (finishReason={finish})"
                )
                continue

            return {
                "model": try_model,
                "text": text,
                "usage": extract_gemini_usage(payload),
                "finish_reason": ((payload.get("candidates") or [{}])[0]).get("finishReason"),
                "raw_response": payload,
            }

        raise last_err or PipelineError(f"Google Gemini failed across models: {candidates}")

    def health(self, live: bool = False) -> dict[str, Any]:
        info = {
            "provider": "google-gemini",
            "base_url": self.base_url,
            "api_key_configured": bool(self.api_key),
            "proxy_configured": bool(self.proxy_url),
            "vl_model": os.environ.get("GEMINI_VL_MODEL") or DEFAULT_VL_MODEL,
            "llm_model": os.environ.get("GEMINI_LLM_MODEL") or DEFAULT_LLM_MODEL,
        }
        if live:
            res = self.generate(
                model=info["llm_model"],
                system_instruction="Reply with a compact JSON object.",
                user_text='Return {"ok": true}',
                response_json=True,
                temperature=0.0,
                max_output_tokens=64,
                fallback_models=[info["vl_model"]],
            )
            info["live_ok"] = True
            info["live_model"] = res["model"]
            info["live_usage"] = res["usage"]
        return info
