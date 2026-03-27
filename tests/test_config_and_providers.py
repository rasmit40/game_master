from __future__ import annotations

import json
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
import threading

from app.core.config import AppSettings, ProviderSettings, load_settings, save_settings
from app.llm.providers import (
    _build_codex_exec_command,
    _normalize_codex_reasoning_effort,
    create_provider,
    get_provider_record,
    get_provider_recommended_models,
)


class _MockOpenAIHandler(BaseHTTPRequestHandler):
    models = ["mock-local-model", "second-model"]
    response_text = "Mock provider ready."

    def log_message(self, format: str, *args) -> None:  # pragma: no cover - silence test server noise
        return

    def do_GET(self) -> None:  # pragma: no cover - exercised by test
        if self.path.endswith("/models"):
            payload = {"data": [{"id": model, "object": "model"} for model in self.models]}
            body = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_error(404)

    def do_POST(self) -> None:  # pragma: no cover - exercised by test
        if self.path.endswith("/responses"):
            body = json.dumps(
                {
                    "output_text": self.response_text,
                    "output": [
                        {
                            "type": "message",
                            "content": [{"type": "output_text", "text": self.response_text}],
                        }
                    ],
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_error(404)


@contextmanager
def openai_mock_server() -> tuple[str, type[_MockOpenAIHandler]]:
    server = HTTPServer(("127.0.0.1", 0), _MockOpenAIHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/v1", _MockOpenAIHandler
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_settings_roundtrip_preserves_provider_fields(tmp_path: Path, monkeypatch) -> None:
    settings_path = tmp_path / "settings.yaml"
    monkeypatch.setattr("app.core.config.user_settings_path", lambda: settings_path)
    monkeypatch.setattr("app.core.config.ensure_runtime_layout", lambda: None)

    settings = AppSettings(
        data_dir=tmp_path / "data",
        provider=ProviderSettings(
            name="ollama",
            model="mock-local-model",
            api_key_env="",
            base_url="http://127.0.0.1:11434/v1",
            reasoning_effort="xhigh",
        ),
        retrieval_max_chunks=9,
        story_update_interval_turns=3,
    )
    save_settings(settings)
    loaded = load_settings(tmp_path)

    assert loaded.provider.name == "ollama"
    assert loaded.provider.model == "mock-local-model"
    assert loaded.provider.base_url == "http://127.0.0.1:11434/v1"
    assert loaded.provider.reasoning_effort == "xhigh"
    assert loaded.retrieval_max_chunks == 9
    assert loaded.story_update_interval_turns == 3


def test_local_openai_provider_discovers_models_and_completes(tmp_path: Path) -> None:
    with openai_mock_server() as (base_url, handler):
        handler.models = ["mock-local-model", "second-model"]
        handler.response_text = "Mock provider ready."
        provider = create_provider(
            ProviderSettings(
                name="local-openai",
                model="mock-local-model",
                api_key_env="",
                base_url=base_url,
            )
        )

        assert hasattr(provider, "list_models")
        assert provider.list_models() == ["mock-local-model", "second-model"]
        assert provider.complete("Say hello") == "Mock provider ready."


def test_ollama_provider_uses_registry_default_model_when_blank(tmp_path: Path) -> None:
    with openai_mock_server() as (base_url, handler):
        handler.models = ["qwen2.5"]
        provider = create_provider(
            ProviderSettings(
                name="ollama",
                model="",
                api_key_env="",
                base_url=base_url,
            )
        )

        assert provider.model == get_provider_record("ollama")["default_model"]
        assert provider.list_models() == ["qwen2.5"]


def test_codex_reasoning_normalization_and_command_building(tmp_path: Path) -> None:
    effort, warning = _normalize_codex_reasoning_effort("gpt-5.2-codex", "xhigh")
    command = _build_codex_exec_command("codex.exe", "gpt-5.2-codex", effort, tmp_path / "out.txt")

    assert effort == "xhigh"
    assert warning == ""
    assert "--model" in command
    assert "gpt-5.2-codex" in command
    assert any('model_reasoning_effort="xhigh"' in part for part in command)

    downgraded_effort, downgraded_warning = _normalize_codex_reasoning_effort("gpt-5.1-codex", "very high")
    assert downgraded_effort == "high"
    assert downgraded_warning


def test_provider_catalog_exposes_recommended_models() -> None:
    codex_models = get_provider_recommended_models("codex")
    local_models = get_provider_recommended_models("local-openai")
    ollama_models = get_provider_recommended_models("ollama")

    assert "gpt-5.3-codex" in codex_models
    assert "codex-mini-latest" in codex_models
    assert "Qwen/Qwen2.5-7B-Instruct" in local_models
    assert "qwen2.5" in ollama_models
