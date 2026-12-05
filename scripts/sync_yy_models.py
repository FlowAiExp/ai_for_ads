#!/usr/bin/env python3
"""Crawl the Yingyue model plaza and refresh the local video model catalog.

The plaza is a Next.js page. Its model data is transported in RSC chunks:
``self.__next_f.push([1, "<json string>"])``.  This script decodes those chunks,
keeps the three families this project uses (Seedance 2.0, Seedance 2.5, MAGI 2),
locks Seedance to 720P, and merges the result into ``config/yy/models.json``.

Run:
    python3 -B scripts/sync_yy_models.py
    python3 -B scripts/sync_yy_models.py --dry-run
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
CATALOG = ROOT / "config" / "yy" / "models.json"
DEFAULT_URL = "https://yingyue.video/models"
FAMILIES = {
    "Seedance 2.0": "seedance-2.0",
    "Seedance 2.5": "seedance-2.5",
    "MAGI 2": "magi-2",
}
FAMILY_ORDER = ["seedance-2.0", "seedance-2.5", "magi-2"]
LOCAL_RESOLUTION = "720p"

RSC_PUSH = re.compile(r'self\.__next_f\.push\(\[1,("(?:[^"\\]|\\.)*")\]\)')
MODEL_START = re.compile(r'\{\s*"id"\s*:\s*"yy-[vi]-[a-z0-9]+"')


class CrawlError(RuntimeError):
    pass


def fetch(url: str, timeout: float = 30.0) -> str:
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml",
        },
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        charset = response.headers.get_content_charset() or "utf-8"
        return response.read().decode(charset, "replace")


def rsc_text(html: str) -> str:
    chunks = RSC_PUSH.findall(html)
    if not chunks:
        raise CrawlError("No Next.js RSC payload found; the plaza HTML format changed")
    text = "".join(json.loads(chunk) for chunk in chunks)
    if "yy-v-" not in text:
        raise CrawlError("RSC payload contains no video model ids")
    return text


def parse_models(html: str) -> list[dict[str, Any]]:
    """Return unique video model objects from the plaza HTML."""
    text = rsc_text(html)
    decoder = json.JSONDecoder()
    found: dict[str, dict[str, Any]] = {}
    for match in MODEL_START.finditer(text):
        try:
            row, _ = decoder.raw_decode(text[match.start():])
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        model_id = row.get("id")
        if isinstance(model_id, str) and model_id.startswith("yy-v-") and model_id not in found:
            found[model_id] = row
    if not found:
        raise CrawlError("No video model objects parsed from the plaza payload")
    return list(found.values())


def _enabled(row: dict[str, Any]) -> bool:
    disabled = row.get("disabled")
    reason = row.get("disabledReason")
    return not (disabled is True or (isinstance(reason, str) and reason not in {"", "$undefined"}))


def _resolution(row: dict[str, Any]) -> str:
    resolutions = [str(item).lower() for item in row.get("resolutions") or []]
    if LOCAL_RESOLUTION in resolutions:
        return LOCAL_RESOLUTION
    if "1080p" in resolutions:
        return "1080p"
    if not resolutions:
        raise CrawlError(str(row.get("id")) + " has no resolution")
    return resolutions[0]


def _durations(row: dict[str, Any], resolution: str) -> list[int]:
    by_res = row.get("durationByResolution") or {}
    window = by_res.get(resolution) if isinstance(by_res, dict) else None
    if isinstance(window, dict) and isinstance(window.get("min"), int) and isinstance(window.get("max"), int):
        return list(range(window["min"], window["max"] + 1))
    values = sorted({int(item) for item in row.get("durations") or [] if isinstance(item, int)})
    if not values:
        raise CrawlError(str(row.get("id")) + " has no durations")
    return values


def _price(row: dict[str, Any], resolution: str, duration: int = 15) -> tuple[float, float | None, str]:
    tiers = [item for item in row.get("tiers") or [] if isinstance(item, dict)]
    matching = [item for item in tiers if str(item.get("resolution", "")).lower() == resolution]
    price: float | None = None
    for item in matching:
        if item.get("durationSec") == duration and isinstance(item.get("yuan"), (int, float)):
            price = float(item["yuan"])
            break
    if price is None and matching:
        # Nearest shorter-or-equal duration; avoid using a 5-second price for a 15-second run.
        candidates = [item for item in matching if isinstance(item.get("durationSec"), int)
                      and item["durationSec"] <= duration and isinstance(item.get("yuan"), (int, float))]
        if candidates:
            price = float(max(candidates, key=lambda item: item["durationSec"])["yuan"])
    if price is None:
        price = float(row.get("minYuan") or 0)
    per_second = None
    billing = str(row.get("billing") or "")
    if "秒" in billing and matching:
        sample = min(
            (item for item in matching if isinstance(item.get("durationSec"), int)
             and item["durationSec"] > 0 and isinstance(item.get("yuan"), (int, float))),
            key=lambda item: item["durationSec"],
            default=None,
        )
        if sample:
            per_second = round(float(sample["yuan"]) / int(sample["durationSec"]), 4)
    note = ""
    if per_second is not None:
        note = f"{per_second:g} 元/秒；15 秒约 {price:.2f} 元"
    return price, per_second, note


def _row(row: dict[str, Any], existing: dict[str, Any] | None = None) -> dict[str, Any]:
    resolution = _resolution(row)
    price, per_second, price_note = _price(row, resolution)
    if price <= 0:
        raise CrawlError(str(row.get("id")) + " has no usable price")
    aliases = list((existing or {}).get("aliases") or [])
    if row["id"] not in aliases:
        aliases.append(row["id"])
    item: dict[str, Any] = {
        "id": row["id"],
        "label": str(row.get("label") or row["id"]),
        "aliases": aliases,
        "status": "available" if _enabled(row) else "unavailable",
        "resolution": resolution,
        "max_prompt_chars": int(row.get("maxPromptCodePoints") or 0),
        "price_yuan": round(price, 2),
        "durations": _durations(row, resolution),
        "ratios": list(row.get("aspectRatios") or []),
        "max_images": int(row.get("maxImages") or 0),
        "max_videos": int(row.get("maxVideos") or 0),
        "max_audios": int(row.get("maxAudios") or 0),
    }
    if not item["max_prompt_chars"] or not item["ratios"]:
        raise CrawlError(str(row["id"]) + " is missing prompt or ratio limits")
    if per_second is not None:
        item["billing"] = "per_second"
        item["price_per_second"] = per_second
        item["price_note"] = price_note
    reason = row.get("disabledReason")
    if not _enabled(row):
        item["note"] = str(reason) if isinstance(reason, str) and reason not in {"", "$undefined"} else "模型广场标为暂停服务"
    elif resolution != LOCAL_RESOLUTION:
        item["note"] = f"仅 {resolution.upper()}；不跟随本地 {LOCAL_RESOLUTION.upper()} 锁定"
    return item


def build_catalog(html: str, previous: dict[str, Any] | None = None) -> dict[str, Any]:
    previous = previous or {}
    old_models = previous.get("models") if isinstance(previous.get("models"), dict) else {}
    old_by_id: dict[str, dict[str, Any]] = {}
    for group in old_models.values():
        for item in (group or {}).get("variants") or []:
            if isinstance(item, dict) and isinstance(item.get("id"), str):
                old_by_id[item["id"]] = item

    families: dict[str, list[dict[str, Any]]] = {name: [] for name in FAMILY_ORDER}
    seen: set[str] = set()
    for row in parse_models(html):
        family = FAMILIES.get(str(row.get("series") or ""))
        if family is None or row.get("mediaType") != "VIDEO":
            continue
        try:
            item = _row(row, old_by_id.get(row["id"]))
        except CrawlError as exc:
            # A newly listed draft may have no published price yet.  Do not
            # discard the whole catalog refresh because of one incomplete row.
            print(f"sync_yy_models: skip {row.get('id')}: {exc}", file=sys.stderr)
            continue
        families[family].append(item)
        seen.add(item["id"])

    # Keep historical ids that disappeared from the plaza, marked unavailable.
    for model_id, old in old_by_id.items():
        if model_id in seen:
            continue
        for family in FAMILY_ORDER:
            if any(v.get("id") == model_id for v in (old_models.get(family, {}) or {}).get("variants", [])):
                item = dict(old)
                item["status"] = "unavailable"
                item["note"] = "当前模型广场未列出；保留历史 ID"
                families[family].append(item)
                break

    catalog = dict(previous)
    catalog["default_model"] = "seedance-2.5"
    catalog["models"] = {}
    for family in FAMILY_ORDER:
        variants = families[family]
        if not variants:
            continue
        available = [item for item in variants if item.get("status") == "available"]
        old_default = (old_models.get(family) or {}).get("default_variant")
        default = old_default if any(item["id"] == old_default for item in available) else None
        if default is None and available:
            default = min(available, key=lambda item: (float(item["price_yuan"]), item["id"]))["id"]
        if default is None:
            default = variants[0]["id"]
        catalog["models"][family] = {
            "label": {"seedance-2.0": "Seedance 2.0", "seedance-2.5": "Seedance 2.5", "magi-2": "MAGI 2"}[family],
            "default_variant": default,
            "variants": variants,
        }

    seedance25 = catalog["models"].get("seedance-2.5", {}).get("variants", [])
    available25 = [item for item in seedance25 if item.get("status") == "available"]
    preferred = "yy-v-z02g" if any(item["id"] == "yy-v-z02g" for item in available25) else None
    if preferred is None and available25:
        preferred = min(available25, key=lambda item: (float(item["price_yuan"]), item["id"]))["id"]
    if preferred:
        catalog["default_variant"] = preferred
    return catalog


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Refresh config/yy/models.json from the Yingyue model plaza")
    parser.add_argument("--url", default=DEFAULT_URL)
    parser.add_argument("--catalog", type=Path, default=CATALOG)
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    html = fetch(args.url, args.timeout)
    previous = {}
    if args.catalog.is_file():
        previous = json.loads(args.catalog.read_text(encoding="utf-8"))
    catalog = build_catalog(html, previous)
    if args.dry_run:
        print(json.dumps(catalog, ensure_ascii=False, indent=2))
        return 0
    args.catalog.parent.mkdir(parents=True, exist_ok=True)
    args.catalog.write_text(json.dumps(catalog, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    for family in FAMILY_ORDER:
        group = catalog["models"].get(family)
        if not group:
            continue
        available = [item for item in group["variants"] if item["status"] == "available"]
        print(f"{family}: {len(available)} available / {len(group['variants'])} total; default {group['default_variant']}")
    print(f"default: {catalog['default_model']} / {catalog['default_variant']}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (CrawlError, OSError, ValueError) as exc:
        print("sync_yy_models: " + str(exc), file=sys.stderr)
        raise SystemExit(1)
