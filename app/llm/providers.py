from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import uuid
from urllib import error as urllib_error
from urllib import request as urllib_request
from typing import Protocol

from app.core.app_logging import get_logger
from app.core.config import ProviderSettings
from app.core.paths import bundled_path, user_config_dir
from app.core.simple_yaml import safe_load as fallback_load

try:
    import yaml  # type: ignore
except ImportError:  # pragma: no cover - environment fallback
    yaml = None


LOGGER = get_logger("llm.providers")


class Provider(Protocol):
    def complete(self, prompt: str) -> str:
        ...


class OfflineProvider:
    def complete(self, prompt: str) -> str:
        player_input = _extract_section(prompt, "# Player Input") or "No player action supplied."
        active_rules = _extract_section(prompt, "# Active Rules")
        revealed = _extract_section(prompt, "# Revealed Module Facts")
        scene = _extract_section(prompt, "# Campaign State")

        action_text = player_input.lower()
        risky = any(term in action_text for term in ["attack", "fight", "sneak", "steal", "force", "break", "rush", "cast"])
        careful = any(term in action_text for term in ["check", "search", "study", "inspect", "listen", "wait", "plan"])
        social = any(term in action_text for term in ["ask", "persuade", "convince", "bargain", "threaten", "parley"])
        if risky and careful:
            outcome = "mixed success with cost"
        elif risky:
            outcome = "uncertain and dangerous"
        elif social:
            outcome = "contested social exchange"
        else:
            outcome = "measured progress with uncertainty"

        facts = []
        if active_rules:
            facts.append(_first_bullet(active_rules) or "Active rules are in force.")
        if revealed and "No revealed module facts." not in revealed:
            facts.append(_first_bullet(revealed) or revealed.splitlines()[0].strip())
        if scene:
            facts.append(scene.splitlines()[0].strip())

        certainty = "You achieve the intent cleanly." if careful and not risky else "You make progress, but the situation stays unstable."
        consequence = (
            "Cost: exposure, lost time, noise, or resource drain follows."
            if risky or social
            else "Cost: time passes and the world has a chance to react."
        )
        if "?" in player_input:
            certainty = "You get a partial answer, but not complete certainty."

        return "\n".join(
            [
                "Adjudication:",
                f"- Outcome: {outcome}",
                f"- Certain now: {certainty}",
                f"- Risk or consequence: {consequence}",
                f"- Rules anchor: {facts[0] if facts else 'Use the active rules and continuity first.'}",
                "Narration:",
                f"You attempt: {player_input[:220]}",
                "The world responds impartially. The next beat should reflect both your approach and the current danger.",
            ]
        )


class OpenAICompatibleProvider:
    def __init__(
        self,
        settings: ProviderSettings,
        *,
        base_url: str,
        requires_api_key: bool,
        default_api_key_env: str = "OPENAI_API_KEY",
        default_model: str = "",
        provider_label: str = "",
        ) -> None:
        self.provider_label = provider_label or settings.name.strip().lower() or "openai-compatible"
        self.model = settings.model.strip() or default_model.strip()
        self.base_url = _normalize_base_url(base_url)
        requested_reasoning = _normalize_reasoning_effort(settings.reasoning_effort)
        self.reasoning_effort = requested_reasoning
        self.api_key_env = settings.api_key_env.strip() or default_api_key_env
        self.requires_api_key = requires_api_key
        self.configuration_warning = ""
        self.default_model = default_model.strip()

        if self.reasoning_effort == "xhigh" and not _model_supports_xhigh_reasoning(self.model):
            default_effort = _default_reasoning_effort(self.model)
            self.reasoning_effort = default_effort
            self.configuration_warning = (
                f"Unsupported reasoning effort 'xhigh' for model '{self.model or 'default'}'; "
                f"using '{default_effort}' instead."
            )

        resolved_api_key = ""
        if self.api_key_env:
            resolved_api_key = os.getenv(self.api_key_env, "").strip()
        if resolved_api_key:
            self.api_key = resolved_api_key
        elif requires_api_key:
            raise RuntimeError(f"Missing API key environment variable: {self.api_key_env or default_api_key_env}")
        else:
            self.api_key = "local-openai-compatible"

        LOGGER.info(
            "OpenAI-compatible provider initialized: label=%s base_url=%s model=%s reasoning=%s api_key_env=%s",
            self.provider_label,
            self.base_url,
            self.model,
            self.reasoning_effort or "auto",
            self.api_key_env or "none",
        )

    def complete(self, prompt: str) -> str:
        if not self.model or self.model == "local-fallback":
            raise RuntimeError(
                f"No model selected for provider '{self.provider_label}'. "
                "Choose a model or refresh the available local models."
            )
        LOGGER.info(
            "OpenAI-compatible provider complete start: label=%s base_url=%s model=%s prompt_chars=%s",
            self.provider_label,
            self.base_url,
            self.model,
            len(prompt),
        )
        payload: dict[str, object] = {
            "model": self.model,
            "input": prompt,
        }
        if self.reasoning_effort and self.provider_label == "openai":
            payload["reasoning"] = {"effort": self.reasoning_effort}
        response = _http_json_request(
            "POST",
            self.base_url.rstrip("/") + "/responses",
            self.api_key,
            payload,
        )
        output_text = _extract_response_text(response)
        if not output_text.strip():
            raise RuntimeError("OpenAI-compatible provider returned an empty response.")
        LOGGER.info(
            "OpenAI-compatible provider complete success: label=%s response_chars=%s",
            self.provider_label,
            len(output_text),
        )
        return output_text

    def list_models(self) -> list[str]:
        payload = _http_json_request(
            "GET",
            self.base_url.rstrip("/") + "/models",
            self.api_key,
            None,
        )
        models: list[str] = []
        data = payload.get("data", []) if isinstance(payload, dict) else []
        if isinstance(data, list):
            for item in data:
                if not isinstance(item, dict):
                    continue
                model_id = str(item.get("id", "")).strip()
                if model_id and model_id not in models:
                    models.append(model_id)
        if not models and isinstance(payload.get("models"), list):
            for item in payload.get("models", []):
                if isinstance(item, dict):
                    model_id = str(item.get("id", "")).strip() or str(item.get("name", "")).strip()
                else:
                    model_id = str(item).strip()
                if model_id and model_id not in models:
                    models.append(model_id)
        return models


class OpenAIProvider(OpenAICompatibleProvider):
    def __init__(self, settings: ProviderSettings) -> None:
        base_url = settings.base_url.strip() or "https://api.openai.com/v1"
        super().__init__(
            settings,
            base_url=base_url,
            requires_api_key=True,
            default_api_key_env="OPENAI_API_KEY",
            default_model="gpt-5",
            provider_label="openai",
        )


class LocalOpenAIProvider(OpenAICompatibleProvider):
    def __init__(self, settings: ProviderSettings) -> None:
        base_url = settings.base_url.strip()
        if not base_url:
            raise RuntimeError(
                "Local OpenAI-compatible provider needs a base_url. "
                "Set it to an OpenAI-compatible endpoint such as http://localhost:11434/v1 or http://localhost:1234/v1."
            )
        super().__init__(
            settings,
            base_url=base_url,
            requires_api_key=False,
            default_api_key_env=settings.api_key_env.strip() or "LOCAL_OPENAI_API_KEY",
            default_model="",
            provider_label=settings.name.strip().lower() or "local-openai",
        )
        if not self.model or self.model == "local-fallback":
            self.configuration_warning = (
                "No local model is selected yet. Use Refresh Local Models or enter a model id before starting a session."
            )


class CodexCLIProvider:
    def __init__(self, settings: ProviderSettings) -> None:
        codex_exe = find_codex_executable()
        if not codex_exe:
            raise RuntimeError(
                "The 'codex' CLI was not found. "
                "Install Codex CLI, or ensure `codex`/`codex.cmd` is available in PATH "
                "or at %APPDATA%\\npm\\codex.cmd."
            )
        self.codex_exe = codex_exe
        self.model = settings.model.strip()
        self.reasoning_effort, self.configuration_warning = _normalize_codex_reasoning_effort(
            self.model,
            settings.reasoning_effort,
        )
        LOGGER.info(
            "CodexCLIProvider initialized: exe=%s model=%s reasoning=%s",
            self.codex_exe,
            self.model or "default",
            self.reasoning_effort,
        )
        if self.configuration_warning:
            LOGGER.warning("CodexCLIProvider configuration warning: %s", self.configuration_warning)

    def complete(self, prompt: str) -> str:
        LOGGER.info(
            "CodexCLIProvider.complete start: model=%s prompt_chars=%s",
            self.model or "default",
            len(prompt),
        )
        with tempfile.NamedTemporaryFile(prefix="tabletop-master-codex-", suffix=".txt", delete=False) as handle:
            output_path = Path(handle.name)
        command = _build_codex_exec_command(
            self.codex_exe,
            self.model,
            self.reasoning_effort,
            output_path,
        )
        try:
            completed = subprocess.run(
                command,
                input=prompt.encode("utf-8", errors="replace"),
                capture_output=True,
                text=False,
                check=False,
                timeout=180,
            )
        except Exception as exc:  # pragma: no cover - environment dependent
            LOGGER.exception("Codex CLI execution failed before completion: %s", exc)
            raise RuntimeError(f"Failed to run codex CLI: {exc}") from exc

        try:
            response_text = output_path.read_text(encoding="utf-8").strip() if output_path.exists() else ""
        finally:
            try:
                output_path.unlink(missing_ok=True)
            except OSError:
                pass

        stderr_text = (completed.stderr or b"").decode("utf-8", errors="replace")
        stdout_text = (completed.stdout or b"").decode("utf-8", errors="replace")

        if completed.returncode != 0:
            details = (stderr_text or stdout_text or "").strip()
            if "Not logged in" in details:
                LOGGER.error("Codex CLI provider error: not logged in.")
                raise RuntimeError("Codex CLI is not logged in. Run: codex login")
            summarized = _summarize_codex_exec_failure(details)
            LOGGER.error(
                "Codex CLI provider failed: returncode=%s stderr_chars=%s stdout_chars=%s summary=%s",
                completed.returncode,
                len(stderr_text),
                len(stdout_text),
                summarized,
            )
            raise RuntimeError(f"Codex CLI provider failed (exit {completed.returncode}): {summarized}")
        if not response_text:
            fallback = stdout_text.strip()
            if fallback:
                LOGGER.warning("Codex CLI returned empty output file; using stdout fallback chars=%s", len(fallback))
                return fallback
            LOGGER.error("Codex CLI provider returned no response text.")
            raise RuntimeError("Codex CLI provider returned no response text.")
        LOGGER.info("CodexCLIProvider.complete success: response_chars=%s", len(response_text))
        return response_text

    def run_scoped_workspace_task(
        self,
        prompt: str,
        workspace_root: Path,
        *,
        timeout: int = 900,
    ) -> "WorkspaceTaskResult":
        root = Path(workspace_root).expanduser().resolve()
        if not root.exists() or not root.is_dir():
            raise RuntimeError(f"Workspace root does not exist or is not a directory: {root}")

        temp_parent = root.parent / ".codex-workspaces"
        temp_parent.mkdir(parents=True, exist_ok=True)
        temp_workspace = temp_parent / f"{root.name}-{uuid.uuid4().hex}"
        temp_workspace.mkdir(parents=True, exist_ok=True)
        output_path: Path | None = None
        output_path = temp_parent / f"{temp_workspace.name}-last-message.txt"
        LOGGER.info(
            "CodexCLIProvider.run_scoped_workspace_task start: root=%s temp_workspace=%s model=%s prompt_chars=%s",
            root,
            temp_workspace,
            self.model or "default",
            len(prompt),
        )
        try:
            shutil.copytree(root, temp_workspace, dirs_exist_ok=True)
            command = _build_codex_exec_command(
                self.codex_exe,
                self.model,
                self.reasoning_effort,
                output_path,
                sandbox="workspace-write",
                working_dir=temp_workspace,
            )
            completed = subprocess.run(
                command,
                input=prompt.encode("utf-8", errors="replace"),
                capture_output=True,
                text=False,
                check=False,
                timeout=timeout,
            )
            stderr_text = (completed.stderr or b"").decode("utf-8", errors="replace")
            stdout_text = (completed.stdout or b"").decode("utf-8", errors="replace")
            response_text = output_path.read_text(encoding="utf-8").strip() if output_path and output_path.exists() else ""
            if completed.returncode != 0:
                details = (stderr_text or stdout_text or "").strip()
                if "Not logged in" in details:
                    LOGGER.error("Codex workspace task error: not logged in.")
                    raise RuntimeError("Codex CLI is not logged in. Run: codex login")
                summarized = _summarize_codex_exec_failure(details)
                LOGGER.error(
                    "Codex workspace task failed: returncode=%s stderr_chars=%s stdout_chars=%s summary=%s",
                    completed.returncode,
                    len(stderr_text),
                    len(stdout_text),
                    summarized,
                )
                raise RuntimeError(f"Codex workspace task failed (exit {completed.returncode}): {summarized}")
            synced_files, deleted_files = _sync_workspace_tree(root, temp_workspace)
            LOGGER.info(
                "Codex workspace task success: synced_files=%s deleted_files=%s response_chars=%s",
                len(synced_files),
                len(deleted_files),
                len(response_text),
            )
            return WorkspaceTaskResult(
                output_text=response_text,
                synced_files=synced_files,
                deleted_files=deleted_files,
                workspace_root=str(root),
            )
        finally:
            try:
                shutil.rmtree(temp_workspace, ignore_errors=True)
            except OSError:
                pass
            try:
                if output_path is not None:
                    output_path.unlink(missing_ok=True)
            except OSError:
                pass


def create_provider(settings: ProviderSettings) -> Provider:
    provider_name = settings.name.lower().strip()
    registry, aliases = _load_provider_registry()
    resolved_name = aliases.get(provider_name, provider_name)
    provider_def = registry.get(resolved_name)
    if not provider_def:
        raise RuntimeError(f"Unknown provider '{settings.name}'. Check config/providers.yaml.")

    backend = str(provider_def.get("backend", "offline")).lower()
    base_url = _effective_provider_value(settings.base_url, provider_def.get("default_base_url", ""))
    api_key_env = _effective_provider_value(settings.api_key_env, provider_def.get("default_api_key_env", "OPENAI_API_KEY"))
    requires_api_key = _as_bool(provider_def.get("requires_api_key", False))
    requested_model = settings.model.strip()
    default_model = requested_model if requested_model and requested_model != "local-fallback" else _effective_provider_value("", provider_def.get("default_model", ""))
    effective_settings = ProviderSettings(
        name=resolved_name,
        model=default_model,
        api_key_env=api_key_env,
        base_url=base_url,
        reasoning_effort=settings.reasoning_effort,
    )
    LOGGER.info(
        "create_provider: requested=%s resolved=%s backend=%s model=%s base_url=%s reasoning=%s requires_api_key=%s",
        settings.name,
        resolved_name,
        backend,
        effective_settings.model,
        effective_settings.base_url or "none",
        effective_settings.reasoning_effort or "auto",
        requires_api_key,
    )
    if backend in {"openai_http", "openai"}:
        if requires_api_key:
            return OpenAIProvider(effective_settings)
        return LocalOpenAIProvider(effective_settings)
    if backend in {"codex_cli", "codex"}:
        return CodexCLIProvider(effective_settings)
    if backend == "offline":
        return OfflineProvider()
    raise RuntimeError(f"Unsupported provider backend '{backend}' for provider '{settings.name}'.")


def get_provider_record(provider_name: str) -> dict[str, object]:
    registry, aliases = _load_provider_registry()
    requested = provider_name.strip().lower()
    resolved = aliases.get(requested, requested)
    raw_entry = registry.get(resolved, {})
    entry = dict(raw_entry) if isinstance(raw_entry, dict) else {}
    entry["name"] = resolved
    entry["requested_name"] = requested
    entry["recommended_models"] = _normalize_model_list(entry.get("recommended_models", []))
    return entry


def get_provider_recommended_models(provider_name: str) -> list[str]:
    record = get_provider_record(provider_name)
    models = record.get("recommended_models", [])
    return list(models) if isinstance(models, list) else []


def _effective_provider_value(value: str, default_value: object) -> str:
    candidate = str(value).strip()
    if candidate:
        return candidate
    default_candidate = str(default_value).strip() if default_value is not None else ""
    return default_candidate


def _as_bool(value: object) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    return str(value).strip().lower() in {"1", "true", "yes", "y", "on"}


def _normalize_base_url(value: str) -> str:
    candidate = value.strip().rstrip("/")
    return candidate


def _normalize_reasoning_token(requested: str) -> str:
    token = " ".join(requested.strip().lower().replace("-", " ").replace("_", " ").split())
    if not token or token == "auto":
        return ""
    if token in {"very high", "xhigh"}:
        return "xhigh"
    return token


def _default_reasoning_effort(model: str) -> str:
    return "medium" if "mini" in model.strip().lower() else "high"


def _model_supports_xhigh_reasoning(model: str) -> bool:
    model_token = model.strip().lower()
    if not model_token:
        return False
    return any(
        marker in model_token
        for marker in (
            "gpt-5.2-pro",
            "gpt-5.2",
            "gpt-5.2-codex",
            "gpt-5.3-codex",
            "gpt-5.4-pro",
            "gpt-5.4",
        )
    )


def _normalize_reasoning_effort(requested: str) -> str:
    token = _normalize_reasoning_token(requested)
    if not token:
        return ""
    allowed = {"minimal", "low", "medium", "high", "xhigh"}
    return token if token in allowed else ""


def _normalize_codex_reasoning_effort(model: str, requested: str) -> tuple[str, str]:
    model_token = model.strip().lower()
    requested_token = _normalize_reasoning_token(requested)
    default_effort = _default_reasoning_effort(model_token)
    if not requested_token:
        return default_effort, ""
    allowed = {"minimal", "low", "medium", "high", "xhigh"}
    if requested_token in allowed:
        if requested_token == "xhigh" and not _model_supports_xhigh_reasoning(model_token):
            warning = (
                f"Unsupported Codex reasoning effort '{requested}' for model '{model or 'default'}'; "
                f"using '{default_effort}' instead."
            )
            return default_effort, warning
        return requested_token, ""
    warning = (
        f"Unsupported Codex reasoning effort '{requested}' for model '{model or 'default'}'; "
        f"using '{default_effort}' instead."
    )
    return default_effort, warning


@dataclass
class WorkspaceTaskResult:
    output_text: str
    synced_files: list[str]
    deleted_files: list[str]
    workspace_root: str


def _build_codex_exec_command(
    codex_exe: str,
    model: str,
    reasoning_effort: str,
    output_path: Path,
    *,
    sandbox: str = "read-only",
    working_dir: Path | None = None,
) -> list[str]:
    command = [
        codex_exe,
        "-a",
        "never",
        "exec",
        "--skip-git-repo-check",
        "--ephemeral",
        "--sandbox",
        sandbox,
        "--color",
        "never",
        "--output-last-message",
        str(output_path),
        "-c",
        f'model_reasoning_effort="{reasoning_effort or "high"}"',
    ]
    if model and model != "local-fallback":
        command.extend(["--model", model])
    if working_dir is not None:
        command.extend(["--cd", str(working_dir)])
    command.append("-")
    return command


def _sync_workspace_tree(target_root: Path, source_root: Path) -> tuple[list[str], list[str]]:
    target_root = Path(target_root).expanduser().resolve()
    source_root = Path(source_root).expanduser().resolve()
    if not target_root.exists() or not source_root.exists():
        return [], []

    target_files: dict[Path, Path] = {}
    source_files: set[Path] = set()
    for path in source_root.rglob("*"):
        if path.is_file():
            source_files.add(path.relative_to(source_root))
    for path in target_root.rglob("*"):
        if path.is_file():
            target_files[path.relative_to(target_root)] = path

    synced: list[str] = []
    for rel_path, temp_file in sorted(target_files.items(), key=lambda item: str(item[0]).lower()):
        destination = source_root / rel_path
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(temp_file, destination)
        synced.append(rel_path.as_posix())

    deleted: list[str] = []
    for rel_path in sorted(source_files - set(target_files.keys()), key=lambda item: str(item).lower(), reverse=True):
        destination = source_root / rel_path
        if destination.exists():
            destination.unlink()
            deleted.append(rel_path.as_posix())

    for directory in sorted(
        [path for path in source_root.rglob("*") if path.is_dir()],
        key=lambda item: len(item.parts),
        reverse=True,
    ):
        try:
            if directory.exists() and not any(directory.iterdir()):
                directory.rmdir()
        except OSError:
            pass

    return synced, deleted


def _http_json_request(method: str, url: str, api_key: str, payload: dict[str, object] | None, timeout: int = 120) -> dict[str, object]:
    headers = {
        "Authorization": f"Bearer {api_key or 'local-openai-compatible'}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "TabletopMaster/1.0",
    }
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    request = urllib_request.Request(url, data=data, headers=headers, method=method.upper())
    try:
        with urllib_request.urlopen(request, timeout=timeout) as response:
            response_bytes = response.read()
    except urllib_error.HTTPError as exc:
        error_bytes = exc.read() if hasattr(exc, "read") else b""
        body = error_bytes.decode("utf-8", errors="replace").strip()
        raise RuntimeError(
            f"OpenAI-compatible request failed ({exc.code}) for {method.upper()} {url}: {body or exc.reason}"
        ) from exc
    except urllib_error.URLError as exc:
        raise RuntimeError(f"OpenAI-compatible request failed for {method.upper()} {url}: {exc.reason}") from exc

    if not response_bytes:
        return {}
    try:
        parsed = json.loads(response_bytes.decode("utf-8"))
    except Exception as exc:
        raise RuntimeError(f"OpenAI-compatible response was not valid JSON from {url}.") from exc
    return parsed if isinstance(parsed, dict) else {}


def _extract_response_text(payload: dict[str, object]) -> str:
    output_text = payload.get("output_text")
    if isinstance(output_text, str) and output_text.strip():
        return output_text.strip()
    if isinstance(output_text, list):
        joined = "\n".join(str(item).strip() for item in output_text if str(item).strip())
        if joined.strip():
            return joined.strip()

    collected: list[str] = []
    output = payload.get("output", [])
    if isinstance(output, list):
        for item in output:
            if not isinstance(item, dict):
                continue
            if isinstance(item.get("text"), str) and str(item.get("text", "")).strip():
                collected.append(str(item.get("text", "")).strip())
            content = item.get("content", [])
            if isinstance(content, list):
                for part in content:
                    if not isinstance(part, dict):
                        continue
                    for key in ["text", "value"]:
                        value = part.get(key)
                        if isinstance(value, str) and value.strip():
                            collected.append(value.strip())
                            break
    return "\n".join(part for part in collected if part).strip()


def _extract_section(prompt: str, heading: str) -> str:
    pattern = rf"{re.escape(heading)}\n(.*?)(?:\n# |\Z)"
    match = re.search(pattern, prompt, flags=re.DOTALL)
    return match.group(1).strip() if match else ""


def _first_bullet(text: str) -> str:
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("- "):
            return stripped[2:]
    return ""


@lru_cache(maxsize=1)
def _load_provider_registry() -> tuple[dict[str, dict[str, object]], dict[str, str]]:
    registry: dict[str, dict[str, object]] = {}
    aliases: dict[str, str] = {}
    sources = [bundled_path("config", "providers.yaml"), user_config_dir() / "providers.yaml"]
    for source in sources:
        if not source.exists():
            continue
        raw = _read_yaml(source)
        payload = raw.get("providers", {}) if isinstance(raw, dict) else {}
        if not isinstance(payload, dict):
            continue
        for name, value in payload.items():
            key = str(name).strip().lower()
            entry = dict(value) if isinstance(value, dict) else {}
            backend = str(entry.get("backend", key)).strip().lower()
            entry["backend"] = backend
            registry[key] = entry
            aliases_value = entry.get("aliases", [])
            for alias in aliases_value if isinstance(aliases_value, list) else []:
                aliases[str(alias).strip().lower()] = key
    if not registry:
        registry = {
            "offline": {"backend": "offline"},
            "openai": {
                "backend": "openai_http",
                "default_base_url": "https://api.openai.com/v1",
                "default_api_key_env": "OPENAI_API_KEY",
                "requires_api_key": True,
                "default_model": "gpt-5",
                "recommended_models": ["gpt-5", "gpt-4.1", "gpt-4.1-mini"],
            },
            "local-openai": {
                "backend": "openai_http",
                "default_base_url": "",
                "default_api_key_env": "LOCAL_OPENAI_API_KEY",
                "requires_api_key": False,
                "default_model": "",
                "recommended_models": [
                    "Qwen/Qwen2.5-7B-Instruct",
                    "Qwen/Qwen2.5-14B-Instruct",
                    "mistralai/Mistral-7B-Instruct-v0.3",
                    "microsoft/Phi-3-mini-4k-instruct",
                    "meta-llama/Llama-3.1-8B-Instruct",
                ],
                "aliases": ["local"],
            },
            "ollama": {
                "backend": "openai_http",
                "default_base_url": "http://localhost:11434/v1",
                "default_api_key_env": "LOCAL_OPENAI_API_KEY",
                "requires_api_key": False,
                "default_model": "qwen2.5",
                "recommended_models": [
                    "qwen2.5",
                    "qwen2.5:14b",
                    "mistral",
                    "phi3:mini",
                    "llama3.1",
                ],
                "aliases": ["ollama-local"],
            },
            "lmstudio": {
                "backend": "openai_http",
                "default_base_url": "http://localhost:1234/v1",
                "default_api_key_env": "LOCAL_OPENAI_API_KEY",
                "requires_api_key": False,
                "default_model": "Qwen/Qwen2.5-7B-Instruct",
                "recommended_models": [
                    "Qwen/Qwen2.5-7B-Instruct",
                    "Qwen/Qwen2.5-14B-Instruct",
                    "mistralai/Mistral-7B-Instruct-v0.3",
                    "microsoft/Phi-3-mini-4k-instruct",
                    "meta-llama/Llama-3.1-8B-Instruct",
                ],
                "aliases": ["lm-studio"],
            },
            "codex": {
                "backend": "codex_cli",
                "default_model": "gpt-5.3-codex",
                "recommended_models": ["gpt-5.3-codex", "gpt-5.2-codex", "gpt-5.1-codex", "codex-mini-latest"],
            },
        }
        aliases = {
            "codex-cli": "codex",
            "chatgpt-login": "codex",
            "local": "local-openai",
        }
    return registry, aliases


def _normalize_model_list(raw: object) -> list[str]:
    if not isinstance(raw, list):
        return []
    models: list[str] = []
    for item in raw:
        model_id = str(item).strip()
        if model_id and model_id not in models:
            models.append(model_id)
    return models


def _read_yaml(path: Path) -> dict:
    content = path.read_text(encoding="utf-8")
    if yaml is not None:
        data = yaml.safe_load(content) or {}
    else:
        data = fallback_load(content) or {}
    return data if isinstance(data, dict) else {}


def find_codex_executable() -> str | None:
    env_override = os.getenv("CODEX_CLI_PATH", "").strip()
    if env_override:
        normalized_override = env_override.strip().strip("'").strip('"')
        if normalized_override and Path(normalized_override).exists():
            return normalized_override

    for name in ["codex", "codex.exe", "codex.cmd"]:
        found = shutil.which(name)
        if found:
            return found

    candidates: list[Path] = []
    appdata = os.getenv("APPDATA")
    localappdata = os.getenv("LOCALAPPDATA")
    userprofile = os.getenv("USERPROFILE")
    if appdata:
        candidates.append(Path(appdata) / "npm" / "codex.cmd")
    if localappdata:
        candidates.append(Path(localappdata) / "Programs" / "codex" / "codex.exe")
    if userprofile:
        candidates.append(Path(userprofile) / "AppData" / "Roaming" / "npm" / "codex.cmd")
        vscode_extensions = Path(userprofile) / ".vscode" / "extensions"
        if vscode_extensions.exists():
            try:
                extension_dirs = [p for p in vscode_extensions.glob("openai.chatgpt-*") if p.is_dir()]
                extension_dirs.sort(key=_vscode_extension_rank, reverse=True)
            except OSError:
                extension_dirs = []
            for extension_dir in extension_dirs:
                candidates.extend(
                    [
                        extension_dir / "bin" / "windows-x86_64" / "codex.exe",
                        extension_dir / "bin" / "windows-x86_64" / "codex.EXE",
                        extension_dir / "bin" / "windows-x86_64" / "codex.cmd",
                    ]
                )

    for candidate in candidates:
        if candidate.exists():
            return str(candidate)
    return None


def _vscode_extension_rank(path: Path) -> tuple[int, ...]:
    # Prefer newer extension versions when multiple ChatGPT extension installs exist.
    name = path.name.lower()
    numeric_parts = [int(piece) for piece in re.findall(r"\d+", name)]
    return tuple(numeric_parts)


def _summarize_codex_exec_failure(details: str) -> str:
    cleaned = details.strip()
    if not cleaned:
        return "No stderr/stdout returned by codex CLI."
    lowered = cleaned.lower()
    tail = cleaned[-1200:]
    if "stream disconnected before completion" in lowered or "error sending request for url" in lowered:
        return (
            "Codex CLI could not reach OpenAI responses endpoint. "
            "Check internet connectivity, VPN/proxy/firewall, then retry. "
            f"Details tail: {tail}"
        )
    if "not logged in" in lowered:
        return "Codex CLI is not logged in. Run codex login."
    return tail
