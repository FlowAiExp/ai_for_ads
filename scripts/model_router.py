"""Default video-model selection and ordered fallback policy.

The local catalog is intentionally narrow: Seedance 2.0 / 2.5 are 720P, MAGI 2
is 1080P.  Selection is separate from the crawler so a catalog refresh cannot
silently change the commercial policy.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CATALOG = ROOT / "config" / "yy" / "models.json"
DEFAULT_POLICY_FILE = ROOT / "config" / "yy" / "policy.json"

# Price is the local 15-second price (per-second models are normalized by the crawler).
DEFAULT_POLICY: dict[str, Any] = {
    "primary_family": "seedance-2.5",
    "fallback_families": ["magi-2", "seedance-2.0"],
    "price_min": 1.0,
    "price_max": 5.0,
    "primary_min_prompt_chars": 10000,
    # Every automatic candidate must leave room for the full prompt; the
    # actual prompt is still checked against each model's own limit.
    "fallback_min_prompt_chars": 10000,
    "min_images": 1,
    "min_videos": 1,
    "min_audios": 1,
    "max_errors": 3,
}


class RouterError(RuntimeError):
    pass


@dataclass(frozen=True)
class Candidate:
    model_id: str
    family: str
    label: str
    price_yuan: float
    resolution: str
    max_prompt_chars: int
    max_images: int
    max_videos: int
    max_audios: int
    status: str
    billing: str = "per_video"

    def as_dict(self) -> dict[str, Any]:
        return {
            "model_id": self.model_id,
            "family": self.family,
            "label": self.label,
            "price_yuan": self.price_yuan,
            "resolution": self.resolution,
            "max_prompt_chars": self.max_prompt_chars,
            "max_images": self.max_images,
            "max_videos": self.max_videos,
            "max_audios": self.max_audios,
            "status": self.status,
            "billing": self.billing,
        }


def load_catalog(path: Path = DEFAULT_CATALOG) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def load_policy(path: Path = DEFAULT_POLICY_FILE) -> dict[str, Any]:
    policy = dict(DEFAULT_POLICY)
    if path.is_file():
        value = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(value, dict):
            raise RouterError("config/yy/policy.json must be an object")
        policy.update(value)
    if not (0 < float(policy["price_min"]) <= float(policy["price_max"])):
        raise RouterError("Invalid price range in config/yy/policy.json")
    if int(policy["max_errors"]) < 1:
        raise RouterError("max_errors must be >= 1")
    return policy


def _candidate(family: str, row: dict[str, Any]) -> Candidate:
    return Candidate(
        model_id=str(row["id"]),
        family=family,
        label=str(row.get("label") or row["id"]),
        price_yuan=float(row.get("price_yuan") or 0),
        resolution=str(row.get("resolution") or ""),
        max_prompt_chars=int(row.get("max_prompt_chars") or 0),
        max_images=int(row.get("max_images") or 0),
        max_videos=int(row.get("max_videos") or 0),
        max_audios=int(row.get("max_audios") or 0),
        status=str(row.get("status") or ""),
        billing=str(row.get("billing") or "per_video"),
    )


def all_candidates(catalog: dict[str, Any]) -> list[Candidate]:
    result: list[Candidate] = []
    for family, group in (catalog.get("models") or {}).items():
        for row in (group or {}).get("variants") or []:
            if isinstance(row, dict) and isinstance(row.get("id"), str):
                result.append(_candidate(family, row))
    return result


def find_candidate(catalog: dict[str, Any], model_id: str) -> Candidate:
    matches = [item for item in all_candidates(catalog) if item.model_id == model_id]
    if not matches:
        raise RouterError("Unknown model id: " + model_id)
    if len(matches) > 1:
        raise RouterError("Ambiguous model id: " + model_id)
    return matches[0]


def _eligible(item: Candidate, policy: dict[str, Any], min_prompt_chars: int) -> bool:
    return (
        item.status == "available"
        and policy["price_min"] <= item.price_yuan <= policy["price_max"]
        and item.max_prompt_chars >= min_prompt_chars
        and item.max_images >= policy.get("min_images", 1)
        and item.max_videos >= policy.get("min_videos", 1)
        and item.max_audios >= policy.get("min_audios", 1)
    )


def candidates(
    catalog: dict[str, Any],
    policy: dict[str, Any] | None = None,
    explicit_model: str | None = None,
) -> list[Candidate]:
    """Return the ordered attempts for a request.

    An explicit model id is authoritative and is the only candidate.  Without
    one, the primary family is tried cheapest-first, then the configured
    fallback families in order.
    """
    policy = policy or load_policy()
    if explicit_model:
        item = find_candidate(catalog, explicit_model)
        if item.status != "available":
            raise RouterError(f"{explicit_model} is unavailable")
        return [item]

    primary = policy["primary_family"]
    ordered: list[Candidate] = []
    by_family = {
        family: [item for item in all_candidates(catalog) if item.family == family]
        for family in [primary, *policy.get("fallback_families", [])]
    }
    primary_rows = [item for item in by_family[primary]
                    if _eligible(item, policy, int(policy["primary_min_prompt_chars"]))]
    primary_rows.sort(key=lambda item: (item.price_yuan, item.model_id))
    ordered.extend(primary_rows)

    for family in policy.get("fallback_families", []):
        rows = [item for item in by_family.get(family, [])
                if _eligible(item, policy, int(policy["fallback_min_prompt_chars"]))]
        rows.sort(key=lambda item: (item.price_yuan, item.model_id))
        # Each fallback family contributes only its cheapest eligible model.
        # This keeps the 3-error budget aligned with the 3-family chain.
        if rows:
            ordered.append(rows[0])

    # Preserve first occurrence only.
    unique: list[Candidate] = []
    seen: set[str] = set()
    for item in ordered:
        if item.model_id not in seen:
            unique.append(item)
            seen.add(item.model_id)
    return unique


def default_candidate(
    catalog: dict[str, Any], policy: dict[str, Any] | None = None
) -> Candidate:
    policy = policy or load_policy()
    rows = [item for item in all_candidates(catalog)
            if item.family == policy["primary_family"]
            and _eligible(item, policy, int(policy["primary_min_prompt_chars"]))]
    if not rows:
        raise RouterError("No eligible default model in " + policy["primary_family"])
    rows.sort(key=lambda item: (item.price_yuan, item.model_id))
    return rows[0]


def resolution_for(item: Candidate) -> str:
    """Return the model's native resolution; local Seedance values are 720P."""
    return item.resolution


def can_request(state: dict[str, Any]) -> bool:
    return not bool(state.get("generation_paused"))


def record_error(
    state: dict[str, Any],
    *,
    model_id: str,
    error: str,
    max_errors: int = 3,
) -> bool:
    """Append one model error; return True when the request budget is exhausted."""
    entries = state.setdefault("model_errors", [])
    if not isinstance(entries, list):
        entries = state["model_errors"] = []
    entries.append({
        "at": datetime.now(timezone.utc).isoformat(),
        "model": model_id,
        "error": str(error)[:2000],
    })
    state["model_error_count"] = len(entries)
    if len(entries) >= max_errors:
        state["generation_paused"] = True
        state["generation_status"] = "queued"
        return True
    state["generation_status"] = "queued"
    return False


def clear_pause(state: dict[str, Any]) -> None:
    state.pop("generation_paused", None)
    state.pop("generation_status", None)
    state.pop("model_error_count", None)
    state.pop("model_errors", None)


def write_error_log(path: Path, state: dict[str, Any]) -> None:
    """Internal diagnostics only; the task UI must not render this file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = []
    for item in state.get("model_errors") or state.get("errors") or []:
        if isinstance(item, dict):
            lines.append(f"[{item.get('at', '')}] {item.get('model', '')}: {item.get('error', '')}")
    path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
