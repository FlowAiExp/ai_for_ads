"""Direct LLM clients for the optional non-DSH text backend.

Two providers share one interface so stage code never branches on the vendor:

- ``volcengine-ark``: OpenAI-compatible ``/chat/completions``
- ``google``: Gemini ``models/{id}:generateContent``

Both return the same dict shape: ``text``, ``usage``, ``model``, ``finish_reason``.
Images travel as base64 data URIs; the video stage keeps using TOS object URLs.
"""
from __future__ import annotations

import base64
import json
import os
import time
from pathlib import Path
from typing import Any

try:
    import httpx
except ImportError:  # pragma: no cover - httpx is a declared requirement
    httpx = None

ARK_BASE_URL = "https://ark.cn-beijing.volces.com/api/v3"
MAX_VISION_EDGE = 2048
MAX_INLINE_IMAGE_BYTES = 4 * 1024 * 1024
DEFAULT_TIMEOUT_SECONDS = 600.0
RETRYABLE_STATUS = {429, 500, 502, 503, 504}
GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
DISABLED_EFFORTS = {"off", "none", "disabled", ""}


class DirectError(RuntimeError):
    """Raised when a direct LLM request cannot produce a usable reply."""


def _sniff_mime(data: bytes, path: Path) -> str:
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:2] == b"\xff\xd8":
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    suffix = path.suffix.lower()
    return {"png": "image/png", "webp": "image/webp"}.get(suffix.lstrip("."), "image/jpeg")


def prepare_vision_image(path: Path) -> tuple[bytes, str]:
    """Downscale oversized photos so an inline request stays within provider limits."""
    raw = Path(path).read_bytes()
    mime = _sniff_mime(raw, Path(path))
    if len(raw) <= MAX_INLINE_IMAGE_BYTES:
        return raw, mime
    try:
        import io

        from PIL import Image, ImageOps

        image = ImageOps.exif_transpose(Image.open(io.BytesIO(raw)))
        if image.mode in {"RGBA", "LA", "P"}:
            image = image.convert("RGBA")
            canvas = Image.new("RGB", image.size, (255, 255, 255))
            canvas.paste(image, mask=image.split()[-1])
            image = canvas
        else:
            image = image.convert("RGB")
        if max(image.size) > MAX_VISION_EDGE:
            ratio = MAX_VISION_EDGE / max(image.size)
            image = image.resize(
                (max(1, round(image.width * ratio)), max(1, round(image.height * ratio))),
                Image.LANCZOS,
            )
        out = io.BytesIO()
        image.save(out, format="JPEG", quality=88, optimize=True)
        return out.getvalue(), "image/jpeg"
    except Exception:  # noqa: BLE001 - fall back to the original bytes
        return raw, mime


def image_data_uri(path: Path) -> str:
    raw, mime = prepare_vision_image(Path(path))
    return "data:%s;base64,%s" % (mime, base64.b64encode(raw).decode("ascii"))


def _client(timeout: float):
    if httpx is None:
        raise DirectError("httpx is required for direct model calls; pip install httpx")
    limits = httpx.Limits(max_keepalive_connections=10, max_connections=20, keepalive_expiry=15.0)
    return httpx.Client(timeout=timeout, limits=limits, follow_redirects=True)


class _BaseClient:
    provider = ""

    def __init__(self, timeout: float = DEFAULT_TIMEOUT_SECONDS):
        self.timeout = timeout
        self._http = _client(timeout)

    def close(self) -> None:
        try:
            self._http.close()
        except Exception:  # noqa: BLE001 - closing is best effort
            pass

    def _post(self, url: str, headers: dict[str, str], body: dict[str, Any], *, max_attempts: int = 4) -> dict[str, Any]:
        last_exc: Exception | None = None
        for attempt in range(1, max_attempts + 1):
            try:
                resp = self._http.post(url, headers=headers, json=body)
            except Exception as exc:  # noqa: BLE001 - transport errors are retryable
                last_exc = exc
                if attempt >= max_attempts:
                    break
                time.sleep(min(2.0 * (2 ** (attempt - 1)), 12.0))
                continue
            if resp.status_code >= 400:
                try:
                    detail = json.dumps(resp.json().get("error"), ensure_ascii=False)
                except Exception:  # noqa: BLE001
                    detail = resp.text[:300]
                # The relay occasionally drops a long generation with 5xx or rate-limits it;
                # a fresh attempt usually completes quickly, so retry before failing the stage.
                if resp.status_code in RETRYABLE_STATUS and attempt < max_attempts:
                    time.sleep(min(2.0 * (2 ** (attempt - 1)), 12.0))
                    continue
                raise DirectError("%s HTTP %d: %s" % (self.provider, resp.status_code, detail))
            return resp.json()
        raise DirectError("%s network error after %d attempts: %s" % (self.provider, max_attempts, last_exc))

    def health(self, live: bool = False) -> dict[str, Any]:  # pragma: no cover - exercised on the server
        raise NotImplementedError

    def generate(self, **kwargs: Any) -> dict[str, Any]:
        raise NotImplementedError


class ArkClient(_BaseClient):
    """Volcengine Ark, OpenAI-compatible chat completions."""

    provider = "volcengine-ark"

    def __init__(self, api_key: str | None = None, base_url: str | None = None, timeout: float = DEFAULT_TIMEOUT_SECONDS):
        self.api_key = (api_key if api_key is not None else os.environ.get("ARK_API_KEY") or "").strip()
        if not self.api_key:
            raise DirectError("ARK_API_KEY is not configured")
        super().__init__(timeout)
        self.base_url = ((base_url or os.environ.get("ARK_BASE_URL") or ARK_BASE_URL).strip()).rstrip("/")

    def health(self, live: bool = False) -> dict[str, Any]:
        info = {"provider": self.provider, "base_url": self.base_url, "api_key_configured": bool(self.api_key)}
        if live:
            reply = self.generate(
                model=os.environ.get("ARK_LLM_MODEL") or "deepseek-v4-1-flash-261017",
                system_instruction="",
                user_text="ping",
                response_json=False,
                max_output_tokens=8,
                reasoning_effort="off",
            )
            info["live"] = {"model": reply["model"], "ok": True}
        return info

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
        reasoning_effort: str = "off",
    ) -> dict[str, Any]:
        content: list[dict[str, Any]] = []
        for idx, path in enumerate(images or [], 1):
            content.append({"type": "text", "text": "[图片%d: %s]" % (idx, Path(path).name)})
            content.append({"type": "image_url", "image_url": {"url": image_data_uri(Path(path))}})
        content.append({"type": "text", "text": user_text})

        messages: list[dict[str, Any]] = []
        if system_instruction.strip():
            messages.append({"role": "system", "content": system_instruction})
        messages.append({"role": "user", "content": content})

        body: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_output_tokens,
            "thinking": {"type": "disabled" if (reasoning_effort or "").strip().lower() in DISABLED_EFFORTS else "enabled"},
        }
        if response_json:
            body["response_format"] = {"type": "json_object"}
        if (reasoning_effort or "").strip().lower() not in DISABLED_EFFORTS:
            body["reasoning_effort"] = reasoning_effort.strip().lower()

        payload = self._post(
            self.base_url + "/chat/completions",
            {"Authorization": "Bearer " + self.api_key, "Content-Type": "application/json"},
            body,
        )
        choices = payload.get("choices") or []
        if not choices:
            raise DirectError("volcengine-ark returned no choices")
        text = (choices[0].get("message") or {}).get("content") or ""
        if not text.strip():
            raise DirectError("volcengine-ark returned empty text")
        usage = payload.get("usage") or {}
        return {
            "text": text,
            "usage": {
                "prompt_tokens": int(usage.get("prompt_tokens") or 0),
                "completion_tokens": int(usage.get("completion_tokens") or 0),
                "total_tokens": int(usage.get("total_tokens") or 0),
            },
            "model": payload.get("model") or model,
            "finish_reason": choices[0].get("finish_reason"),
        }


class GeminiClient(_BaseClient):
    """Google Gemini generateContent, including vision parts."""

    provider = "google"

    def __init__(self, api_key: str | None = None, base_url: str | None = None, timeout: float = DEFAULT_TIMEOUT_SECONDS):
        self.api_key = (api_key if api_key is not None else os.environ.get("GEMINI_API_KEY") or "").strip()
        if not self.api_key:
            raise DirectError("GEMINI_API_KEY is not configured")
        super().__init__(timeout)
        self.base_url = ((base_url or os.environ.get("GEMINI_BASE_URL") or GEMINI_BASE_URL).strip()).rstrip("/")

    def _headers(self) -> dict[str, str]:
        return {"x-goog-api-key": self.api_key, "Content-Type": "application/json"}

    def _model_url(self, model: str) -> str:
        return "%s/models/%s:generateContent" % (self.base_url, model)

    def health(self, live: bool = False) -> dict[str, Any]:
        info = {"provider": self.provider, "base_url": self.base_url, "api_key_configured": bool(self.api_key)}
        if live:
            reply = self.generate(
                model=os.environ.get("GEMINI_LLM_MODEL") or "gemini-3.8-flash",
                system_instruction="",
                user_text="ping",
                response_json=False,
                max_output_tokens=8,
            )
            info["live"] = {"model": reply["model"], "ok": True}
        return info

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
        reasoning_effort: str = "off",
    ) -> dict[str, Any]:
        parts: list[dict[str, Any]] = []
        for idx, path in enumerate(images or [], 1):
            raw, mime = prepare_vision_image(Path(path))
            parts.append({"text": "[图片%d: %s]" % (idx, Path(path).name)})
            parts.append({"inlineData": {"mimeType": mime, "data": base64.b64encode(raw).decode("ascii")}})
        parts.append({"text": user_text})

        generation: dict[str, Any] = {"temperature": temperature, "maxOutputTokens": max_output_tokens}
        # Gemini 3 uses levels; current Pro/3.8 models cannot fully disable thinking.
        # https://ai.google.dev/gemini-api/docs/thinking
        effort = (reasoning_effort or "").strip().lower()
        effective_effort = effort
        if model.startswith("gemini-3"):
            if effort in DISABLED_EFFORTS:
                effective_effort = "low" if "pro" in model or model.startswith("gemini-3.8-") else "minimal"
            elif model.startswith("gemini-3-pro") and effort == "medium":
                effective_effort = "high"
            generation["thinkingConfig"] = {"thinkingLevel": effective_effort.upper()}
        if response_json:
            generation["responseMimeType"] = "application/json"
            if response_schema:
                generation["responseSchema"] = response_schema

        body: dict[str, Any] = {"contents": [{"role": "user", "parts": parts}], "generationConfig": generation}
        if system_instruction.strip():
            body["systemInstruction"] = {"parts": [{"text": system_instruction}]}

        payload = self._post(self._model_url(model), self._headers(), body)
        candidates = payload.get("candidates") or []
        if not candidates:
            raise DirectError("google returned no candidates")
        text_parts = (candidates[0].get("content") or {}).get("parts") or []
        text = "".join(part.get("text") or "" for part in text_parts if not part.get("thought"))
        if not text.strip():
            raise DirectError("google returned empty text")
        usage = payload.get("usageMetadata") or {}
        return {
            "text": text,
            "usage": {
                "prompt_tokens": int(usage.get("promptTokenCount") or 0),
                "completion_tokens": int(usage.get("candidatesTokenCount") or 0),
                "total_tokens": int(usage.get("totalTokenCount") or 0),
            },
            "model": model,
            "finish_reason": candidates[0].get("finishReason"),
            "effective_reasoning_effort": effective_effort if model.startswith("gemini-3") else None,
        }


def create_direct_client(provider: str | None = None) -> _BaseClient:
    name = (provider or os.environ.get("DIRECT_PROVIDER") or "volcengine-ark").strip().lower()
    if name in {"ark", "volcengine-ark", "volcengine"}:
        return ArkClient()
    if name == "google":
        return GeminiClient()
    raise DirectError("Unsupported direct provider: " + name)
