from __future__ import annotations

from pathlib import Path

from app.core.paths import bundled_path


def load_constitution(root: Path) -> str:
    return bundled_path("prompts", "gm_constitution.md").read_text(encoding="utf-8")
