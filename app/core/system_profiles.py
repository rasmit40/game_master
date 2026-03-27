from __future__ import annotations

from pathlib import Path
from typing import Any

from app.core.paths import bundled_path, user_system_profiles_path, user_systems_dir
from app.core.simple_yaml import safe_load as fallback_load

try:
    import yaml  # type: ignore
except ImportError:  # pragma: no cover
    yaml = None


def list_systems() -> list[str]:
    profiles = load_system_profiles()
    return sorted(profiles.keys())


def load_system_profiles() -> dict[str, Any]:
    merged: dict[str, Any] = {}

    # Legacy bundled profile file support.
    for source in [
        _load_yaml_file(bundled_path("config", "system_profiles.yaml")),
        _load_yaml_file(user_system_profiles_path()) if user_system_profiles_path().exists() else {},
    ]:
        for key, value in source.items():
            merged[key] = value

    for system_dir in [bundled_path("systems"), user_systems_dir()]:
        if not system_dir.exists():
            continue
        for child in system_dir.iterdir():
            if not child.is_dir() or child.name.startswith("_"):
                continue
            profile = _load_yaml_file(child / "profile.yaml")
            if profile:
                merged[child.name] = {**merged.get(child.name, {}), **profile}
    return merged


def get_system_profile(system_name: str) -> dict[str, Any]:
    profiles = load_system_profiles()
    if system_name in profiles:
        return profiles[system_name]
    lowered = system_name.lower().strip()
    for key, value in profiles.items():
        if key.lower() == lowered:
            return value
    return profiles.get("generic", {})


def load_system_guidance(system_name: str, document: str) -> str:
    for system_dir in _candidate_system_dirs(system_name):
        target = system_dir / document
        if target.exists():
            return target.read_text(encoding="utf-8")
    return ""


def load_system_pack(system_name: str) -> dict[str, Any]:
    profile = get_system_profile(system_name)
    return {
        "name": system_name,
        "profile": profile,
        "character_guide": load_system_guidance(system_name, "character_guide.md"),
        "gm_guide": load_system_guidance(system_name, "gm_guide.md"),
        "rules_notes": load_system_guidance(system_name, "rules_notes.md"),
    }


def _candidate_system_dirs(system_name: str) -> list[Path]:
    lowered = system_name.lower().strip()
    candidates = []
    for base in [bundled_path("systems"), user_systems_dir()]:
        if base.exists():
            for child in base.iterdir():
                if child.is_dir() and not child.name.startswith("_") and child.name.lower() == lowered:
                    candidates.append(child)
    return candidates


def _load_yaml_file(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    content = path.read_text(encoding="utf-8")
    if yaml is not None:
        return yaml.safe_load(content) or {}
    return fallback_load(content) or {}
