# Tabletop Master

Tabletop Master is a local-first tabletop RPG game master prototype with durable file-backed campaign state, local retrieval, and a local desktop GUI. Development uses a project Conda environment; end users are intended to run a packaged Windows build that already bundles Python.

## Current runtime model

- Bundled application assets stay read-only with the app.
- User-created content is written to a per-user app directory:
  - Windows default: `%LOCALAPPDATA%\TabletopMaster`
- Campaigns, processed rules, modules, settings, and chronicle data are stored there.
- Campaign house rules merge into a campaign-specific active rules document for retrieval.
- The app defaults to the `offline` provider (deterministic fallback). AI-backed runtime providers include `codex` (local Codex CLI session), `openai` (API key), and local OpenAI-compatible runtimes such as `local-openai`, `ollama`, and `lmstudio`.
- With AI providers enabled, most authoring actions (campaign foundation, notes, character drafting/saving, record editing, house-rule normalization) are AI-first with deterministic fallback.
- Codex can optionally run in a scoped workspace-editing mode for file-creation tasks. When enabled, it operates on a temp copy of the current ruleset or campaign folder and only syncs changes back into that folder.

## Developer setup with Miniconda

Use a dedicated project-local Conda env for this repo.

```powershell
conda env create --prefix .\.conda -f environment.yml
conda activate .\.conda
```

If `conda` is not available in PowerShell, use Miniconda Prompt or run:

```powershell
conda init powershell
```

The environment installs the package in editable mode and includes build/test tools.

This `.conda` folder is only for local development and packaging. It is not part of the end-user distribution.

## Run in development

```powershell
tabletop-master
```

The UI supports:

- create/select a campaign (AI-only via `Build Campaign (Interactive)`)
- browse for rulebook/module files and rulebook folders with native file dialogs
- ingest rulebooks and modules from file paths
- batch ingest all supported rulebooks from a folder path
- ingest the bundled sample rulebook and module
- run AI-driven rule/module ingestion and summarization when provider is `codex` or `openai` (fails fast if AI is unavailable or returns invalid structured output)
- browse existing rulebooks/modules and explicitly attach/detach rulebooks and set/clear active module per campaign
- draft and save guided characters
- browse and edit house rules
- browse and edit lore, location, faction, NPC, and character records
- reveal module facts separately from hidden GM-only module context, with automatic reveals on investigative turns
- inspect module-derived hooks, locations, NPCs, treasures, and conflict warnings
- update campaign content through AI-first authoring transforms for notes, records, characters, and house rules
- scaffold new system packs from the built-in template or an existing base pack
- edit world overview and campaign notes
- build campaigns through `Build Campaign (Interactive)` and keep refining them with `Continue Iterating Campaign`
- change runtime provider settings and retrieval limits
- configure AI access directly in GUI Runtime Settings (Codex preset/login status/login launcher, OpenAI API key, and local model discovery/preset selection apply)
- run a GM turn and append to the chronicle

## Start rulebook ingestion now

After activating the project env, you can batch ingest a folder directly:

```powershell
tabletop-master-ingest --folder data/rulebooks/load_rulebooks --campaign fabula-ultima
```

Campaigns must be created in the GUI via AI foundation generation first.
Then use the campaign slug when ingesting from CLI.

For example:

```powershell
tabletop-master-ingest --folder data/rulebooks/load_rulebooks --campaign fabula-ultima
```

If you need to force a local storage location (for example, sandboxed environments), add:

```powershell
tabletop-master-ingest --folder data/rulebooks/load_rulebooks --data-dir .\data
```

The GUI supports folder ingestion via the `Rulebook folder path` field, including a native folder picker.
Rulebook and module ingestion are AI-required by default and will report a direct error if provider setup or structured extraction fails.
Campaign creation is AI-only: you must provide a campaign brief and an available AI provider to create a campaign.

The app uses a PyQt5 GUI runtime.

## Windows packaging

### Build the bundled app

Run from an initialized Conda shell:

```powershell
.\scripts\build_windows.ps1
```

This uses the project-local `.conda` env, builds with PyInstaller, and writes the bundled app to `dist\TabletopMaster`.

### Build only the PyInstaller bundle

```powershell
.\scripts\build_windows.ps1 -SkipInstaller
```

To use a different local prefix env, pass it explicitly:

```powershell
.\scripts\build_windows.ps1 -EnvPrefix .\.conda-alt
```

### Build the Windows installer

The script will also run Inno Setup if `ISCC.exe` is installed in a standard Inno Setup 6 path. Installer output is written to `dist\installer`.

## Runtime configuration

- Default settings are bundled from `config/settings.example.yaml`.
- On first run, a writable copy is created at `%LOCALAPPDATA%\TabletopMaster\config\settings.yaml`.
- Relative `data_dir` values in settings are resolved relative to `%LOCALAPPDATA%\TabletopMaster`.
- Campaign state updates persist current scene, time progression, unresolved threads, and simple location/inventory changes after each turn.
- Each turn also runs an LLM post-turn planner (when AI provider is active) to summarize events, apply reactive world-state updates, and persist hidden GM plans/secrets.
- Major world shifts are cadence-gated by `story_update_interval_turns` so the campaign does not retcon or drift every turn.
- Campaign generation now stores a stable `campaign_blueprint` (premise, fronts, secret truths, long threads) used as continuity anchor during play.
- Module state persists manually revealed facts separately from hidden module chunks.
- Module ingestion also saves a lightweight manifest of hooks, locations, NPCs, treasures, and secrets for campaign-state updates.
- Rulebook ingestion now writes structured option artifacts per rulebook:
  - AI generates concise artifact names/slugs for new ingests (with safe dedupe if names collide)
  - `processed_rules/<slug>.index.json` (canonical classes/species/backgrounds/stats)
  - `processed_rules/<slug>.options.md` (human-readable canonical options)
  - `processed_rules/<slug>.meta.json` (display name + source metadata)
- Active rules assembly merges those canonical option sections into campaign `active_rules.md` for downstream character creation and session retrieval.
- When multiple rulebooks are attached to a campaign, the app now asks AI to synthesize a merged campaign ruleset reference and rewrites:
  - `campaigns/<campaign>/state/ruleset_compendium.md`
  - `campaigns/<campaign>/state/ruleset_compendium.index.json`
  - `campaigns/<campaign>/state/ruleset_compendium.sources.json`
- Active rules now track house-rule conflict warnings when titles overlap or explicit override language is used.
- The offline provider now returns structured impartial adjudication instead of a simple placeholder echo.
- Game-system-specific behavior is intended to live in `systems/<system_name>/` packs rather than hardcoded app logic.
- Provider definitions and aliases are loaded from `config/providers.yaml` (and may be overridden by `%LOCALAPPDATA%\TabletopMaster\config\providers.yaml`).

For Codex ChatGPT-login runtime access, sign in once in your terminal:

```powershell
codex login
```

Then set provider name to `codex` in the app settings UI.
If Windows cannot find `codex`, set `CODEX_CLI_PATH` to the full executable path.

For OpenAI runtime access, install the optional dependency in the Conda env if needed and set:

```powershell
set OPENAI_API_KEY=your_key_here
```

Then update the user settings file to use the `openai` provider.

For a local open-source model runtime, you install the model yourself first, then point the app at the running local server.

- Ollama example: `ollama pull qwen2.5`
- LM Studio example: search for `Qwen/Qwen2.5-7B-Instruct`, download a runnable variant, and start the local server
- Then choose `ollama`, `lmstudio`, or `local-openai` in Runtime Settings and click `Refresh Discovered Models`

## Project layout

```text
app/
  core/        config, runtime paths, and models
  gm/          constitution, context assembly, session orchestration
  gui/         local PyQt5 GUI
  ingest/      source readers and summary builders
  llm/         provider abstraction and implementations
  retrieval/   chunking and lexical retrieval
  storage/     file-based persistence
config/        bundled default settings and provider docs
data/          bundled sample rulebook and module
docs/          authoring guides for extending the framework
packaging/     PyInstaller spec and Inno Setup script
scripts/       build entrypoints
systems/       built-in and template system packs
tests/         persistence, retrieval, and runtime path coverage
```

## Notes

- The current packaged app is Windows-first.
- The desktop UI runtime is PyQt5.
- Mutable runtime data is intentionally not written into the install directory.
- To add a real ruleset, start with [docs/system_pack_authoring.md](/c:/dev/game_master/docs/system_pack_authoring.md) and `systems/_template/`.
- Requirement coverage is tracked in [docs/requirements_matrix.md](/c:/dev/game_master/docs/requirements_matrix.md).
