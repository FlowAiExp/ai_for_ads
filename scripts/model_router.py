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
    durations: tuple[int, ...] = ()
    ratios: tuple[str, ...] = ()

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
            "durations": list(self.durations),
            "ratios": list(self.ratios),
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


def _int_tuple(values: Any) -> tuple[int, ...]:
    result = []
    for item in values or ():
        try:
            result.append(int(item))
        except (TypeError, ValueError):
            continue
    return tuple(result)


def _str_tuple(values: Any) -> tuple[str, ...]:
    return tuple(str(item) for item in (values or ()) if isinstance(item, (str, int, float)))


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
        durations=_int_tuple(row.get("durations")),
        ratios=_str_tuple(row.get("ratios")),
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


def policy_reasons(item: Candidate, policy: dict[str, Any], min_prompt_chars: int) -> list[str]:
    """Why the commercial policy excludes this candidate; empty means allowed."""
    reasons = []
    if item.status != "available":
        reasons.append("status " + (item.status or "unknown"))
    if not policy["price_min"] <= item.price_yuan <= policy["price_max"]:
        reasons.append(f"price {item.price_yuan:g} outside {policy['price_min']:g}-{policy['price_max']:g}")
    if item.max_prompt_chars < min_prompt_chars:
        reasons.append(f"prompt limit {item.max_prompt_chars} below policy {min_prompt_chars}")
    for key, limit in (("images", item.max_images), ("videos", item.max_videos), ("audios", item.max_audios)):
        floor = policy.get("min_" + key, 1)
        if limit < floor:
            reasons.append(f"{key} limit {limit} below policy {floor}")
    return reasons


def request_reasons(item: Candidate, request: dict[str, Any]) -> list[str]:
    """Why this candidate cannot run this specific request; empty means it can.

    A model with no declared durations/ratios is treated as unusable for a
    request that needs them, so an incomplete catalog entry can never be
    selected by accident.
    """
    reasons = []
    duration = request.get("duration")
    if duration is not None and (not item.durations or duration not in item.durations):
        reasons.append(f"duration {duration} unsupported")
    ratio = request.get("ratio")
    if ratio is not None and (not item.ratios or ratio not in item.ratios):
        reasons.append(f"ratio {ratio} unsupported")
    resolution = request.get("resolution")
    if resolution and item.resolution != resolution:
        reasons.append(f"resolution fixed to {item.resolution}")
    prompt_chars = request.get("prompt_chars")
    if prompt_chars is not None and prompt_chars > item.max_prompt_chars:
        reasons.append(f"prompt {prompt_chars} over limit {item.max_prompt_chars}")
    for key, limit in (("images", item.max_images), ("videos", item.max_videos), ("audios", item.max_audios)):
        count = request.get(key)
        if count is not None and count > limit:
            reasons.append(f"{key} {count} over limit {limit}")
    return reasons


def rejection_reasons(item: Candidate, policy: dict[str, Any], min_prompt_chars: int,
                      request: dict[str, Any] | None = None) -> list[str]:
    reasons = policy_reasons(item, policy, min_prompt_chars)
    if request:
        reasons += request_reasons(item, request)
    return reasons


def _eligible(item: Candidate, policy: dict[str, Any], min_prompt_chars: int,
              request: dict[str, Any] | None = None) -> bool:
    return not rejection_reasons(item, policy, min_prompt_chars, request)


def plan(
    catalog: dict[str, Any],
    policy: dict[str, Any] | None = None,
    explicit_model: str | None = None,
    preferred_model: str | None = None,
    request: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Ordered candidates for one request, plus why every other entry was dropped.

    ``explicit_model`` is authoritative: it is the only candidate and an
    unusable one is an error.  ``preferred_model`` is a starting point: it is
    tried first when it can run the request and is skipped with a recorded
    reason otherwise.  Without either, the primary family is tried
    cheapest-first, then the configured fallback families in order.
    """
    policy = policy or load_policy()
    primary = policy["primary_family"]
    primary_min = int(policy["primary_min_prompt_chars"])
    fallback_min = int(policy["fallback_min_prompt_chars"])

    if explicit_model:
        item = find_candidate(catalog, explicit_model)
        reasons = ([] if item.status == "available" else ["status " + (item.status or "unknown")])
        if request:
            reasons += request_reasons(item, request)
        if reasons:
            raise RouterError(f"{explicit_model} cannot serve this request: " + "; ".join(reasons))
        return {"candidates": [item], "rejected": [], "preferred": None, "explicit": True}

    ordered: list[Candidate] = []
    notes: dict[str, list[str]] = {}
    preferred: dict[str, Any] | None = None
    if preferred_model:
        try:
            item = find_candidate(catalog, preferred_model)
        except RouterError as exc:
            preferred = {"model_id": preferred_model, "accepted": False, "reasons": [str(exc)]}
        else:
            reasons = rejection_reasons(item, policy, primary_min, request)
            preferred = {"model_id": item.model_id, "accepted": not reasons, "reasons": reasons}
            if not reasons:
                ordered.append(item)

    families = [primary, *policy.get("fallback_families", [])]
    for family in families:
        minimum = primary_min if family == primary else fallback_min
        rows = [(item, rejection_reasons(item, policy, minimum, request))
                for item in all_candidates(catalog) if item.family == family]
        eligible = sorted((item for item, reasons in rows if not reasons),
                          key=lambda item: (item.price_yuan, item.model_id))
        for item, reasons in rows:
            notes[item.model_id] = reasons
        if family == primary:
            ordered.extend(eligible)
        elif eligible:
            # Each fallback family contributes only its cheapest eligible model.
            # This keeps the 3-error budget aligned with the 3-family chain.
            ordered.append(eligible[0])
            for item in eligible[1:]:
                notes[item.model_id] = ["fallback family keeps only its cheapest eligible model"]

    unique: list[Candidate] = []
    seen: set[str] = set()
    for item in ordered:
        if item.model_id not in seen:
            unique.append(item)
            seen.add(item.model_id)
    rejected = []
    for item in all_candidates(catalog):
        if item.model_id in seen:
            continue
        reasons = notes.get(item.model_id)
        if reasons is None:
            reasons = rejection_reasons(item, policy, fallback_min, request) or ["family is outside the policy chain"]
        rejected.append({"model_id": item.model_id, "family": item.family, "reasons": reasons})
    return {"candidates": unique, "rejected": rejected, "preferred": preferred, "explicit": False}


def describe(result: dict[str, Any]) -> str:
    """One line per rejected catalog entry, for error messages and run records."""
    return "\n".join(f"{row['model_id']}: " + "; ".join(row["reasons"])
                     for row in result.get("rejected", []) if row.get("reasons"))


def candidates(
    catalog: dict[str, Any],
    policy: dict[str, Any] | None = None,
    explicit_model: str | None = None,
    preferred_model: str | None = None,
    request: dict[str, Any] | None = None,
) -> list[Candidate]:
    """Ordered attempts for a request; see plan() for the selection rules."""
    return plan(catalog, policy, explicit_model, preferred_model, request)["candidates"]


def default_candidate(
    catalog: dict[str, Any], policy: dict[str, Any] | None = None,
    request: dict[str, Any] | None = None,
) -> Candidate:
    policy = policy or load_policy()
    rows = [item for item in all_candidates(catalog)
            if item.family == policy["primary_family"]
            and _eligible(item, policy, int(policy["primary_min_prompt_chars"]), request)]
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


def write_error_log(path: Path, state: dict[str, Any]) -> None:
    """Internal diagnostics only; the task UI must not render this file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = []
    for item in state.get("model_errors") or state.get("errors") or []:
        if isinstance(item, dict):
            lines.append(f"[{item.get('at', '')}] {item.get('model', '')}: {item.get('error', '')}")
    path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
