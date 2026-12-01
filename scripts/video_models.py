"""Model-specific video fill rules kept outside the shared step_final prompt."""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from dsh_web import DshError

ROOT = Path(__file__).resolve().parents[1]
PROFILE_FILE = ROOT / "config" / "video_profiles.json"


@dataclass(frozen=True)
class VideoProfile:
    name: str
    provider: str
    model: str
    reference_style: str
    resolutions: tuple[str, ...]
    durations: tuple[int, int]
    ratios: tuple[str, ...]
    max_images: int
    supports_audio: bool
    supports_audio_only: bool
    requires_image_for_audio: bool
    new_node_per_generation: bool
    fixed_resolution: str | None = None

    def settings(self, settings: dict) -> dict:
        """Apply model limits and the fixed resolution before any request is sent."""
        if not isinstance(settings, dict):
            raise DshError("Video settings must be an object")
        duration = settings.get("duration")
        ratio = settings.get("ratio")
        resolution = self.fixed_resolution or settings.get("resolution")
        if type(duration) is not int or not self.durations[0] <= duration <= self.durations[1]:
            raise DshError(f"{self.name} duration must be {self.durations[0]}-{self.durations[1]} seconds")
        if ratio not in self.ratios:
            raise DshError(f"{self.name} does not support ratio {ratio}")
        if resolution not in self.resolutions:
            raise DshError(f"{self.name} does not support resolution {resolution}")
        return {**settings, "resolution": resolution}


def _read_profiles(root: Path) -> dict:
    path = root / "config" / "video_profiles.json"
    if not path.is_file():
        path = PROFILE_FILE
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise DshError("Cannot read config/video_profiles.json: " + str(exc)) from exc
    if not isinstance(value, dict) or not value:
        raise DshError("config/video_profiles.json must contain at least one profile")
    return value


def profile_for(root: Path, name: str | None = None) -> VideoProfile:
    profiles = _read_profiles(root)
    key = name or "seedance-fast-ark"
    row = profiles.get(key)
    if not isinstance(row, dict):
        raise DshError("Unknown video profile: " + key)
    try:
        return VideoProfile(
            name=key,
            provider=str(row["provider"]),
            model=str(row["model"]),
            reference_style=str(row.get("reference_style", "numbered")),
            resolutions=tuple(row["resolutions"]),
            durations=tuple(row["durations"]),
            ratios=tuple(row["ratios"]),
            max_images=int(row.get("max_images", 9)),
            supports_audio=bool(row.get("supports_audio", True)),
            supports_audio_only=bool(row.get("supports_audio_only", True)),
            requires_image_for_audio=bool(row.get("requires_image_for_audio", False)),
            new_node_per_generation=bool(row.get("new_node_per_generation", False)),
            fixed_resolution=row.get("fixed_resolution"),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise DshError(f"Invalid video profile {key}: {exc}") from exc


def resolve_profile(root: Path, config: dict) -> VideoProfile:
    """Resolve the profile snapshot from config; provider/model remain compatible fallbacks."""
    name = config.get("video_profile") or config.get("profile")
    if name:
        return profile_for(root, name)
    provider = config.get("provider")
    model = config.get("model")
    for key, row in _read_profiles(root).items():
        if row.get("provider") == provider and row.get("model") == model:
            return profile_for(root, key)
    return profile_for(root, "seedance-fast-ark")


def reference_token(profile: VideoProfile | None, item: dict, node_ids: dict[str, str] | None = None) -> str:
    """Return the provider's reference token for one abstract reference."""
    if profile is not None and profile.reference_style == "node":
        node_id = (node_ids or {}).get(item.get("assetId"))
        if not node_id:
            raise DshError(f"LibTV profile needs a node id for {item.get('assetId')}")
        return "{{Node " + node_id + "}}"
    return f"{item['medium']}{item['number']}"
