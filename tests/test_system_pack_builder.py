from pathlib import Path

from app.core.system_pack_builder import scaffold_system_pack
from app.core.system_profiles import get_system_profile
from app.core.paths import user_systems_dir


def test_scaffold_system_pack_creates_user_pack(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "appdata"))

    target = scaffold_system_pack("Ashfall", base_pack="_template")

    assert target.exists()
    assert (target / "profile.yaml").exists()
    profile = get_system_profile("ashfall")
    assert profile["label"] == "Ashfall"
    assert target.parent == user_systems_dir()
