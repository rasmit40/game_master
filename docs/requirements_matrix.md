# Requirements Matrix

This matrix tracks the original project prompt requirements plus later adjustments.

## Core requirements

1. Provider support (`offline`, API-driven `openai`, Codex CLI `codex`, and local OpenAI-compatible providers like `local-openai`, `ollama`, and `lmstudio`)  
Implemented in `app/llm/providers.py` with provider registry from `config/providers.yaml`; runtime settings in `app/gui/pyqt_app.py`.

2. Rulebook ingestion from files/folders  
Implemented in `app/ingest/pipeline.py`, `app/ingest/service.py`, UI controls in `app/gui/pyqt_app.py`, and CLI in `app/cli_ingest.py` (AI provider path + heuristic fallback).

3. Structured rules summaries for later use  
Implemented in `app/ingest/pipeline.py`, persisted in `app/storage/repository.py`.

4. House rules separate from base rules and merged into active rules  
Implemented in `app/storage/repository.py` (`house_rules/`, `rebuild_active_rules`).

5. Persistent campaign entities and continuity files  
Implemented under `campaigns/<slug>/` in repository storage and state update flow in `app/gm/session.py`.
AI campaign/world scaffolding is implemented in `app/gm/world_builder.py` and wired in the GUI.

6. Module/adventure loading as playable content  
Implemented in `app/ingest/service.py` + module manifests/chunks in `app/storage/repository.py`.

7. Character creation with structured persistence  
Implemented in `app/core/character_builder.py`, UI in `app/gui/pyqt_app.py`, persistence in repository.

8. File-based memory + retrieval (not prompt history only)  
Implemented in `app/gm/context.py`, `app/retrieval/index.py`, and repository-backed records with task-aware retrieval routing and chronicle chunk retrieval.

9. Fair/neutral GM behavior and no automatic player success  
Implemented through constitution + structured offline adjudication in `prompts/gm_constitution.md` and `app/llm/providers.py`.
Session turns also apply a post-turn LLM GM planner (when provider available) for reactive world updates and hidden secret planning in `app/gm/session.py`.
Optional Codex scoped workspace editing is available for file-creation tasks and is limited to the target ruleset or campaign folder.

10. Local GUI with campaign/rules/module/character/session/log/record access  
Implemented in `app/gui/pyqt_app.py`.
The GUI now includes explicit rulebook/module browsers with select + attach/detach and set/clear active module actions.

## Technical requirements

- Python implementation: yes (`app/` package).
- Local GUI: yes (PyQt5).
- Human-readable storage: yes (JSON + Markdown files).
- Retrieval pipeline with compact context assembly: yes.
- GM constitution policy document: yes (`prompts/gm_constitution.md`).

## Later adjustments

- Windows packaging with bundled runtime path strategy: implemented (`packaging/`, `scripts/build_windows.ps1`, `app/core/paths.py`).
- Project-local Conda development env: implemented (`environment.yml`, README workflow).
- System-pack framework for real rulesets: implemented (`systems/`, `app/core/system_profiles.py`, `app/core/system_pack_builder.py`).
- In-app system-pack scaffolding: implemented in `app/gui/pyqt_app.py`.
- Module secret reveal tracking: implemented (`revealed_module_facts` + `module_progress` state paths).
- Hard secret-handling posture for player-facing turns: hidden module chunks are excluded from normal turn prompts and player output is post-filtered for unrevealed hidden fragments.
- Campaign state fact separation includes known (`discovered_facts`), inferred (`inferred_facts`), and hidden (`hidden_gm_facts`) tracks.
- Module manifests now persist encounter and room-key fields alongside hooks/locations/NPCs/treasures/secrets.
- AI-first authoring flow is wired for campaign foundation, notes, character draft/save, records, and house-rule normalization via `app/gm/authoring.py` and `app/gui/pyqt_app.py`.
- Continuity guardrails now include a stored `campaign_blueprint` and cadence-gated major world updates (`story_update_interval_turns`) to reduce story drift across turns.

## Known boundaries

- ChatGPT account sign-in is not embedded into the runtime app. Runtime model access uses provider config; Codex account sign-in is separate from app runtime.
- Local open-source model runtimes are supported via OpenAI-compatible servers; the user installs the model in Ollama, LM Studio, or another compatible server, and the app connects to that runtime.
- Full packaged installer run on a clean end-user machine still requires final external verification.
