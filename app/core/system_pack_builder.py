from __future__ import annotations

from pathlib import Path
import shutil

from app.core.paths import bundled_path, ensure_runtime_layout, user_systems_dir
from app.core.simple_yaml import safe_dump as fallback_dump
from app.core.simple_yaml import safe_load as fallback_load

try:
    import yaml  # type: ignore
except ImportError:  # pragma: no cover
    yaml = None


def scaffold_system_pack(system_name: str, base_pack: str = "_template") -> Path:
    ensure_runtime_layout()
    slug = _slugify(system_name)
    target = user_systems_dir() / slug
    if target.exists():
        return target

    source = _resolve_source_pack(base_pack)
    shutil.copytree(source, target)
    _customize_profile(target / "profile.yaml", system_name)
    _replace_placeholder_text(target, system_name)
    return target


def _resolve_source_pack(base_pack: str) -> Path:
    slug = _slugify(base_pack)
    candidates = [
        bundled_path("systems", slug),
        user_systems_dir() / slug,
        bundled_path("systems", "_template"),
    ]
    for candidate in candidates:
        if candidate.exists():
            return candidate
    raise FileNotFoundError("No system pack template or base pack was found.")


def _customize_profile(path: Path, system_name: str) -> None:
    content = path.read_text(encoding="utf-8")
    data = yaml.safe_load(content) if yaml is not None else fallback_load(content)
    data["label"] = system_name
    if data.get("default_role") in {None, "", "role_name"}:
        data["default_role"] = "adventurer"
    if yaml is not None:
        path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    else:
        path.write_text(fallback_dump(data), encoding="utf-8")


def _replace_placeholder_text(target_dir: Path, system_name: str) -> None:
    for path in target_dir.glob("*.md"):
        content = path.read_text(encoding="utf-8")
        content = content.replace("Replace Me", system_name)
        content = content.replace("<system_name>", _slugify(system_name))
        path.write_text(content, encoding="utf-8")


def _slugify(value: str) -> str:
    lowered = value.strip().lower()
    chars = [char if char.isalnum() else "-" for char in lowered]
    slug = "".join(chars).strip("-")
    while "--" in slug:
        slug = slug.replace("--", "-")
    return slug or "custom-system"
