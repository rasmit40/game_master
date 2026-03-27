from __future__ import annotations

import os
from pathlib import Path
import shutil
import sys

from app.storage.files import ensure_dir


APP_DIR_NAME = "TabletopMaster"


def project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def resource_root() -> Path:
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(sys._MEIPASS)
    return project_root()


def user_root() -> Path:
    base = os.getenv("LOCALAPPDATA") or os.getenv("APPDATA")
    if base:
        return Path(base) / APP_DIR_NAME
    return Path.home() / f".{APP_DIR_NAME.lower()}"


def default_data_dir() -> Path:
    return user_root() / "data"


def user_config_dir() -> Path:
    return user_root() / "config"


def user_settings_path() -> Path:
    return user_config_dir() / "settings.yaml"


def user_system_profiles_path() -> Path:
    return user_config_dir() / "system_profiles.yaml"


def user_systems_dir() -> Path:
    return user_root() / "systems"


def bundled_path(*parts: str) -> Path:
    return resource_root().joinpath(*parts)


def ensure_runtime_layout() -> None:
    ensure_dir(user_root())
    ensure_dir(user_config_dir())
    ensure_dir(default_data_dir())
    ensure_dir(user_systems_dir())

    default_settings = bundled_path("config", "settings.example.yaml")
    target_settings = user_settings_path()
    if default_settings.exists() and not target_settings.exists():
        shutil.copyfile(default_settings, target_settings)
