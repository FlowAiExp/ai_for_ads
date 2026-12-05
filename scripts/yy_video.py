"""Yingyue (YY) video route.

The YY route is a standalone direct HTTPS provider route.  It does not use
DSH; local files are uploaded to TOS (images carrying EXIF/ICC are normalised
once, other files keep their bytes) and sent as public direct links or
24-hour presigned URLs.  Use ``--inline`` only for an explicit data-URI
fallback.  Each model in ``config/yy/models.json`` carries its own allowed
durations, resolution, reference limits and price.

``prepare`` only validates and writes the request.  ``submit`` creates a paid
task and returns its id.  ``status`` and ``collect`` resume that task later;
they never create another generation.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import fcntl
from contextlib import contextmanager
import io
import json
import mimetypes
import os
import re
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from urllib import error, request

try:  # imported as scripts.yy_video from tests, or directly as a CLI script
    from scripts import sync_assets as _tos
except ImportError:  # pragma: no cover - direct script execution
    import sync_assets as _tos

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_RUNS = Path(os.environ["RUNS_DIR"]).expanduser().resolve() if os.environ.get("RUNS_DIR") else ROOT / "runs"
CONFIG_FILE = ROOT / "config" / "yy" / "models.json"
DSH_ENV = (
    Path(os.environ["DSH_ENV_FILE"]).expanduser()
    if os.environ.get("DSH_ENV_FILE")
    else (
        Path(os.environ["DSH_HOME"]).expanduser() / ".env"
        if os.environ.get("DSH_HOME")
        else Path.home() / ".dsh" / ".env"
    )
)

MAX_REQUEST_BYTES = 40 * 1024 * 1024
MAX_IMAGE_BYTES = 20 * 1024 * 1024
MAX_VIDEO_BYTES = 50 * 1024 * 1024
MAX_AUDIO_BYTES = 20 * 1024 * 1024
SERVICE_TIERS = ("standard", "turbo", "max")


class YYError(RuntimeError):
    """A local validation error or an error returned by the YY API."""

    def __init__(self, message, status=None, body=None):
        super().__init__(message)
        self.status = status
        self.body = body


@dataclass(frozen=True)
class ModelSpec:
    key: str
    model_id: str
    label: str
    series: str
    aliases: tuple
    status: str
    resolution: str
    max_prompt_chars: int
    durations: tuple
    ratios: tuple
    max_images: int
    max_videos: int
    max_audios: int
    credits: int
    price_yuan: float

    def settings(self, duration, ratio, resolution=None, service_tier=None):
        if type(duration) is not int or duration not in self.durations:
            choices = f"{self.durations[0]}-{self.durations[-1]}"
            raise YYError(f"{self.key}/{self.model_id} duration must be an allowed integer ({choices}s)")
        if ratio not in self.ratios:
            raise YYError(f"{self.key}/{self.model_id} does not support ratio {ratio}")
        if resolution is not None and resolution != self.resolution:
            raise YYError(f"{self.key}/{self.model_id} is fixed to {self.resolution}; omit --resolution or pass {self.resolution}")
        if service_tier is not None and service_tier not in SERVICE_TIERS:
            raise YYError("service tier must be standard, turbo or max")
        settings = {"duration": duration, "ratio": ratio, "resolution": self.resolution}
        if service_tier is not None:
            settings["service_tier"] = service_tier
        return settings


def _read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise YYError("Cannot read " + str(path) + ": " + str(exc)) from exc


def load_config(root: Path = ROOT):
    path = root / "config" / "yy" / "models.json"
    value = _read_json(path)
    if not isinstance(value, dict) or not isinstance(value.get("models"), dict) or not value["models"]:
        raise YYError("config/yy/models.json must contain a non-empty models object")
    if not isinstance(value.get("base_url"), str) or not value["base_url"].startswith("https://"):
        raise YYError("config/yy/models.json base_url must use HTTPS")
    seen_ids = set()
    for family, group in value["models"].items():
        if not isinstance(family, str) or not re.fullmatch(r"[A-Za-z0-9._-]+", family):
            raise YYError("Invalid YY model family: " + str(family))
        if not isinstance(group, dict) or not isinstance(group.get("variants"), list) or not group["variants"]:
            raise YYError("YY model family " + family + " needs a non-empty variants list")
        family_default = group.get("default_variant")
        if family_default and not any(row.get("id") == family_default for row in group["variants"]):
            raise YYError("YY model family " + family + " has an unknown default_variant")
        for row in group["variants"]:
            if not isinstance(row, dict) or not isinstance(row.get("id"), str):
                raise YYError("YY model " + family + " needs a variant id")
            model_id = row["id"]
            if model_id in seen_ids:
                raise YYError("Duplicate YY model id: " + model_id)
            seen_ids.add(model_id)
            if row.get("status") not in {"available", "unavailable"}:
                raise YYError("YY model " + model_id + " has invalid status")
            if not row.get("resolution"):
                raise YYError("YY model " + model_id + " needs resolution")
            if type(row.get("max_prompt_chars")) is not int or row["max_prompt_chars"] <= 0:
                raise YYError("YY model " + model_id + " has invalid max_prompt_chars")
            for field in ("durations", "ratios"):
                if not isinstance(row.get(field), list) or not row[field]:
                    raise YYError(f"YY model {model_id} needs a non-empty {field} list")
            for field in ("max_images", "max_videos", "max_audios"):
                if type(row.get(field)) is not int or row[field] < 0:
                    raise YYError(f"YY model {model_id} has invalid {field}")
            if not isinstance(row.get("price_yuan"), (int, float)) or row["price_yuan"] <= 0:
                raise YYError("YY model " + model_id + " has invalid price_yuan")
    default_variant = value.get("default_variant")
    if default_variant and default_variant not in seen_ids:
        raise YYError("default_variant does not name a configured id: " + default_variant)
    return value


def _spec_from_variant(family: str, group: dict, row: dict) -> ModelSpec:
    return ModelSpec(
        key=family,
        model_id=str(row["id"]),
        label=str(row.get("label") or row["id"]),
        series=str(group.get("label") or family),
        aliases=tuple(str(x) for x in row.get("aliases") or []),
        status=str(row["status"]),
        resolution=str(row["resolution"]),
        max_prompt_chars=int(row["max_prompt_chars"]),
        durations=tuple(int(x) for x in row["durations"]),
        ratios=tuple(str(x) for x in row["ratios"]),
        max_images=int(row["max_images"]),
        max_videos=int(row["max_videos"]),
        max_audios=int(row["max_audios"]),
        credits=int(round(float(row["price_yuan"]) * 10)),
        price_yuan=float(row["price_yuan"]),
    )


def resolve_model(config: dict, name: str | None = None) -> ModelSpec:
    wanted = (name or config.get("default_variant") or config.get("default_model") or "").strip()
    if not wanted:
        raise YYError("Choose a YY model or set default_model/default_variant")
    variants = []
    for family, group in config["models"].items():
        for row in group["variants"]:
            variants.append((family, group, row))
    exact = [(f, g, r) for f, g, r in variants
             if wanted in {r["id"], r.get("label"), *(r.get("aliases") or [])}]
    if len(exact) == 1:
        family, group, row = exact[0]
        if row["status"] != "available":
            raise YYError(f"{row['id']} is currently unavailable")
        return _spec_from_variant(family, group, row)
    if len(exact) > 1:
        raise YYError("Ambiguous YY model id: " + wanted)
    families = [(f, g) for f, g in config["models"].items()
                if wanted in {f, g.get("label")}]
    if len(families) != 1:
        names = ", ".join(config["models"])
        raise YYError(f"Unknown or ambiguous YY model {wanted!r}; choose one of: {names}")
    family, group = families[0]
    preferred = group.get("default_variant")
    candidates = [r for r in group["variants"] if r["status"] == "available"]
    if preferred:
        candidates = sorted(candidates, key=lambda r: r["id"] != preferred)
    if not candidates:
        raise YYError("No available variant for YY model family " + family)
    return _spec_from_variant(family, group, candidates[0])

_CANONICAL_EXT = {
    "image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp",
    "audio/wav": ".wav", "audio/mpeg": ".mp3", "audio/mp4": ".m4a",
    "audio/aac": ".aac", "audio/ogg": ".ogg",
    "video/mp4": ".mp4", "video/quicktime": ".mov", "video/webm": ".webm",
}


def _sniff_mime(data: bytes):
    """Detect the real media type from bytes; file extensions are not trusted."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return "audio/wav"
    if data[:4] == b"\x1aE\xdf\xa3":
        return "video/webm"
    if data[4:8] == b"ftyp":
        return "video/quicktime" if data[8:12] == b"qt  " else "video/mp4"
    return None


def _mime_compatible(stored, expected: str) -> bool:
    if not isinstance(stored, str):
        return False
    value = stored.split(";")[0].strip().lower()
    if value == expected:
        return True
    aliases = {("image/jpg", "image/jpeg")}
    return (value, expected) in aliases


def _local_reference(value: str, kind: str):
    path = Path(value).expanduser()
    if not path.is_file():
        raise YYError("YY reference does not exist: " + value)
    data = path.read_bytes()
    if not data:
        raise YYError("YY reference is empty: " + value)
    guessed, _ = mimetypes.guess_type(path.name)
    mime = _sniff_mime(data) or (guessed or "").lower()
    if path.suffix.lower() == ".wav" and mime in {"", "audio/x-wav"}:
        # Python's mimetypes returns audio/x-wav on macOS; YY requires audio/wav.
        mime = "audio/wav"
    limits = {"image": MAX_IMAGE_BYTES, "video": MAX_VIDEO_BYTES, "audio": MAX_AUDIO_BYTES}
    if len(data) > limits[kind]:
        raise YYError(f"YY {kind} reference exceeds {limits[kind] // (1024 * 1024)} MB: {value}")
    allowed = {
        "image": {"image/jpeg", "image/png", "image/webp"},
        "video": {"video/mp4", "video/quicktime", "video/webm"},
        "audio": {"audio/mpeg", "audio/wav", "audio/x-wav", "audio/mp4", "audio/aac", "audio/ogg"},
    }
    if mime not in allowed[kind]:
        raise YYError(f"Unsupported YY {kind} file type: {path.name} ({mime or 'unknown'})")
    return path, mime, data


def _data_uri(value: str, kind: str) -> str:
    """Return an HTTPS URL/data URI, converting a local file when needed."""
    if value.startswith("https://"):
        return value
    if value.startswith("http://"):
        raise YYError("YY references must use HTTPS, a data URI or a local file")
    if value.startswith("data:"):
        if not re.match(r"^data:(image|video|audio)/[^;]+;base64,", value):
            raise YYError("YY data URI must contain an image/video/audio MIME type and base64 data")
        return value
    path, mime, data = _local_reference(value, kind)
    return "data:" + mime + ";base64," + base64.b64encode(data).decode("ascii")


INDEX_FILE = (
    Path(os.environ["ASSETS_CACHE_DIR"]).expanduser() / "index.json"
    if os.environ.get("ASSETS_CACHE_DIR")
    else ROOT / ".local" / "assets" / "index.json"
)


def _clean_image(data: bytes, quality: int = 95, max_edge: int = 4096, min_edge: int = 512):
    """Return bytes YY accepts: EXIF/ICC-free sRGB JPEG, and no oversized edges.

    YY rejects otherwise valid JPEG/PNG references that carry EXIF or an ICC
    profile ("参考图内容无效"), and its Seedance backend only accepts images
    whose width and height stay within 300-6000 px; a 6144px room photo is over it.  Files without metadata and
    within ``max_edge`` are returned unchanged so their bytes are not re-encoded.
    """
    try:
        from PIL import Image, ImageCms, ImageOps
    except ImportError as exc:  # pragma: no cover - Pillow ships with the client
        raise YYError("Pillow is required to normalise reference metadata") from exc
    try:
        image = Image.open(io.BytesIO(data))
        image.load()
    except Exception as exc:
        raise YYError("Cannot decode image for YY: " + str(exc)) from exc
    metadata = bool(image.getexif()) or bool(image.info.get("icc_profile"))
    oversized = max(image.size) > max_edge
    undersized = min(image.size) < min_edge
    progressive = bool(image.info.get("progressive"))
    if (not metadata and not oversized and not undersized and not progressive
            and image.format in {"JPEG", "PNG", "WEBP"} and image.mode in {"RGB", "RGBA"}):
        return data
    image = ImageOps.exif_transpose(image)
    profile = image.info.get("icc_profile")
    if profile:
        try:
            source = ImageCms.ImageCmsProfile(io.BytesIO(profile))
            description = (ImageCms.getProfileDescription(source) or "").lower()
            if "srgb" not in description:
                image = ImageCms.profileToProfile(image, source, ImageCms.createProfile("sRGB"),
                                                  outputMode="RGB")
        except Exception:
            pass  # dropping an unreadable profile is safer than guessing its space
    if image.mode in {"RGBA", "LA", "P"}:
        image = image.convert("RGBA")
        canvas = Image.new("RGB", image.size, (255, 255, 255))
        canvas.paste(image, mask=image.split()[-1])
        image = canvas
    else:
        image = image.convert("RGB")
    if max(image.size) > max_edge:
        ratio = max_edge / max(image.size)
        size = (max(1, round(image.width * ratio)), max(1, round(image.height * ratio)))
        image = image.resize(size, Image.LANCZOS)
    elif min(image.size) < min_edge:
        ratio = min_edge / min(image.size)
        size = (round(image.width * ratio), round(image.height * ratio))
        image = image.resize(size, Image.LANCZOS)
    output = io.BytesIO()
    image.save(output, format="JPEG", quality=quality, optimize=True)
    return output.getvalue()


class TosStore:
    """Resolve local references to TOS objects and presign their URLs.

    A reference whose bytes already exist on TOS is not uploaded again: the
    skill manifest's ``tos_key`` or the shared SHA256 index gives the object key,
    a HEAD request verifies its length, and only the URL is presigned.  New
    bytes are uploaded once under the same content-addressed prefix the DSH
    plugin and ``sync_assets.py`` use, then recorded in the index.
    """

    def __init__(self, bucket: str, expires: int = 86400, index_file: Path | None = None, public_read: bool = False,
                 clean_metadata: bool = False, jpeg_quality: int = 95, max_edge: int = 4096,
                 min_edge: int = 512):
        if not isinstance(bucket, str) or not bucket.strip():
            raise YYError("YY TOS mode needs a bucket in config/yy/models.json")
        if type(expires) is not int or not 1 <= expires <= 7 * 86400:
            raise YYError("YY TOS URL expiry must be between 1 and 604800 seconds")
        self.bucket = bucket.strip()
        self.expires = expires
        self.index_file = Path(index_file) if index_file is not None else INDEX_FILE
        if type(jpeg_quality) is not int or not 60 <= jpeg_quality <= 100:
            raise YYError("YY JPEG quality must be an integer between 60 and 100")
        if type(max_edge) is not int or not 300 <= max_edge <= 6000:
            raise YYError("YY reference max edge must be an integer between 300 and 6000")
        if type(min_edge) is not int or not 1 <= min_edge <= max_edge:
            raise YYError("YY reference min edge must be a positive integer no larger than max_edge")
        self.public_read = bool(public_read)
        self.clean_metadata = bool(clean_metadata)
        self.jpeg_quality = jpeg_quality
        self.max_edge = max_edge
        self.min_edge = min_edge
        self.clean_cache_file = (Path(index_file).parent if index_file is not None else INDEX_FILE.parent) / "yy-clean.json"
        self._credentials = None

    def _auth(self):
        if self._credentials is None:
            try:
                self._credentials = _tos.load_credentials()
            except Exception as exc:
                raise YYError("TOS credentials are not configured: " + str(exc)) from exc
        return self._credentials

    def _index(self) -> dict:
        try:
            data = json.loads(self.index_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"schema_version": 1, "objects": {}}
        if not isinstance(data, dict) or not isinstance(data.get("objects"), dict):
            return {"schema_version": 1, "objects": {}}
        return data

    def _clean_cache(self) -> dict:
        try:
            data = json.loads(self.clean_cache_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"schema_version": 1, "objects": {}}
        if not isinstance(data, dict) or not isinstance(data.get("objects"), dict):
            return {"schema_version": 1, "objects": {}}
        return data

    def _cached_clean(self, original: str):
        row = self._clean_cache()["objects"].get(original)
        if (isinstance(row, dict) and row.get("quality") == self.jpeg_quality
                and row.get("edge") == self.max_edge
                and row.get("min_edge") == self.min_edge
                and isinstance(row.get("key"), str) and row["key"]):
            return row
        return None

    def _remember_clean(self, original: str, key: str, size: int, mime: str) -> None:
        data = self._clean_cache()
        data["objects"][original] = {"key": key, "bytes": size, "mime": mime,
                                     "quality": self.jpeg_quality, "edge": self.max_edge,
                                     "min_edge": self.min_edge}
        try:
            self.clean_cache_file.parent.mkdir(parents=True, exist_ok=True)
            self.clean_cache_file.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        except OSError as exc:
            raise YYError("Cannot record the cleaned-image cache: " + str(exc)) from exc

    def _remember(self, key: str, digest: str, size: int) -> None:
        data = self._index()
        data["objects"][digest] = {"sha256": digest, "tos_uri": f"tos://{self.bucket}/{key}", "bytes": size}
        try:
            self.index_file.parent.mkdir(parents=True, exist_ok=True)
            self.index_file.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        except OSError as exc:
            raise YYError("Cannot record the TOS index entry: " + str(exc)) from exc

    def _cached_key(self, digest: str, size: int) -> str | None:
        row = self._index()["objects"].get(digest)
        if not isinstance(row, dict) or row.get("bytes") != size:
            return None
        uri = row.get("tos_uri")
        prefix = f"tos://{self.bucket}/"
        if not isinstance(uri, str) or not uri.startswith(prefix):
            return None
        return uri[len(prefix):]

    def _lookup(self, ak: str, sk: str, key: str):
        try:
            return _tos.head_meta(ak, sk, self.bucket, key)
        except Exception as exc:
            raise YYError(f"TOS lookup failed for {key}: {exc}") from exc

    def _object_url(self, key: str) -> str:
        host = f"{self.bucket}.{_tos.ENDPOINT.replace('https://', '').rstrip('/')}"
        return f"https://{host}{_tos.canonical_uri(key)}"

    def _link(self, ak: str, sk: str, key: str) -> str:
        if self.public_read:
            # Public objects answer both HEAD and GET without a query string;
            # YY's reference fetch fails on method-bound presigned URLs.
            return self._object_url(key)
        try:
            return _tos.presign_get_url(ak, sk, self.bucket, key, expires=self.expires)
        except Exception as exc:
            raise YYError("TOS presign failed: " + str(exc)) from exc

    def url(self, value: str, kind: str, tos_key: str | None = None) -> str:
        if not value or value.startswith(("https://", "data:")):
            return _data_uri(value, kind)
        if value.startswith("http://"):
            raise YYError("YY references must use HTTPS, a data URI or a local file")
        path, mime, data = _local_reference(value, kind)
        ak, sk = self._auth()
        original = hashlib.sha256(data).hexdigest()
        if self.clean_metadata and kind == "image":
            cached = self._cached_clean(original)
            if cached is not None:
                key = cached["key"]
                meta = self._lookup(ak, sk, key)
                if (meta is not None and meta.get("bytes") == cached.get("bytes")
                        and _mime_compatible(meta.get("content_type"), cached.get("mime") or "image/jpeg")):
                    return self._link(ak, sk, key)
            cleaned = _clean_image(data, self.jpeg_quality, self.max_edge, self.min_edge)
            if cleaned is not data:
                data = cleaned
                mime = _sniff_mime(data) or "image/jpeg"
                tos_key = None  # the manifest object still holds the dirty bytes
        digest = hashlib.sha256(data).hexdigest()
        candidates = []
        if isinstance(tos_key, str) and tos_key:
            candidates.append(tos_key)
        if not candidates:
            cached = self._cached_key(digest, len(data))
            if cached is not None:
                candidates.append(cached)
        safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", path.name) or "reference"
        canonical = _CANONICAL_EXT.get(mime)
        if canonical and not safe_name.lower().endswith(canonical):
            safe_name = re.sub(r"\.[A-Za-z0-9]+$", "", safe_name) + canonical
        for key in candidates:
            meta = self._lookup(ak, sk, key)
            if meta is None:
                break  # missing object: upload to the content-addressed key below
            size = meta.get("bytes")
            if size != len(data):
                raise YYError(f"TOS object {key} is {size} bytes but the local reference is {len(data)}")
            if not _mime_compatible(meta.get("content_type"), mime):
                break  # re-upload so the stored media type matches the real bytes
            if self.clean_metadata and kind == "image":
                self._remember_clean(original, key, len(data), mime)
            return self._link(ak, sk, key)
        key = f"ai-for-ads/assets/{digest}/{safe_name}"
        try:
            with _tos.signed_request(ak, sk, "PUT", self.bucket, key, data, mime):
                pass
        except Exception as exc:
            raise YYError("TOS upload failed: " + str(exc)) from exc
        self._remember(key, digest, len(data))
        if self.clean_metadata and kind == "image":
            self._remember_clean(original, key, len(data), mime)
        return self._link(ak, sk, key)


def _reference_parts(item):
    """Accept a plain path/URL or a mapping carrying an optional manifest key."""
    if isinstance(item, dict):
        return item.get("path", ""), item.get("tos_key")
    return item, None


def _references(values, kind, limit, tos=None):
    if len(values) > limit:
        raise YYError(f"YY {kind} references exceed the model limit ({limit})")
    refs = []
    for item in values:
        value, tos_key = _reference_parts(item)
        if tos is None:
            refs.append(_data_uri(value, kind))
        else:
            refs.append(tos.url(value, kind, tos_key=tos_key))
    return refs


def build_body(spec: ModelSpec, prompt: str, duration: int, ratio: str,
               resolution=None, service_tier=None, images=(), videos=(), audios=(), tos=None):
    if not isinstance(prompt, str) or not prompt.strip():
        raise YYError("YY prompt must not be empty")
    if len(prompt) > spec.max_prompt_chars:
        raise YYError(f"{spec.key}/{spec.model_id} prompt is {len(prompt)} characters; max is {spec.max_prompt_chars}")
    settings = spec.settings(duration, ratio, resolution, service_tier)
    body = {"model": spec.model_id, "prompt": prompt, **settings}
    image_refs = _references(images, "image", spec.max_images, tos)
    video_refs = _references(videos, "video", spec.max_videos, tos)
    audio_refs = _references(audios, "audio", spec.max_audios, tos)
    if image_refs:
        body["images"] = image_refs
    if video_refs:
        body["videos"] = video_refs
    if audio_refs:
        body["audios"] = audio_refs
    encoded = json.dumps(body, ensure_ascii=False).encode("utf-8")
    if len(encoded) > MAX_REQUEST_BYTES:
        raise YYError("YY request exceeds the 40 MB body limit")
    return body


def _safe_name(value: str, label: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9._-]+", value) or value in {".", ".."}:
        raise YYError(f"Invalid {label}: {value!r}")
    return value


def attempt_dir(root: Path, run_id: str, attempt_id: str, runs_root=None) -> Path:
    if runs_root is not None:
        base = Path(runs_root)
    elif root == ROOT and os.environ.get("RUNS_DIR"):
        base = Path(os.environ["RUNS_DIR"]).expanduser().resolve()
    else:
        base = Path(root) / "runs"
    return base / _safe_name(run_id, "run id") / "attempts" / _safe_name(attempt_id, "attempt id") / "yy"


@contextmanager
def file_lock(path: Path):
    with path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise YYError("任务正由其他进程处理，请稍后查询") from None
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _write_json(path: Path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp-" + uuid.uuid4().hex)
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(temp, path)


def request_hash(body: dict) -> str:
    canonical = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def prepare_attempt(root: Path, run_id: str, attempt_id: str, spec: ModelSpec,
                    prompt: str, body: dict, runs_root=None):
    directory = attempt_dir(root, run_id, attempt_id, runs_root)
    directory.mkdir(parents=True, exist_ok=True)
    request_path = directory / "request.json"
    if request_path.is_file():
        old = _read_json(request_path)
        if old.get("request") != body:
            raise YYError("This attempt already has a different YY request; use a new attempt id")
        return old
    if (directory / "task.json").is_file():
        raise YYError("This attempt already has a YY task; use status/collect")
    value = {
        "status": "prepared",
        "run_id": run_id,
        "attempt_id": attempt_id,
        "model_key": spec.key,
        "model_id": spec.model_id,
        "label": spec.label,
        "credits": spec.credits,
        "price_yuan": spec.price_yuan,
        "idempotency_key": str(uuid.uuid4()),
        "request_hash": request_hash(body),
        "request": body,
    }
    _write_json(request_path, value)
    (directory / "prompt.txt").write_text(prompt, encoding="utf-8")
    return value


class YYClient:
    def __init__(self, base_url: str, api_key: str, opener=None, timeout: int = 60):
        if not api_key:
            raise YYError("YY API key is missing; set YINGYUE_API_KEY, put it in ~/.dsh/.env, or pass --api-key")
        if not base_url.startswith("https://"):
            raise YYError("YY base URL must use HTTPS")
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.opener = opener or request.urlopen
        self.timeout = timeout

    def _open(self, req, timeout):
        return self.opener(req, timeout=timeout)

    def _json(self, method, path, payload=None, idempotency_key=None, timeout=None):
        data = None
        headers = {"Authorization": "Bearer " + self.api_key, "Accept": "application/json"}
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        req = request.Request(self.base_url + path, data=data, headers=headers, method=method)
        try:
            response = self._open(req, timeout or self.timeout)
            with response:
                raw = response.read()
                status = int(getattr(response, "status", 200))
        except error.HTTPError as exc:
            raw = exc.read()
            raise YYError(self._error_text(exc.code, raw), status=exc.code, body=raw) from exc
        except (OSError, error.URLError) as exc:
            raise YYError("YY request failed before a response: " + str(exc)) from exc
        if status >= 400:
            raise YYError(self._error_text(status, raw), status=status, body=raw)
        try:
            return json.loads(raw.decode("utf-8")) if raw else {}
        except ValueError as exc:
            raise YYError("YY returned non-JSON data", status=status, body=raw) from exc

    @staticmethod
    def _error_text(status, raw):
        try:
            value = json.loads(raw.decode("utf-8"))
            if isinstance(value, dict):
                err = value.get("error")
                if isinstance(err, dict):
                    return f"YY HTTP {status}: {err.get('code', '')} {err.get('message', '')}".strip()
                if err:
                    return f"YY HTTP {status}: {err}"
        except (ValueError, UnicodeDecodeError):
            pass
        text = raw.decode("utf-8", "replace").strip()[:500]
        return f"YY HTTP {status}: {text or 'request failed'}"

    def models(self):
        return self._json("GET", "/v1/models")

    def health(self):
        reply = self.models()
        models = reply.get("data", reply) if isinstance(reply, dict) else reply
        if not isinstance(models, list):
            raise YYError("YY model list response has no data list")
        return {"ok": True, "base_url": self.base_url, "models": len(models)}, models

    def create(self, body: dict, idempotency_key: str):
        return self._json("POST", "/v1/videos", body, idempotency_key=idempotency_key, timeout=180)

    def status(self, task_id: str):
        return self._json("GET", "/v1/videos/" + _safe_name(task_id, "task id"))

    def download(self, task_id: str, target: Path, timeout: int = 300):
        task = _safe_name(task_id, "task id")
        req = request.Request(self.base_url + "/v1/videos/" + task + "/content",
                              headers={"Authorization": "Bearer " + self.api_key})
        target.parent.mkdir(parents=True, exist_ok=True)
        part = target.with_name(target.name + ".part")
        digest = hashlib.sha256()
        total = 0
        try:
            response = self._open(req, timeout)
            with response:
                status = int(getattr(response, "status", 200))
                if status >= 400:
                    raise YYError(f"YY download returned HTTP {status}", status=status)
                content_type = ""
                headers = getattr(response, "headers", {})
                if headers:
                    content_type = str(headers.get("Content-Type", "")).lower()
                if content_type and not content_type.startswith("video/"):
                    part.unlink(missing_ok=True)
                    raise YYError("YY download did not return a video: " + content_type)
                with part.open("wb") as stream:
                    while True:
                        chunk = response.read(1024 * 1024)
                        if not chunk:
                            break
                        stream.write(chunk)
                        digest.update(chunk)
                        total += len(chunk)
                    stream.flush()
                    os.fsync(stream.fileno())
        except error.HTTPError as exc:
            part.unlink(missing_ok=True)
            raise YYError(f"YY download returned HTTP {exc.code}", status=exc.code) from exc
        except (OSError, error.URLError) as exc:
            part.unlink(missing_ok=True)
            raise YYError("YY download failed: " + str(exc)) from exc
        if total == 0:
            part.unlink(missing_ok=True)
            raise YYError("YY download returned an empty file")
        with part.open("rb") as stream:
            head = stream.read(64)
        if b"ftyp" not in head:
            part.unlink(missing_ok=True)
            raise YYError("YY download is not an MP4 file")
        os.replace(part, target)
        return {"file": str(target), "bytes": total, "sha256": digest.hexdigest()}


def load_attempt(root: Path, run_id: str, attempt_id: str, runs_root=None):
    directory = attempt_dir(root, run_id, attempt_id, runs_root)
    path = directory / "request.json"
    if not path.is_file():
        raise YYError("No YY request for this run/attempt; run prepare first")
    return _read_json(path)


def definite_submit_rejection(exc: YYError) -> bool:
    # A timeout or conflict may refer to a request the provider already accepted.
    return exc.status is not None and 400 <= exc.status < 500 and exc.status not in {408, 409}


def submit_attempt(client: YYClient, root: Path, run_id: str, attempt_id: str, runs_root=None):
    directory = attempt_dir(root, run_id, attempt_id, runs_root)
    request_value = load_attempt(root, run_id, attempt_id, runs_root)
    with file_lock(directory / ".submit.lock"):
        task_path = directory / "task.json"
        if task_path.is_file():
            task = _read_json(task_path)
            if task.get("id"):
                return task
        marker = directory / "submission.json"
        if marker.is_file() or (directory / "submit-error.json").is_file():
            raise YYError("本次请求已有提交记录；结果不明时先核对原任务，不能重新提交")
        _write_json(marker, {"status": "submission-unknown",
                             "idempotency_key": request_value["idempotency_key"]})
        try:
            reply = client.create(request_value["request"], request_value["idempotency_key"])
        except YYError as exc:
            definite = definite_submit_rejection(exc)
            _write_json(directory / "submit-error.json", {"status": "failed" if definite else "submission-unknown",
                "error": str(exc), "idempotency_key": request_value["idempotency_key"]})
            raise
        if not isinstance(reply, dict) or not reply.get("id"):
            raise YYError("YY create response has no task id; inspect this submission before continuing")
        task = {**reply, "status": reply.get("status", "queued"), "submitted_at": int(time.time())}
        _write_json(task_path, task)
        _write_json(directory / "submit-result.json", reply)
        return task


def status_attempt(client: YYClient, root: Path, run_id: str, attempt_id: str, runs_root=None):
    directory = attempt_dir(root, run_id, attempt_id, runs_root)
    task_path = directory / "task.json"
    if not task_path.is_file():
        raise YYError("No YY task for this run/attempt; submit first")
    task = _read_json(task_path)
    if not task.get("id"):
        raise YYError("YY task has no id; inspect submit-result.json")
    current = client.status(task["id"])
    current = {**task, **current, "id": task["id"]}
    _write_json(task_path, current)
    return current


def collect_attempt(client: YYClient, root: Path, run_id: str, attempt_id: str, runs_root=None):
    directory = attempt_dir(root, run_id, attempt_id, runs_root)
    result_path = directory / "result.json"
    if result_path.is_file():
        result = _read_json(result_path)
        if result.get("status") == "completed":
            return result
    current = status_attempt(client, root, run_id, attempt_id, runs_root)
    if current.get("status") not in {"completed", "succeeded"}:
        raise YYError("YY task is not complete; use status and try collect later")
    target = directory / "video.mp4"
    receipt = client.download(current["id"], target)
    result = {
        "status": "completed",
        "task_id": current["id"],
        "model": current.get("model"),
        "file": str(target),
        "bytes": receipt["bytes"],
        "sha256": receipt["sha256"],
        "video_url": current.get("video_url"),
        "download_url": current.get("download_url"),
    }
    _write_json(result_path, result)
    return result


def run_attempt(client: YYClient, root: Path, run_id: str, attempt_id: str,
                spec: ModelSpec, prompt: str, body: dict, timeout: int, poll: int):
    prepare_attempt(root, run_id, attempt_id, spec, prompt, body)
    submit_attempt(client, root, run_id, attempt_id)
    deadline = time.monotonic() + timeout
    while True:
        current = status_attempt(client, root, run_id, attempt_id)
        if current.get("status") in {"completed", "succeeded"}:
            return collect_attempt(client, root, run_id, attempt_id)
        if current.get("status") in {"failed", "cancelled", "expired"}:
            _write_json(attempt_dir(root, run_id, attempt_id) / "result.json", current)
            raise YYError("YY task ended " + str(current.get("status")))
        if time.monotonic() >= deadline:
            raise YYError("YY task is still running; use status/collect with the same run/attempt")
        time.sleep(poll)


def _print(value):
    print(json.dumps(value, ensure_ascii=False, indent=2), flush=True)


def _env_value(name: str) -> str:
    value = os.environ.get(name)
    if value:
        return value.strip()
    if not DSH_ENV.is_file():
        return ""
    for line in DSH_ENV.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, raw = line.partition("=")
        if key.strip() == name:
            return raw.strip().strip("\"'")
    return ""


def _api_key(args, config):
    name = config.get("api_key_env", "YINGYUE_API_KEY")
    return args.api_key or _env_value(name)


def _tos_for(args, config):
    if args.inline:
        return None
    tos_config = config.get("tos") or {}
    expires = args.tos_expires if args.tos_expires is not None else int(tos_config.get("expires_seconds", 86400))
    bucket = (os.environ.get("TOS_BUCKET") or str(tos_config.get("bucket") or "")).strip()
    public_env = os.environ.get("TOS_PUBLIC_READ")
    public_read = (
        public_env.strip().lower() in {"1", "true", "yes"}
        if public_env is not None and public_env.strip() != ""
        else bool(tos_config.get("public_read"))
    )
    return TosStore(bucket, expires,
                    public_read=public_read,
                    clean_metadata=bool(tos_config.get("clean_metadata")),
                    jpeg_quality=int(tos_config.get("jpeg_quality", 95)),
                    max_edge=int(tos_config.get("max_edge", 4096)),
                    min_edge=int(tos_config.get("min_edge", 512)))


def _client(args, config=None):
    config = config or load_config()
    key = _api_key(args, config)
    if not key:
        raise YYError("missing API key: set " + config.get("api_key_env", "YINGYUE_API_KEY") + ", put it in ~/.dsh/.env, or pass --api-key")
    return YYClient(args.base_url or config["base_url"], key)


def _model_summary(config):
    rows = []
    for family, group in config["models"].items():
        for row in group["variants"]:
            summary = {"family": family, "variant": row["id"], "label": row.get("label"),
                       "status": row["status"], "resolution": row["resolution"],
                       "max_prompt_chars": row["max_prompt_chars"],
                       "durations": row["durations"], "ratios": row["ratios"],
                       "max_images": row["max_images"], "max_videos": row["max_videos"],
                       "max_audios": row["max_audios"],
                       "credits": int(round(float(row["price_yuan"]) * 10)),
                       "price_yuan": row["price_yuan"]}
            for key in ("billing", "price_per_second", "price_note", "note"):
                if key in row:
                    summary[key] = row[key]
            rows.append(summary)
    return rows


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["models", "health", "prepare", "submit", "status", "collect", "run"])
    parser.add_argument("--model", help="magi-2, seedance-2.0, seedance-2.5, a variant id, or a variant alias")
    parser.add_argument("--prompt", help="video prompt; required for prepare/run")
    parser.add_argument("--prompt-file", type=Path, help="UTF-8 prompt file; overrides --prompt")
    parser.add_argument("--run-id", help="ads-<16 hex>; generated for prepare/run when omitted")
    parser.add_argument("--attempt-id", help="attempt directory name; generated for prepare/run when omitted")
    parser.add_argument("--image", action="append", default=[], help="image HTTPS URL, data URI or local file; repeat")
    parser.add_argument("--video", action="append", default=[], help="video HTTPS URL, data URI or local file; repeat")
    parser.add_argument("--audio", action="append", default=[], help="audio HTTPS URL, data URI or local file; repeat")
    parser.add_argument("--tos", action="store_true", help="compatibility flag; TOS is the default")
    parser.add_argument("--inline", action="store_true", help="send local references as data URIs instead of TOS")
    parser.add_argument("--tos-expires", type=int, default=None, help="presigned URL lifetime in seconds (default: config, 86400)")
    parser.add_argument("--duration", type=int, default=5)
    parser.add_argument("--ratio", default="16:9")
    parser.add_argument("--resolution", help="optional; must match the model-fixed resolution")
    parser.add_argument("--service-tier", choices=SERVICE_TIERS)
    parser.add_argument("--task-id", help="query this task without a local attempt (status only)")
    parser.add_argument("--api-key", help="YY API key; defaults to YINGYUE_API_KEY or ~/.dsh/.env")
    parser.add_argument("--base-url", help="override config base_url")
    parser.add_argument("--timeout", type=int, default=None, help="run polling deadline in seconds; defaults to config")
    parser.add_argument("--poll", type=int, default=None, help="status polling interval in seconds; defaults to config")
    args = parser.parse_args(argv)

    config = load_config()
    if args.timeout is None:
        args.timeout = int(config.get("timeout_seconds", 900))
    if args.poll is None:
        args.poll = int(config.get("poll_interval_seconds", 10))
    if args.command == "models":
        _print({"route": "yy", "base_url": config["base_url"], "default_model": config.get("default_model"),
                "default_model": config.get("default_model"), "default_variant": config.get("default_variant"),
                "models": _model_summary(config)})
        return 0

    client = None if args.command == "prepare" else _client(args)
    if args.command == "health":
        result, live_models = client.health()
        live_ids = {row.get("id") for row in live_models if isinstance(row, dict)}
        rows = _model_summary(config)
        missing = [row["variant"] for row in rows
                   if row["status"] == "available" and row["variant"] not in live_ids]
        unavailable = [row["variant"] for row in rows if row["status"] != "available"]
        _print({**result, "configured_models": len(rows),
                "unavailable_models": unavailable, "missing_models": missing})
        return 0 if not missing else 1

    if args.command == "status" and args.task_id:
        _print(client.status(args.task_id))
        return 0

    if args.command in {"submit", "status", "collect"}:
        if not args.run_id or not args.attempt_id:
            parser.error(f"{args.command} needs --run-id and --attempt-id")
    run_id = args.run_id or "ads-" + uuid.uuid4().hex[:16]
    attempt_id = args.attempt_id or "step_final-yy-" + time.strftime("%Y%m%d-%H%M%S")

    if args.command in {"prepare", "run"}:
        prompt = args.prompt_file.read_text(encoding="utf-8") if args.prompt_file else (args.prompt or "")
        spec = resolve_model(config, args.model)
        tos = _tos_for(args, config)
        body = build_body(spec, prompt, args.duration, args.ratio, args.resolution, args.service_tier,
                          args.image, args.video, args.audio, tos=tos)
        prepared = prepare_attempt(ROOT, run_id, attempt_id, spec, prompt, body)
        _print({
            "status": prepared["status"], "run_id": run_id, "attempt_id": attempt_id,
            "model_key": spec.key, "model_id": spec.model_id, "label": spec.label,
            "settings": {key: prepared["request"][key] for key in ("duration", "ratio", "resolution") if key in prepared["request"]},
            "transport": "tos" if tos else "inline",
            "tos_expires": tos.expires if tos else None,
            "images": len(prepared["request"].get("images", [])),
            "videos": len(prepared["request"].get("videos", [])),
            "audios": len(prepared["request"].get("audios", [])),
            "credits": spec.credits, "price_yuan": spec.price_yuan,
            "request_hash": prepared["request_hash"],
            "request_file": str(attempt_dir(ROOT, run_id, attempt_id) / "request.json"),
        })
        if args.command == "prepare":
            return 0
        _print(submit_attempt(client, ROOT, run_id, attempt_id))
    elif args.command == "submit":
        _print(submit_attempt(client, ROOT, run_id, attempt_id))
        return 0
    elif args.command == "status":
        _print(status_attempt(client, ROOT, run_id, attempt_id))
        return 0
    elif args.command == "collect":
        _print(collect_attempt(client, ROOT, run_id, attempt_id))
        return 0

    if args.command == "run":
        result = run_attempt(client, ROOT, run_id, attempt_id, spec, prompt, body, args.timeout, args.poll)
        _print(result)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except YYError as exc:
        print("yy: " + str(exc), file=sys.stderr)
        raise SystemExit(2)
