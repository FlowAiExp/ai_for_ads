#!/usr/bin/env python3
"""Align skill media between this working tree and the DSH TOS bucket.

The repository keeps only manifests; the authoritative bytes of host, room and
voice media live in the DSH TOS bucket. This command walks every skill
``assets.json``, verifies the local file against the declared sha256, uploads it
under a content-addressed key when the object is absent or stale, and records the
object key in the manifest as ``tos_key`` so a clone without the media can still
resolve it at stage step_final.

Idempotent: an object that already exists with the expected length and content
hash is left untouched, so re-running after a clean clone only uploads what is
actually missing. ``--fetch`` goes the other way and restores local copies that
are recorded but absent.

Usage:
  python3 -B scripts/sync_assets.py --dry-run
  python3 -B scripts/sync_assets.py
  python3 -B scripts/sync_assets.py --fetch
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SKILL_ROOT = ROOT / ".agents" / "skills"
CONFIG = ROOT / "config" / "video_stage.json"
INDEX = (
    Path(os.environ["ASSETS_CACHE_DIR"]).expanduser() / "index.json"
    if os.environ.get("ASSETS_CACHE_DIR")
    else ROOT / ".local" / "assets" / "index.json"
)
DSH_ENV = (
    Path(os.environ["DSH_ENV_FILE"]).expanduser()
    if os.environ.get("DSH_ENV_FILE")
    else (
        Path(os.environ["DSH_HOME"]).expanduser() / ".env"
        if os.environ.get("DSH_HOME")
        else Path.home() / ".dsh" / ".env"
    )
)

REGION = os.environ.get("TOS_REGION") or "cn-beijing"
ENDPOINT = (os.environ.get("TOS_ENDPOINT") or "https://tos-cn-beijing.volces.com").rstrip("/")
MEDIA_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".wav": "audio/wav",
    ".mp3": "audio/mpeg",
}


class SyncError(Exception):
    pass


def load_credentials() -> tuple[str, str]:
    def pick(name: str) -> str | None:
        value = os.environ.get(name)
        if value:
            return value.strip()
        if not DSH_ENV.is_file():
            return None
        for line in DSH_ENV.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, raw = line.partition("=")
            if key.strip() == name:
                return raw.strip().strip("\"'")
        return None

    ak, sk = pick("TOS_ACCESS_KEY_ID"), pick("TOS_SECRET_ACCESS_KEY")
    if not ak or not sk:
        raise SyncError(
            "TOS_ACCESS_KEY_ID / TOS_SECRET_ACCESS_KEY not found in the environment "
            f"or {DSH_ENV}"
        )
    return ak, sk


def rfc3986(value: str) -> str:
    # encodeURIComponent semantics; quote(safe='') already leaves A-Za-z0-9_.-~
    return urllib.parse.quote(value, safe="")


def canonical_uri(key: str) -> str:
    return "/" + "/".join(rfc3986(part) for part in key.split("/"))


def signing_key(sk: str, date_stamp: str) -> bytes:
    def digest(seed: bytes, value: str) -> bytes:
        return hmac.new(seed, value.encode("utf-8"), hashlib.sha256).digest()

    return digest(digest(digest(digest(sk.encode("utf-8"), date_stamp), REGION), "tos"), "request")


def presign_get_url(ak: str, sk: str, bucket: str, key: str, expires: int = 3600, now=None) -> str:
    """Mirror of the plugin's tosPresignGetUrl, kept aligned by a shared test vector."""
    host = f"{bucket}.{ENDPOINT.replace('https://', '').rstrip('/')}"
    now = now or datetime.now(timezone.utc)
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = amz_date[:8]
    canonical_query = "&".join(
        f"{name}={rfc3986(value)}"
        for name, value in (
            ("X-Tos-Algorithm", "TOS4-HMAC-SHA256"),
            ("X-Tos-Credential", f"{ak}/{date_stamp}/{REGION}/tos/request"),
            ("X-Tos-Date", amz_date),
            ("X-Tos-Expires", str(expires)),
            ("X-Tos-SignedHeaders", "host"),
        )
    )
    canonical_request = (
        f"GET\n{canonical_uri(key)}\n{canonical_query}\nhost:{host}\n\nhost\nUNSIGNED-PAYLOAD"
    )
    string_to_sign = (
        f"TOS4-HMAC-SHA256\n{amz_date}\n{date_stamp}/{REGION}/tos/request\n"
        f"{sha256_bytes(canonical_request.encode('utf-8'))}"
    )
    signature = hmac.new(
        signing_key(sk, date_stamp), string_to_sign.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return f"https://{host}{canonical_uri(key)}?{canonical_query}&X-Tos-Signature={signature}"


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def signed_request(
    ak: str, sk: str, method: str, bucket: str, key: str, body: bytes | None, media_type: str | None
) -> urllib.response.addinfourl:
    host = f"{bucket}.{ENDPOINT.replace('https://', '').rstrip('/')}"
    now = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    date_stamp = now[:8]
    payload_hash = sha256_bytes(body if body is not None else b"")

    signed_names = ["host", "x-tos-content-sha256", "x-tos-date"]
    header_values = {"host": host, "x-tos-content-sha256": payload_hash, "x-tos-date": now}
    canonical_headers = "".join(f"{name}:{header_values[name]}\n" for name in signed_names)
    canonical_request = (
        f"{method}\n{canonical_uri(key)}\n\n{canonical_headers}\n"
        f"{';'.join(signed_names)}\n{payload_hash}"
    )
    string_to_sign = (
        f"TOS4-HMAC-SHA256\n{now}\n{date_stamp}/{REGION}/tos/request\n"
        f"{sha256_bytes(canonical_request.encode('utf-8'))}"
    )
    signature = hmac.new(
        signing_key(sk, date_stamp), string_to_sign.encode("utf-8"), hashlib.sha256
    ).hexdigest()

    headers = {
        "x-tos-date": now,
        "x-tos-content-sha256": payload_hash,
        "Authorization": (
            f"TOS4-HMAC-SHA256 Credential={ak}/{date_stamp}/{REGION}/tos/request, "
            f"SignedHeaders={';'.join(signed_names)}, Signature={signature}"
        ),
    }
    if media_type:
        headers["Content-Type"] = media_type
    request = urllib.request.Request(
        f"https://{host}{canonical_uri(key)}", data=body, headers=headers, method=method
    )
    try:
        return urllib.request.urlopen(request, timeout=240)
    except urllib.error.HTTPError as error:
        detail = error.read().decode("utf-8", "replace")
        code = detail.split("<Code>")[1].split("</Code>")[0] if "<Code>" in detail else "Unknown"
        message = (
            detail.split("<Message>")[1].split("</Message>")[0] if "<Message>" in detail else ""
        )
        raise SyncError(f"TOS {method} failed: HTTP {error.code} {code}{': ' + message[:160] if message else ''}")


def head_meta(ak: str, sk: str, bucket: str, key: str) -> dict | None:
    """HEAD one object and return its length and stored media type."""
    try:
        with signed_request(ak, sk, "HEAD", bucket, key, None, None) as response:
            return {"bytes": int(response.headers.get("Content-Length") or 0),
                    "content_type": response.headers.get("Content-Type")}
    except SyncError as error:
        if "404" in str(error):
            return None
        raise


def head(ak: str, sk: str, bucket: str, key: str) -> int | None:
    meta = head_meta(ak, sk, bucket, key)
    return None if meta is None else meta["bytes"]


def download_sha256(ak: str, sk: str, bucket: str, key: str) -> str:
    digest = hashlib.sha256()
    with signed_request(ak, sk, "GET", bucket, key, None, None) as response:
        while chunk := response.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def download(ak: str, sk: str, bucket: str, key: str) -> bytes:
    with signed_request(ak, sk, "GET", bucket, key, None, None) as response:
        return response.read()


def label_of(asset_id: str) -> str:
    # Mirrors the `inputs/<label><ext>` names the ads-video plugin uses, so a
    # future upload triggered through stage step_final lands on the same object key.
    for suffix in ("-look-image", "-original-image"):
        if asset_id.endswith(suffix):
            return "host"
    if asset_id.endswith("-voice-audio"):
        return "voice"
    if asset_id.endswith("-room-image"):
        return "room"
    raise SyncError(f"Cannot derive a media label from asset id {asset_id!r}")


def load_assets() -> list[dict]:
    found: list[dict] = []
    for manifest in sorted(SKILL_ROOT.glob("*/assets.json")):
        skill = manifest.parent.name
        data = json.loads(manifest.read_text(encoding="utf-8"))
        for asset_id, asset in data.get("assets", {}).items():
            found.append({"skill": skill, "asset_id": asset_id, **asset})
    return found


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="Report actions without uploading")
    parser.add_argument(
        "--fetch",
        action="store_true",
        help="Download media that the manifest records but this working tree lacks",
    )
    args = parser.parse_args()

    config = json.loads(CONFIG.read_text(encoding="utf-8"))
    bucket = (os.environ.get("TOS_BUCKET") or config.get("tosBucket") or "").strip()
    if not bucket:
        raise SyncError(f"{CONFIG} declares no tosBucket and TOS_BUCKET is not set")
    ak, sk = load_credentials()

    if args.fetch:
        restored = skipped = 0
        for asset in load_assets():
            source = SKILL_ROOT / asset["skill"] / asset["file"]
            if source.is_file():
                skipped += 1
                continue
            key, expected_sha, expected_bytes = asset.get("tos_key"), asset.get("sha256"), asset.get("bytes")
            if not key:
                print(f"  ! {asset['skill']}/{asset['asset_id']}: no tos_key recorded")
                continue
            if args.dry_run:
                print(f"get*    {asset['asset_id']:<26} {expected_bytes:>10,}  -> {source.relative_to(ROOT)}")
                restored += 1
                continue
            data = download(ak, sk, bucket, key)
            if sha256_bytes(data) != expected_sha or len(data) != expected_bytes:
                print(f"  ! {asset['skill']}/{asset['asset_id']}: downloaded object does not match the manifest")
                continue
            source.parent.mkdir(parents=True, exist_ok=True)
            source.write_bytes(data)
            restored += 1
            print(f"get     {asset['asset_id']:<26} {len(data):>10,}  -> {source.relative_to(ROOT)}")
        print(f"\nrestored {restored}, already present {skipped}")
        return 0

    index = (
        json.loads(INDEX.read_text(encoding="utf-8"))
        if INDEX.is_file()
        else {"schema_version": 1, "objects": {}}
    )
    index.setdefault("objects", {})

    uploaded = reused = 0
    problems: list[str] = []
    resolved: dict[str, dict[str, str]] = {}

    for asset in load_assets():
        asset_id, skill = asset["asset_id"], asset["skill"]
        source = SKILL_ROOT / skill / asset["file"]
        if not source.is_file():
            problems.append(f"{skill}/{asset_id}: local source missing ({asset['file']})")
            continue
        data = source.read_bytes()
        actual = sha256_bytes(data)
        if actual != asset["sha256"]:
            problems.append(f"{skill}/{asset_id}: local sha256 mismatch, refusing to upload")
            continue
        if len(data) != asset["bytes"]:
            problems.append(f"{skill}/{asset_id}: local size mismatch, refusing to upload")
            continue

        extension = source.suffix.lower()
        media_type = MEDIA_TYPES.get(extension)
        if not media_type:
            problems.append(f"{skill}/{asset_id}: unsupported extension {extension}")
            continue
        key = f"ai-for-ads/assets/{actual}/{label_of(asset_id)}{extension}"
        uri = f"tos://{bucket}/{key}"

        try:
            cached = index["objects"].get(actual, {}).get("tos_uri")
            existing = None
            if cached and cached.startswith(f"tos://{bucket}/"):
                existing = head(ak, sk, bucket, cached.split(f"tos://{bucket}/", 1)[1])
            if existing is not None and existing == len(data):
                if download_sha256(ak, sk, bucket, cached.split(f"tos://{bucket}/", 1)[1]) == actual:
                    cached_key = cached.split(f"tos://{bucket}/", 1)[1]
                    reused += 1
                    resolved.setdefault(skill, {})[asset_id] = cached_key
                    print(f"reuse   {asset_id:<26} {len(data):>10,}  {cached_key}")
                    continue
                problems.append(f"{skill}/{asset_id}: cached object content mismatch, re-uploading")

            if args.dry_run:
                action = "put*" if head(ak, sk, bucket, key) is None else "overwrite*"
                print(f"{action:<7} {asset_id:<26} {len(data):>10,}  {key}")
                uploaded += 1
                continue

            print(f"put     {asset_id:<26} {len(data):>10,}  {key}", flush=True)
            with signed_request(ak, sk, "PUT", bucket, key, data, media_type):
                pass
            stored = head(ak, sk, bucket, key)
            if stored != len(data):
                problems.append(f"{skill}/{asset_id}: upload length mismatch ({stored} != {len(data)})")
                continue
            if download_sha256(ak, sk, bucket, key) != actual:
                problems.append(f"{skill}/{asset_id}: upload content mismatch")
                continue

            index["objects"][actual] = {"sha256": actual, "bytes": len(data), "tos_uri": uri}
            INDEX.parent.mkdir(parents=True, exist_ok=True)
            sidecar = INDEX.parent / f"{actual}.json"
            sidecar.write_text(
                json.dumps({"sha256": actual, "bytes": len(data), "tos_uri": uri}, indent=2) + "\n",
                encoding="utf-8",
            )
            index["_dirty"] = True
            resolved.setdefault(skill, {})[asset_id] = key
            uploaded += 1
        except SyncError as error:
            problems.append(f"{skill}/{asset_id}: {error}")

    if not args.dry_run and uploaded:
        objects = {k: v for k, v in index["objects"].items() if not k.startswith("_")}
        INDEX.write_text(
            json.dumps({"schema_version": 1, "objects": objects}, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

    # Record the object key in the skill manifest so a clone without local media
    # can still resolve the bytes; the bucket stays in config/video_stage.json.
    manifests = 0
    if not args.dry_run:
        for skill, keys in sorted(resolved.items()):
            file = SKILL_ROOT / skill / "assets.json"
            data = json.loads(file.read_text(encoding="utf-8"))
            changed = False
            for asset_id, key in keys.items():
                row = data.get("assets", {}).get(asset_id)
                if row is not None and row.get("tos_key") != key:
                    row["tos_key"] = key
                    changed = True
            if changed:
                file.write_text(
                    json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
                )
                manifests += 1
                print(f"manifest {skill}: recorded {len(keys)} tos_key entries")

    print(f"\nuploaded {uploaded}, reused {reused}, manifests {manifests}, problems {len(problems)}")
    for line in problems:
        print(f"  ! {line}")
    return 1 if problems else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SyncError as error:
        print(f"error: {error}", file=sys.stderr)
        sys.exit(2)
