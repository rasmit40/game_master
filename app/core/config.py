from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.core.paths import bundled_path, default_data_dir, ensure_runtime_layout, user_settings_path
from app.core.simple_yaml import safe_dump as fallback_dump
from app.core.simple_yaml import safe_load as fallback_load

try:
    import yaml  # type: ignore
except ImportError:  # pragma: no cover - environment fallback
    yaml = None


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    return str(value).strip().lower() in {"1", "true", "yes", "y", "on"}


@dataclass
class ProviderSettings:
    name: str = "offline"
    model: str = "local-fallback"
    api_key_env: str = "OPENAI_API_KEY"
    base_url: str = ""
    reasoning_effort: str = ""
    workspace_agentic: bool = False


@dataclass
class AppSettings:
    data_dir: Path
    provider: ProviderSettings
    ingest_provider: ProviderSettings | None = None
    retrieval_max_chunks: int = 6
    story_update_interval_turns: int = 4


def runtime_provider_settings(settings: AppSettings) -> ProviderSettings:
    return settings.provider


def ingest_provider_settings(settings: AppSettings) -> ProviderSettings:
    return settings.ingest_provider or settings.provider


def load_settings(root: Path) -> AppSettings:
    ensure_runtime_layout()
    config_path = user_settings_path()
    example_path = bundled_path("config", "settings.example.yaml")
    source_path = config_path if config_path.exists() else example_path
    with source_path.open("r", encoding="utf-8") as handle:
        content = handle.read()
    if yaml is not None:
        raw: dict[str, Any] = yaml.safe_load(content) or {}
    else:
        raw = fallback_load(content) or {}
    provider_raw = raw.get("provider", {})
    ingest_provider_raw = raw.get("ingest_provider")
    raw_data_dir = raw.get("data_dir")
    data_dir = Path(raw_data_dir).expanduser() if raw_data_dir else default_data_dir()
    if not data_dir.is_absolute():
        data_dir = user_settings_path().parent.parent / data_dir
    ingest_provider = None
    if isinstance(ingest_provider_raw, dict):
        ingest_provider = ProviderSettings(
            name=ingest_provider_raw.get("name", "offline"),
            model=ingest_provider_raw.get("model", "local-fallback"),
            api_key_env=ingest_provider_raw.get("api_key_env", "OPENAI_API_KEY"),
            base_url=ingest_provider_raw.get("base_url", ""),
            reasoning_effort=ingest_provider_raw.get("reasoning_effort", ""),
            workspace_agentic=_as_bool(ingest_provider_raw.get("workspace_agentic", False)),
        )
    return AppSettings(
        data_dir=data_dir,
        provider=ProviderSettings(
            name=provider_raw.get("name", "offline"),
            model=provider_raw.get("model", "local-fallback"),
            api_key_env=provider_raw.get("api_key_env", "OPENAI_API_KEY"),
            base_url=provider_raw.get("base_url", ""),
            reasoning_effort=provider_raw.get("reasoning_effort", ""),
            workspace_agentic=_as_bool(provider_raw.get("workspace_agentic", False)),
        ),
        ingest_provider=ingest_provider,
        retrieval_max_chunks=int(raw.get("retrieval_max_chunks", 6)),
        story_update_interval_turns=max(1, int(raw.get("story_update_interval_turns", 4))),
    )


def save_settings(settings: AppSettings) -> None:
    ensure_runtime_layout()
    payload = {
        "data_dir": str(settings.data_dir),
        "retrieval_max_chunks": settings.retrieval_max_chunks,
        "story_update_interval_turns": settings.story_update_interval_turns,
        "provider": {
            "name": settings.provider.name,
            "model": settings.provider.model,
            "api_key_env": settings.provider.api_key_env,
            "base_url": settings.provider.base_url,
            "reasoning_effort": settings.provider.reasoning_effort,
            "workspace_agentic": settings.provider.workspace_agentic,
        },
    }
    if settings.ingest_provider is not None:
        payload["ingest_provider"] = {
            "name": settings.ingest_provider.name,
            "model": settings.ingest_provider.model,
            "api_key_env": settings.ingest_provider.api_key_env,
            "base_url": settings.ingest_provider.base_url,
            "reasoning_effort": settings.ingest_provider.reasoning_effort,
            "workspace_agentic": settings.ingest_provider.workspace_agentic,
        }
    with user_settings_path().open("w", encoding="utf-8") as handle:
        if yaml is not None:
            yaml.safe_dump(payload, handle, sort_keys=False)
        else:
            handle.write(fallback_dump(payload))
