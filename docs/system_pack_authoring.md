# System Pack Authoring

System-specific behavior should live in a system pack, not inside core code.

## Pack layout

Create a folder under `systems/<system_name>/` with:

- `profile.yaml`
- `character_guide.md`
- `gm_guide.md`
- `rules_notes.md`

Use `systems/_template/` as the starting point.

## `profile.yaml` expectations

The app currently consumes:

- `label`
- `default_role`
- `role_keywords`
- `role_templates`
- `suggested_system_fields`

These fields drive guided character generation and system-aware defaults.

## What belongs in each file

- `profile.yaml`
  - machine-readable defaults for roles, stats, and fields
- `character_guide.md`
  - how character creation should be guided for this system
- `gm_guide.md`
  - adjudication and secrecy guidance specific to the system
- `rules_notes.md`
  - short implementation reminders and caveats

## Integration approach

When a real game system is known:

1. Create a pack scaffold in the app or copy a pack under `systems/<name>/`.
2. Set the campaign `system` to that pack name.
3. Ingest the real rulebooks for that system.
4. Add system-specific house rules separately.
5. Extend the system pack only if the current schema is insufficient.

Core code should only change when the framework itself is missing a needed capability, not for ordinary system content.

## App-supported workflow

The app can now scaffold a new system pack into the user's writable systems directory from either:

- `systems/_template/`
- an existing system pack used as a base

That gives you a starting `profile.yaml` plus the guidance files you need to customize.
