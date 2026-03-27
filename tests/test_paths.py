from pathlib import Path

from app.core.config import AppSettings, ProviderSettings, load_settings, save_settings
from app.core.paths import default_data_dir, user_root


def test_load_settings_uses_user_appdata(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "appdata"))

    settings = load_settings(Path.cwd())

    assert str(settings.data_dir).startswith(str(tmp_path / "appdata"))
    assert settings.data_dir == default_data_dir()
    assert user_root().name == "TabletopMaster"


def test_save_settings_round_trip(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "appdata"))
    save_settings(
        AppSettings(
            data_dir=default_data_dir(),
            provider=ProviderSettings(name="offline", model="local-fallback", api_key_env="OPENAI_API_KEY"),
            retrieval_max_chunks=9,
            story_update_interval_turns=5,
        )
    )

    settings = load_settings(Path.cwd())

    assert settings.retrieval_max_chunks == 9
    assert settings.story_update_interval_turns == 5


def test_simple_yaml_fallback_round_trip(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "appdata"))
    import app.core.config as config_module

    original_yaml = config_module.yaml
    config_module.yaml = None
    try:
        save_settings(
            AppSettings(
                data_dir=default_data_dir(),
                provider=ProviderSettings(name="offline", model="local-fallback", api_key_env="OPENAI_API_KEY"),
                retrieval_max_chunks=11,
                story_update_interval_turns=6,
            )
        )
        settings = load_settings(Path.cwd())
        assert settings.retrieval_max_chunks == 11
        assert settings.story_update_interval_turns == 6
    finally:
        config_module.yaml = original_yaml
