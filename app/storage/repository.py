from __future__ import annotations

from pathlib import Path
import re
import shutil
from typing import Any

from app.core.models import Campaign, CampaignRecord, Character, ChronicleEntry, HouseRule, utc_now
from app.storage.files import ensure_dir, read_json, read_text, write_json, write_text
from app.retrieval.index import chunk_text


def slugify(value: str) -> str:
    lowered = value.strip().lower()
    slug = re.sub(r"[^a-z0-9]+", "-", lowered).strip("-")
    return slug or "campaign"


class Repository:
    RECORD_FOLDERS = {"lore", "locations", "factions", "npcs"}

    def __init__(self, root: Path) -> None:
        self.root = root
        self.rulebooks_dir = ensure_dir(root / "rulebooks")
        self.processed_rules_dir = ensure_dir(root / "processed_rules")
        self.rulesets_dir = ensure_dir(self.processed_rules_dir / "rulesets")
        self.modules_dir = ensure_dir(root / "modules")
        self.campaigns_dir = ensure_dir(root / "campaigns")

    def list_campaigns(self) -> list[Campaign]:
        items: list[Campaign] = []
        for metadata in self.campaigns_dir.glob("*/campaign.json"):
            raw = read_json(metadata, {})
            if raw:
                items.append(Campaign(**raw))
        return sorted(items, key=lambda item: item.updated_at, reverse=True)

    def create_campaign(self, name: str, system: str = "generic", description: str = "") -> Campaign:
        slug = slugify(name)
        base = self.campaigns_dir / slug
        ensure_dir(base)
        for folder in [
            "characters",
            "lore",
            "locations",
            "factions",
            "npcs",
            "house_rules",
            "sessions",
            "state",
        ]:
            ensure_dir(base / folder)
        campaign = Campaign(name=name, slug=slug, system=system, description=description)
        write_json(base / "campaign.json", campaign.to_dict())
        write_text(base / "world_overview.md", f"# {name}\n\n{description or 'No overview yet.'}\n")
        write_text(base / "campaign_notes.md", f"# Campaign Notes: {name}\n\nNo notes yet.\n")
        write_text(base / "campaign_plot.md", f"# Campaign Plot: {name}\n\nNo plot outline yet.\n")
        write_text(base / "campaign_info.md", f"# Campaign Info: {name}\n\nNo generated campaign dossier yet.\n")
        write_text(base / "chronicle.md", f"# Chronicle: {name}\n\n")
        write_text(base / "sessions" / "session_summaries.md", f"# Session Summaries: {name}\n\n")
        write_json(
            base / "state" / "campaign_state.json",
            {
                "unresolved_threads": [],
                "inventory": [],
                "treasure_log": [],
                "timekeeping": {"current_day": 1, "current_watch": "Morning"},
                "turn_count": 0,
                "last_major_update_turn": 0,
                "discovered_facts": [],
                "inferred_facts": [],
                "hidden_gm_facts": [],
                "event_summaries": [],
                "revealed_module_facts": {},
                "module_progress": {},
                "campaign_blueprint": {},
                "campaign_role_profile": {},
                "suggested_trails": [],
                "active_rulebooks": [],
                "active_module": "",
                "current_location": "",
                "current_scene": "",
                "npc_states": {},
                "location_states": {},
                "faction_states": {},
                "quest_threads": [],
                "discovered_locations": [],
                "session_summaries": [],
                "last_updated": utc_now(),
            },
        )
        write_text(base / "state" / "active_rules.md", "# Active Rules\n\nNo active rules selected yet.\n")
        write_json(base / "state" / "active_rules.chunks.json", [])
        write_json(base / "state" / "house_rule_conflicts.json", [])
        write_text(base / "state" / "ruleset_compendium.md", "# Campaign Ruleset Compendium\n\nNo campaign ruleset compendium yet.\n")
        write_json(base / "state" / "ruleset_compendium.index.json", {})
        write_json(base / "state" / "ruleset_compendium.sources.json", [])
        return campaign

    def campaign_path(self, slug: str) -> Path:
        return self.campaigns_dir / slug

    def delete_campaign(self, slug: str) -> None:
        target = self.campaign_path(slug)
        if target.exists() and target.is_dir():
            shutil.rmtree(target)

    def get_campaign(self, slug: str) -> Campaign | None:
        raw = read_json(self.campaign_path(slug) / "campaign.json", None)
        return Campaign(**raw) if raw else None

    def update_campaign(self, slug: str, *, name: str | None = None, system: str | None = None, description: str | None = None) -> Campaign | None:
        current = read_json(self.campaign_path(slug) / "campaign.json", None)
        if not current:
            return None
        if name is not None:
            current["name"] = name
        if system is not None:
            current["system"] = system
        if description is not None:
            current["description"] = description
        current["updated_at"] = utc_now()
        write_json(self.campaign_path(slug) / "campaign.json", current)
        return Campaign(**current)

    def save_character(self, slug: str, character: Character) -> None:
        base = self.campaign_path(slug) / "characters"
        write_json(base / f"{character.id}.json", character.to_dict())
        lines = [
            f"# {character.name}",
            "",
            f"- Role: {character.role}",
            f"- Concept: {character.concept or 'n/a'}",
            f"- Ancestry: {character.ancestry or 'n/a'}",
            f"- Background: {character.background or 'n/a'}",
            f"- Drive: {character.drive or 'n/a'}",
            f"- Flaw: {character.flaw or 'n/a'}",
            "",
            "## Notes",
            character.notes or "None.",
            "",
            "## Stats",
        ]
        lines.extend(f"- {key}: {value}" for key, value in character.stats.items())
        if character.bonds:
            lines.extend(["", "## Bonds"])
            lines.extend(f"- {bond}" for bond in character.bonds)
        if character.system_fields:
            lines.extend(["", "## System Fields"])
            lines.extend(f"- {key}: {value}" for key, value in character.system_fields.items())
        write_text(base / f"{character.id}.md", "\n".join(lines) + "\n")
        self.touch_campaign(slug)

    def get_character(self, slug: str, character_id: str) -> dict[str, Any] | None:
        return read_json(self.campaign_path(slug) / "characters" / f"{character_id}.json", None)

    def update_character(self, slug: str, character: Character) -> None:
        character.updated_at = utc_now()
        self.save_character(slug, character)

    def delete_character(self, slug: str, character_id: str) -> None:
        base = self.campaign_path(slug) / "characters"
        for suffix in [".json", ".md"]:
            path = base / f"{character_id}{suffix}"
            if path.exists():
                path.unlink()
        self.touch_campaign(slug)

    def list_characters(self, slug: str) -> list[dict[str, Any]]:
        base = self.campaign_path(slug) / "characters"
        return sorted(
            [read_json(path, {}) for path in base.glob("*.json")],
            key=lambda item: item.get("created_at", ""),
        )

    def append_chronicle(self, slug: str, entry: ChronicleEntry) -> None:
        chronicle_path = self.campaign_path(slug) / "chronicle.md"
        current = read_text(chronicle_path)
        block = (
            f"## {entry.timestamp} [{entry.speaker}]\n\n"
            f"{entry.text}\n\n"
            f"_Context:_ {', '.join(entry.context_used) or 'none'}\n\n"
        )
        write_text(chronicle_path, current + block)
        self.touch_campaign(slug)

    def read_chronicle(self, slug: str) -> str:
        return read_text(self.campaign_path(slug) / "chronicle.md")

    def read_world_overview(self, slug: str) -> str:
        return read_text(self.campaign_path(slug) / "world_overview.md")

    def save_world_overview(self, slug: str, text: str) -> None:
        write_text(self.campaign_path(slug) / "world_overview.md", text.strip() + "\n")
        self.touch_campaign(slug)

    def read_campaign_notes(self, slug: str) -> str:
        return read_text(self.campaign_path(slug) / "campaign_notes.md")

    def save_campaign_notes(self, slug: str, text: str) -> None:
        write_text(self.campaign_path(slug) / "campaign_notes.md", text.strip() + "\n")
        self.touch_campaign(slug)

    def read_campaign_plot(self, slug: str) -> str:
        return read_text(self.campaign_path(slug) / "campaign_plot.md")

    def save_campaign_plot(self, slug: str, text: str) -> None:
        write_text(self.campaign_path(slug) / "campaign_plot.md", text.strip() + "\n")
        self.touch_campaign(slug)

    def read_campaign_info(self, slug: str) -> str:
        info_path = self.campaign_path(slug) / "campaign_info.md"
        if info_path.exists():
            return read_text(info_path)
        world = self.read_world_overview(slug).strip()
        notes = self.read_campaign_notes(slug).strip()
        plot = self.read_campaign_plot(slug).strip()
        return (
            f"# Campaign Info: {slug}\n\n"
            "## World Overview\n"
            f"{world or 'No world overview yet.'}\n\n"
            "## Campaign Notes\n"
            f"{notes or 'No campaign notes yet.'}\n\n"
            "## Campaign Plot\n"
            f"{plot or 'No campaign plot yet.'}\n"
        )

    def save_campaign_info(self, slug: str, text: str) -> None:
        write_text(self.campaign_path(slug) / "campaign_info.md", text.strip() + "\n")
        self.touch_campaign(slug)

    def append_session_summary(self, slug: str, summary: str) -> None:
        path = self.campaign_path(slug) / "sessions" / "session_summaries.md"
        current = read_text(path)
        block = f"## {utc_now()}\n\n{summary.strip()}\n\n"
        write_text(path, current + block)
        self.touch_campaign(slug)

    def read_session_summaries(self, slug: str) -> str:
        return read_text(self.campaign_path(slug) / "sessions" / "session_summaries.md")

    def load_campaign_state(self, slug: str) -> dict[str, Any]:
        return read_json(self.campaign_path(slug) / "state" / "campaign_state.json", {})

    def save_campaign_state(self, slug: str, state: dict[str, Any]) -> None:
        state["last_updated"] = utc_now()
        write_json(self.campaign_path(slug) / "state" / "campaign_state.json", state)
        self.touch_campaign(slug)

    def save_rulebook_artifacts(
        self,
        name: str,
        raw_text: str,
        summary: str,
        chunks: list[dict[str, Any]],
        rules_index: dict[str, Any] | None = None,
        artifact_slug: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        slug = slugify(artifact_slug or name)
        normalized_index = self._normalize_rulebook_index_payload(rules_index or {})

        # Legacy flat artifacts are still written for backward compatibility.
        write_text(self.rulebooks_dir / f"{slug}.md", raw_text)
        write_text(self.processed_rules_dir / f"{slug}.summary.md", summary)
        write_json(self.processed_rules_dir / f"{slug}.chunks.json", chunks)
        write_json(self.processed_rules_dir / f"{slug}.index.json", normalized_index)
        write_text(
            self.processed_rules_dir / f"{slug}.options.md",
            self._render_rulebook_options_markdown(name, normalized_index),
        )
        meta_payload = {
            "slug": slug,
            "display_name": name,
            "updated_at": utc_now(),
            "artifact_kind": "ruleset",
            "source_count": 1,
        }
        if isinstance(metadata, dict):
            meta_payload.update(metadata)
        write_json(self.processed_rules_dir / f"{slug}.meta.json", meta_payload)

        source_slug = slugify(str(meta_payload.get("source_slug") or slug))
        self.save_ruleset_artifacts(
            ruleset_slug=slug,
            display_name=str(meta_payload.get("display_name") or name),
            merged_summary=summary,
            merged_chunks=chunks,
            merged_index=normalized_index,
            sources=[
                {
                    "source_slug": source_slug,
                    "display_name": str(meta_payload.get("source_display_name") or name),
                    "raw_text": raw_text,
                    "summary": summary,
                    "chunks": chunks,
                    "index": normalized_index,
                    "metadata": {
                        "source_slug": source_slug,
                        "source_file_name": str(meta_payload.get("source_file_name") or ""),
                        "source_stem": str(meta_payload.get("source_stem") or ""),
                    },
                }
            ],
            metadata=meta_payload,
        )

    def ruleset_path(self, ruleset_slug: str) -> Path:
        return self.rulesets_dir / slugify(ruleset_slug)

    def save_ruleset_artifacts(
        self,
        ruleset_slug: str,
        display_name: str,
        merged_summary: str,
        merged_chunks: list[dict[str, Any]],
        merged_index: dict[str, Any] | None,
        sources: list[dict[str, Any]],
        metadata: dict[str, Any] | None = None,
        extra_text_files: dict[str, str] | None = None,
    ) -> None:
        normalized_slug = slugify(ruleset_slug or display_name)
        ruleset_dir = ensure_dir(self.ruleset_path(normalized_slug))
        sources_dir = ensure_dir(ruleset_dir / "sources")
        normalized_index = self._normalize_rulebook_index_payload(merged_index or {})

        ruleset_meta: dict[str, Any] = {
            "slug": normalized_slug,
            "display_name": display_name.strip() or normalized_slug,
            "updated_at": utc_now(),
            "artifact_kind": "ruleset",
            "source_count": len(sources),
        }
        if isinstance(metadata, dict):
            ruleset_meta.update(metadata)
        write_json(ruleset_dir / "ruleset.meta.json", ruleset_meta)
        write_text(ruleset_dir / "ruleset.summary.md", merged_summary.strip() + "\n")
        write_json(ruleset_dir / "ruleset.chunks.json", merged_chunks)
        write_json(ruleset_dir / "ruleset.index.json", normalized_index)
        write_text(
            ruleset_dir / "ruleset.options.md",
            self._render_rulebook_options_markdown(ruleset_meta.get("display_name", normalized_slug), normalized_index),
        )
        if isinstance(extra_text_files, dict):
            for relative_name, content in extra_text_files.items():
                name = str(relative_name).strip()
                if not name:
                    continue
                write_text(ruleset_dir / name, str(content).strip() + "\n")

        source_manifest: list[dict[str, Any]] = []
        for index, source in enumerate(sources, start=1):
            source_slug = slugify(str(source.get("source_slug") or source.get("slug") or f"source-{index}"))
            source_display_name = str(source.get("display_name") or source_slug).strip() or source_slug
            raw_text = str(source.get("raw_text") or "")
            summary_text = str(source.get("summary") or "")
            chunk_payload = source.get("chunks", [])
            if not isinstance(chunk_payload, list):
                chunk_payload = []
            index_payload = self._normalize_rulebook_index_payload(source.get("index", {}))
            source_meta = {
                "source_slug": source_slug,
                "display_name": source_display_name,
                "updated_at": utc_now(),
            }
            extra_meta = source.get("metadata")
            if isinstance(extra_meta, dict):
                source_meta.update(extra_meta)

            write_text(sources_dir / f"{source_slug}.raw.md", raw_text)
            write_text(sources_dir / f"{source_slug}.summary.md", summary_text.strip() + "\n")
            write_json(sources_dir / f"{source_slug}.chunks.json", chunk_payload)
            write_json(sources_dir / f"{source_slug}.index.json", index_payload)
            write_json(sources_dir / f"{source_slug}.meta.json", source_meta)
            source_manifest.append(source_meta)
        write_json(ruleset_dir / "ruleset.sources.json", source_manifest)

    def list_rulesets(self) -> list[str]:
        slugs: list[str] = []
        seen: set[str] = set()
        for path in sorted(self.rulesets_dir.iterdir(), key=lambda item: item.name.lower()):
            if not path.is_dir():
                continue
            slug = slugify(path.name)
            if slug in seen:
                continue
            seen.add(slug)
            slugs.append(slug)
        # Legacy fallback: flat files that have not been migrated into ruleset folders.
        for path in sorted(self.rulebooks_dir.glob("*.md"), key=lambda item: item.stem.lower()):
            slug = path.stem
            if slug in seen:
                continue
            seen.add(slug)
            slugs.append(slug)
        return slugs

    def list_rulebooks(self) -> list[str]:
        return self.list_rulesets()

    def resolve_ruleset_slug(self, candidate: str) -> str | None:
        token = slugify(candidate)
        if not token:
            return None
        if self._ruleset_slug_exists(token):
            return token

        available = self.list_rulesets()
        if not available:
            return None

        # Exact alias match from metadata/source manifests.
        for ruleset_slug in available:
            aliases = self._collect_ruleset_aliases(ruleset_slug)
            if token in aliases:
                return ruleset_slug

        # Fuzzy fallback for legacy long slugs (e.g. OCR/archive-heavy file stems).
        token_terms = self._slug_terms(token)
        best_slug = ""
        best_score = 0.0
        for ruleset_slug in available:
            aliases = self._collect_ruleset_aliases(ruleset_slug)
            aliases.add(ruleset_slug)
            local_best = 0.0
            for alias in aliases:
                if not alias:
                    continue
                alias_terms = self._slug_terms(alias)
                overlap = len(token_terms & alias_terms)
                union = len(token_terms | alias_terms)
                ratio = (overlap / union) if union else 0.0
                containment_bonus = 0.2 if (alias in token or token in alias) else 0.0
                length_bonus = min(len(alias), len(token)) / max(len(alias), len(token))
                score = ratio + containment_bonus + (0.15 * length_bonus)
                if overlap < 2:
                    score *= 0.5
                if score > local_best:
                    local_best = score
            if local_best > best_score:
                best_score = local_best
                best_slug = ruleset_slug
        if best_slug and best_score >= 0.62:
            return best_slug
        return None

    def get_ruleset_metadata(self, ruleset_slug: str) -> dict[str, Any]:
        normalized_slug = slugify(ruleset_slug)
        payload = read_json(self.ruleset_path(normalized_slug) / "ruleset.meta.json", {})
        if isinstance(payload, dict) and payload:
            return payload
        legacy = read_json(self.processed_rules_dir / f"{normalized_slug}.meta.json", {})
        if isinstance(legacy, dict) and legacy:
            legacy.setdefault("slug", normalized_slug)
            legacy.setdefault("display_name", legacy.get("display_name") or normalized_slug)
            return legacy
        return {"slug": normalized_slug, "display_name": normalized_slug}

    def get_rulebook_metadata(self, rulebook_slug: str) -> dict[str, Any]:
        return self.get_ruleset_metadata(rulebook_slug)

    def read_ruleset_summary(self, ruleset_slug: str) -> str:
        normalized_slug = slugify(ruleset_slug)
        summary_path = self.ruleset_path(normalized_slug) / "ruleset.summary.md"
        if summary_path.exists():
            return read_text(summary_path)
        return read_text(self.processed_rules_dir / f"{normalized_slug}.summary.md")

    def get_ruleset_index(self, ruleset_slug: str) -> dict[str, list[str]]:
        normalized_slug = slugify(ruleset_slug)
        payload = read_json(self.ruleset_path(normalized_slug) / "ruleset.index.json", {})
        if not isinstance(payload, dict) or not payload:
            payload = read_json(self.processed_rules_dir / f"{normalized_slug}.index.json", {})
        if not isinstance(payload, dict):
            return {}
        return self._normalize_rulebook_index_payload(payload)

    def get_rulebook_index(self, rulebook_slug: str) -> dict[str, list[str]]:
        return self.get_ruleset_index(rulebook_slug)

    def load_ruleset_chunks(self, ruleset_slug: str) -> list[dict[str, Any]]:
        normalized_slug = slugify(ruleset_slug)
        chunks_path = self.ruleset_path(normalized_slug) / "ruleset.chunks.json"
        if chunks_path.exists():
            payload = read_json(chunks_path, [])
            return payload if isinstance(payload, list) else []
        payload = read_json(self.processed_rules_dir / f"{normalized_slug}.chunks.json", [])
        return payload if isinstance(payload, list) else []

    def load_ruleset_raw_chunks(self, ruleset_slug: str, target_words: int = 1400) -> list[dict[str, Any]]:
        normalized_slug = slugify(ruleset_slug)
        ruleset_dir = self.ruleset_path(normalized_slug)
        sources = read_json(ruleset_dir / "ruleset.sources.json", [])
        if not isinstance(sources, list):
            return []
        sources_dir = ruleset_dir / "sources"
        chunks: list[dict[str, Any]] = []
        for index, source in enumerate(sources, start=1):
            if not isinstance(source, dict):
                continue
            source_slug = slugify(str(source.get("source_slug") or source.get("slug") or f"source-{index}"))
            if not source_slug:
                continue
            raw_path = sources_dir / f"{source_slug}.raw.md"
            if not raw_path.exists():
                continue
            raw_text = read_text(raw_path).strip()
            if not raw_text:
                continue
            display_name = str(source.get("display_name") or source_slug).strip() or source_slug
            raw_chunks = chunk_text(raw_text, target_words=target_words) or [raw_text]
            for chunk_index, piece in enumerate(raw_chunks):
                text = str(piece).strip()
                if not text:
                    continue
                chunks.append(
                    {
                        "id": f"ruleset_raw:{normalized_slug}:{source_slug}:{chunk_index}",
                        "source_type": "ruleset_raw",
                        "title": display_name,
                        "ruleset_slug": normalized_slug,
                        "source_slug": source_slug,
                        "chunk_index": chunk_index,
                        "text": text,
                    }
                )
        return chunks

    def save_campaign_ruleset_compendium(
        self,
        slug: str,
        compendium_md: str,
        index_payload: dict[str, Any],
        sources: list[dict[str, Any]] | None = None,
    ) -> None:
        state_dir = self.campaign_path(slug) / "state"
        write_text(state_dir / "ruleset_compendium.md", compendium_md.strip() + "\n")
        write_json(state_dir / "ruleset_compendium.index.json", self._normalize_rulebook_index_payload(index_payload))
        write_json(state_dir / "ruleset_compendium.sources.json", sources or [])
        self.touch_campaign(slug)

    def read_campaign_ruleset_compendium(self, slug: str) -> str:
        return read_text(self.campaign_path(slug) / "state" / "ruleset_compendium.md")

    def load_campaign_ruleset_compendium_index(self, slug: str) -> dict[str, list[str]]:
        payload = read_json(self.campaign_path(slug) / "state" / "ruleset_compendium.index.json", {})
        if not isinstance(payload, dict):
            return {}
        return self._normalize_rulebook_index_payload(payload)

    def load_rule_chunks(self) -> list[dict[str, Any]]:
        chunks: list[dict[str, Any]] = []
        for ruleset_slug in self.list_rulesets():
            chunks.extend(self.load_ruleset_chunks(ruleset_slug))
        return chunks

    def save_module_artifacts(
        self,
        name: str,
        raw_text: str,
        summary: str,
        chunks: list[dict[str, Any]],
        manifest: dict[str, Any] | None = None,
    ) -> None:
        slug = slugify(name)
        module_dir = ensure_dir(self.modules_dir / slug)
        write_text(module_dir / "raw.md", raw_text)
        write_text(module_dir / "summary.md", summary)
        write_json(module_dir / "chunks.json", chunks)
        public_chunks = [chunk for chunk in chunks if chunk.get("visibility") != "hidden"]
        hidden_chunks = [chunk for chunk in chunks if chunk.get("visibility") == "hidden"]
        write_json(module_dir / "public_chunks.json", public_chunks)
        write_json(module_dir / "hidden_chunks.json", hidden_chunks)
        write_json(module_dir / "manifest.json", manifest or {})

    def attach_rulebook(self, slug: str, rulebook_name: str) -> None:
        state = self.load_campaign_state(slug)
        active = state.setdefault("active_rulebooks", [])
        rulebook_slug = self.resolve_ruleset_slug(rulebook_name) or slugify(rulebook_name)
        if rulebook_slug not in active:
            active.append(rulebook_slug)
        self.save_campaign_state(slug, state)

    def detach_rulebook(self, slug: str, rulebook_name: str) -> None:
        state = self.load_campaign_state(slug)
        requested_slug = slugify(rulebook_name)
        resolved_slug = self.resolve_ruleset_slug(rulebook_name)
        active = []
        for item in state.get("active_rulebooks", []):
            token = slugify(str(item))
            if not token:
                continue
            if token == requested_slug:
                continue
            if resolved_slug and token == resolved_slug:
                continue
            active.append(token)
        state["active_rulebooks"] = active
        self.save_campaign_state(slug, state)

    def get_active_rulebooks(self, slug: str) -> list[str]:
        state = self.load_campaign_state(slug)
        raw_items = [str(item).strip() for item in state.get("active_rulebooks", []) if str(item).strip()]
        normalized: list[str] = []
        changed = False
        for item in raw_items:
            token = slugify(item)
            if not token:
                changed = True
                continue
            resolved = self.resolve_ruleset_slug(token)
            if resolved:
                if resolved not in normalized:
                    normalized.append(resolved)
                if resolved != token:
                    changed = True
                continue
            if self._ruleset_slug_exists(token):
                if token not in normalized:
                    normalized.append(token)
                continue
            changed = True
        if changed or normalized != raw_items:
            state["active_rulebooks"] = normalized
            self.save_campaign_state(slug, state)
        return normalized

    def set_active_module(self, slug: str, module_name: str) -> None:
        state = self.load_campaign_state(slug)
        state["active_module"] = slugify(module_name)
        self.save_campaign_state(slug, state)

    def clear_active_module(self, slug: str) -> None:
        state = self.load_campaign_state(slug)
        state["active_module"] = ""
        self.save_campaign_state(slug, state)

    def save_house_rule(self, slug: str, house_rule: HouseRule) -> None:
        base = self.campaign_path(slug) / "house_rules"
        write_json(base / f"{house_rule.id}.json", house_rule.to_dict())
        content = [
            f"# {house_rule.title}",
            "",
            "## Rule",
            house_rule.text,
        ]
        content.extend(["", f"## Precedence", house_rule.precedence])
        if house_rule.rationale:
            content.extend(["", "## Rationale", house_rule.rationale])
        write_text(base / f"{house_rule.id}.md", "\n".join(content) + "\n")
        self.touch_campaign(slug)

    def list_house_rules(self, slug: str) -> list[dict[str, Any]]:
        base = self.campaign_path(slug) / "house_rules"
        return sorted(
            [read_json(path, {}) for path in base.glob("*.json")],
            key=lambda item: item.get("updated_at", ""),
            reverse=True,
        )

    def get_house_rule(self, slug: str, house_rule_id: str) -> dict[str, Any] | None:
        return read_json(self.campaign_path(slug) / "house_rules" / f"{house_rule_id}.json", None)

    def update_house_rule(self, slug: str, house_rule: HouseRule) -> None:
        house_rule.updated_at = utc_now()
        self.save_house_rule(slug, house_rule)

    def delete_house_rule(self, slug: str, house_rule_id: str) -> None:
        base = self.campaign_path(slug) / "house_rules"
        for suffix in [".json", ".md"]:
            path = base / f"{house_rule_id}{suffix}"
            if path.exists():
                path.unlink()
        self.touch_campaign(slug)

    def save_record(self, slug: str, record: CampaignRecord) -> None:
        if record.record_type not in self.RECORD_FOLDERS:
            raise ValueError(f"Unsupported record type: {record.record_type}")
        base = self.campaign_path(slug) / record.record_type
        write_json(base / f"{record.id}.json", record.to_dict())
        body = [
            f"# {record.title}",
            "",
            f"Type: {record.record_type}",
            f"Tags: {', '.join(record.tags) if record.tags else 'none'}",
            f"Visibility: {'hidden' if record.hidden else 'public'}",
            "",
            record.body,
        ]
        write_text(base / f"{record.id}.md", "\n".join(body) + "\n")
        self.touch_campaign(slug)

    def delete_record(self, slug: str, record_type: str, record_id: str) -> None:
        if record_type not in self.RECORD_FOLDERS:
            raise ValueError(f"Unsupported record type: {record_type}")
        base = self.campaign_path(slug) / record_type
        for suffix in [".json", ".md"]:
            path = base / f"{record_id}{suffix}"
            if path.exists():
                path.unlink()
        self.touch_campaign(slug)

    def get_record(self, slug: str, record_type: str, record_id: str) -> dict[str, Any] | None:
        if record_type not in self.RECORD_FOLDERS:
            raise ValueError(f"Unsupported record type: {record_type}")
        return read_json(self.campaign_path(slug) / record_type / f"{record_id}.json", None)

    def update_record(self, slug: str, record: CampaignRecord) -> None:
        record.updated_at = utc_now()
        self.save_record(slug, record)

    def list_records(self, slug: str, record_type: str) -> list[dict[str, Any]]:
        if record_type not in self.RECORD_FOLDERS:
            raise ValueError(f"Unsupported record type: {record_type}")
        base = self.campaign_path(slug) / record_type
        return sorted(
            [read_json(path, {}) for path in base.glob("*.json")],
            key=lambda item: item.get("updated_at", ""),
            reverse=True,
        )

    def read_record_markdown(self, slug: str, record_type: str) -> list[dict[str, str]]:
        if record_type not in self.RECORD_FOLDERS:
            raise ValueError(f"Unsupported record type: {record_type}")
        base = self.campaign_path(slug) / record_type
        return [
            {"id": path.stem, "record_type": record_type, "text": read_text(path), "title": path.stem}
            for path in base.glob("*.md")
        ]

    def list_modules(self) -> list[str]:
        return sorted([path.name for path in self.modules_dir.iterdir() if path.is_dir()])

    def load_module_chunks(self, module_slug: str | None = None) -> list[dict[str, Any]]:
        return self.load_module_chunks_by_visibility(module_slug, visibility="all")

    def get_module_manifest(self, module_slug: str) -> dict[str, Any]:
        return read_json(self.modules_dir / module_slug / "manifest.json", {})

    def load_module_chunks_by_visibility(self, module_slug: str | None = None, visibility: str = "all") -> list[dict[str, Any]]:
        chunks: list[dict[str, Any]] = []
        candidates = [self.modules_dir / module_slug] if module_slug else [path for path in self.modules_dir.iterdir() if path.is_dir()]
        for directory in candidates:
            if directory.exists():
                if visibility == "public":
                    payload = read_json(directory / "public_chunks.json", None)
                    chunks.extend(payload if payload is not None else [chunk for chunk in read_json(directory / "chunks.json", []) if chunk.get("visibility") != "hidden"])
                elif visibility == "hidden":
                    payload = read_json(directory / "hidden_chunks.json", None)
                    chunks.extend(payload if payload is not None else [chunk for chunk in read_json(directory / "chunks.json", []) if chunk.get("visibility") == "hidden"])
                else:
                    chunks.extend(read_json(directory / "chunks.json", []))
        return chunks

    def touch_campaign(self, slug: str) -> None:
        path = self.campaign_path(slug) / "campaign.json"
        raw = read_json(path, {})
        if raw:
            raw["updated_at"] = utc_now()
            write_json(path, raw)

    def rebuild_active_rules(self, slug: str) -> str:
        state = self.load_campaign_state(slug)
        active_rulebooks = [str(item).strip() for item in state.get("active_rulebooks", []) if str(item).strip()]
        sections = ["# Active Rules", ""]
        chunk_payload: list[dict[str, Any]] = []
        missing_ruleset_summaries: list[str] = []

        if not active_rulebooks:
            sections.extend(
                [
                    "No rulesets selected for this campaign.",
                    "Attach at least one ingested ruleset before world building or play.",
                    "",
                ]
            )

        for rulebook_slug in active_rulebooks:
            summary_text = self.read_ruleset_summary(rulebook_slug).strip()
            if summary_text:
                index_payload = self.get_ruleset_index(rulebook_slug)
                if index_payload:
                    summary_text = self._append_rulebook_index_sections(summary_text, index_payload)
                ruleset_meta = self.get_ruleset_metadata(rulebook_slug)
                display_name = str(ruleset_meta.get("display_name") or rulebook_slug)
                sections.extend([f"## Ruleset: {display_name} ({rulebook_slug})", summary_text, ""])
                chunk_payload.append(
                    {
                        "id": f"active-ruleset:{rulebook_slug}",
                        "source_type": "active_rules",
                        "title": display_name,
                        "text": summary_text,
                    }
                )
                if index_payload:
                    chunk_payload.append(
                        {
                            "id": f"active-ruleset-index:{rulebook_slug}",
                            "source_type": "active_rules_index",
                            "title": f"{display_name} options",
                            "text": self._render_rulebook_options_markdown(rulebook_slug, index_payload),
                        }
                    )
            else:
                missing_ruleset_summaries.append(rulebook_slug)

        if missing_ruleset_summaries:
            sections.extend(["## Missing Rule Summaries"])
            sections.extend(f"- {item}" for item in missing_ruleset_summaries)
            sections.extend(
                [
                    "",
                    "Re-ingest these rulesets to regenerate summaries, then keep them attached.",
                    "",
                ]
            )
        if active_rulebooks and not chunk_payload:
            sections.extend(
                [
                    "No selected ruleset summaries were available to build active rules.",
                    "",
                ]
            )

        compendium_text = self.read_campaign_ruleset_compendium(slug).strip()
        compendium_index = self.load_campaign_ruleset_compendium_index(slug)
        has_compendium = bool(compendium_text) and "No campaign ruleset compendium yet." not in compendium_text
        if has_compendium:
            sections.extend(["## Campaign Ruleset Compendium", compendium_text, ""])
            chunk_payload.append(
                {
                    "id": f"active-rules-compendium:{slug}",
                    "source_type": "active_rules_compendium",
                    "title": f"{slug} ruleset compendium",
                    "text": compendium_text,
                }
            )
            if compendium_index:
                chunk_payload.append(
                    {
                        "id": f"active-rules-compendium-index:{slug}",
                        "source_type": "active_rules_index",
                        "title": f"{slug} ruleset canonical options",
                        "text": self._render_rulebook_options_markdown(f"{slug}-compendium", compendium_index),
                    }
                )

        house_rules = self.list_house_rules(slug)
        conflicts: list[dict[str, Any]] = []
        if house_rules:
            sections.extend(["## House Rules", ""])
            seen_titles: dict[str, str] = {}
            for house_rule in house_rules:
                text = house_rule.get("text", "")
                title = house_rule.get("title", "house-rule")
                precedence = house_rule.get("precedence", "additive")
                if precedence == "override":
                    sections.extend([f"### {title} [override]", "_This house rule overrides baseline guidance when applicable._", text, ""])
                elif precedence == "interpretation":
                    sections.extend([f"### {title} [interpretation]", "_This house rule is a table interpretation of an unclear rule._", text, ""])
                else:
                    sections.extend([f"### {title} [additive]", text, ""])
                title_key = slugify(title)
                if title_key in seen_titles:
                    conflicts.append(
                        {
                            "type": "duplicate_title",
                            "title": title,
                            "message": f"House rule title overlaps with {seen_titles[title_key]}.",
                        }
                    )
                else:
                    seen_titles[title_key] = title
                if precedence == "override" or any(token in text.lower() for token in ["override", "instead", "ignore", "replace"]):
                    conflicts.append(
                        {
                            "type": "override_language",
                            "title": title,
                            "message": f"House rule precedence is '{precedence}' and may supersede baseline rules during play.",
                        }
                    )
                chunk_payload.append(
                    {
                        "id": f"house-rule:{house_rule.get('id', title)}",
                        "source_type": "house_rules",
                        "title": title,
                        "precedence": precedence,
                        "text": text,
                    }
                )

        merged = "\n".join(sections).strip() + "\n"
        state_dir = self.campaign_path(slug) / "state"
        write_text(state_dir / "active_rules.md", merged)
        write_json(state_dir / "active_rules.chunks.json", chunk_payload)
        write_json(state_dir / "house_rule_conflicts.json", conflicts)
        self.touch_campaign(slug)
        return merged

    def read_active_rules(self, slug: str) -> str:
        rules_path = self.campaign_path(slug) / "state" / "active_rules.md"
        active_rules = read_text(rules_path)
        selected_rulebooks = self.get_active_rulebooks(slug)
        has_rulebook_sections = "## Ruleset:" in active_rules
        has_house_rule_sections = "## House Rules" in active_rules
        has_compendium_section = "## Campaign Ruleset Compendium" in active_rules
        has_canonical_sections = (
            "## Canonical Classes Or Jobs" in active_rules
            or "## Canonical Species Or Ancestries" in active_rules
        )
        has_selection_warning = "No rulesets selected for this campaign." in active_rules
        has_missing_summary_warning = "## Missing Rule Summaries" in active_rules
        compendium_exists = "No campaign ruleset compendium yet." not in self.read_campaign_ruleset_compendium(slug)
        has_index_payloads = any(
            (self.ruleset_path(rulebook_slug) / "ruleset.index.json").exists()
            or (self.processed_rules_dir / f"{rulebook_slug}.index.json").exists()
            for rulebook_slug in selected_rulebooks
        )
        should_rebuild = (
            not active_rules.strip()
            or "No active rules selected yet." in active_rules
            or (not selected_rulebooks and not has_selection_warning)
            or (bool(selected_rulebooks) and compendium_exists and not has_compendium_section)
            or (bool(selected_rulebooks) and has_index_payloads and not has_canonical_sections)
            or (
                bool(selected_rulebooks)
                and not has_rulebook_sections
                and not has_missing_summary_warning
                and not has_house_rule_sections
            )
        )
        if should_rebuild:
            try:
                return self.rebuild_active_rules(slug)
            except PermissionError:
                return active_rules
        return active_rules

    def load_active_rule_chunks(self, slug: str) -> list[dict[str, Any]]:
        return read_json(self.campaign_path(slug) / "state" / "active_rules.chunks.json", [])

    def load_house_rule_conflicts(self, slug: str) -> list[dict[str, Any]]:
        return read_json(self.campaign_path(slug) / "state" / "house_rule_conflicts.json", [])

    def reveal_module_fact(self, slug: str, module_slug: str, fact: str) -> None:
        state = self.load_campaign_state(slug)
        revealed = state.setdefault("revealed_module_facts", {})
        facts = revealed.setdefault(module_slug, [])
        if fact not in facts:
            facts.append(fact)
        progress = state.setdefault("module_progress", {}).setdefault(module_slug, {})
        progress.setdefault("revealed_secrets", [])
        if fact not in progress["revealed_secrets"]:
            progress["revealed_secrets"].append(fact)
        self.save_campaign_state(slug, state)

    def get_revealed_module_facts(self, slug: str, module_slug: str | None = None) -> list[str]:
        state = self.load_campaign_state(slug)
        revealed = state.get("revealed_module_facts", {})
        if module_slug:
            return list(revealed.get(module_slug, []))
        facts: list[str] = []
        for items in revealed.values():
            facts.extend(items)
        return facts

    def get_module_progress(self, slug: str, module_slug: str) -> dict[str, Any]:
        state = self.load_campaign_state(slug)
        progress = state.setdefault("module_progress", {})
        return progress.setdefault(
            module_slug,
            {
                "revealed_secrets": [],
                "discovered_locations": [],
                "encountered_npcs": [],
                "claimed_treasures": [],
            },
        )

    def _ruleset_slug_exists(self, ruleset_slug: str) -> bool:
        token = slugify(ruleset_slug)
        if not token:
            return False
        checks = [
            self.ruleset_path(token),
            self.rulebooks_dir / f"{token}.md",
            self.processed_rules_dir / f"{token}.summary.md",
            self.processed_rules_dir / f"{token}.chunks.json",
            self.processed_rules_dir / f"{token}.index.json",
            self.processed_rules_dir / f"{token}.options.md",
            self.processed_rules_dir / f"{token}.meta.json",
        ]
        return any(path.exists() for path in checks)

    def _collect_ruleset_aliases(self, ruleset_slug: str) -> set[str]:
        aliases: set[str] = {slugify(ruleset_slug)}
        meta = self.get_ruleset_metadata(ruleset_slug)
        for key in ["display_name", "source_dir_name", "source_slug", "source_stem", "source_file_name"]:
            value = str(meta.get(key, "")).strip()
            if not value:
                continue
            aliases.add(slugify(Path(value).stem))
            aliases.add(slugify(value))

        ruleset_dir = self.ruleset_path(ruleset_slug)
        sources = read_json(ruleset_dir / "ruleset.sources.json", [])
        if isinstance(sources, list):
            for item in sources[:120]:
                if not isinstance(item, dict):
                    continue
                for key in ["source_slug", "display_name", "source_stem", "source_file_name"]:
                    value = str(item.get(key, "")).strip()
                    if not value:
                        continue
                    aliases.add(slugify(Path(value).stem))
                    aliases.add(slugify(value))
        return {alias for alias in aliases if alias}

    def _slug_terms(self, value: str) -> set[str]:
        stop_terms = {
            "the",
            "and",
            "for",
            "from",
            "book",
            "books",
            "rules",
            "rulebook",
            "ruleset",
            "archive",
            "scan",
            "screen",
            "edition",
            "guide",
        }
        terms = {part for part in slugify(value).split("-") if len(part) > 2}
        return {term for term in terms if term not in stop_terms}

    def _normalize_rulebook_index_payload(self, payload: dict[str, Any]) -> dict[str, list[str]]:
        normalized: dict[str, list[str]] = {}
        for key in ["classes_or_jobs", "species_or_ancestries", "backgrounds", "key_stats"]:
            values = payload.get(key, [])
            if not isinstance(values, list):
                continue
            items: list[str] = []
            seen: set[str] = set()
            for value in values:
                token = str(value).strip()
                if not token:
                    continue
                lowered = token.lower()
                if lowered in seen:
                    continue
                seen.add(lowered)
                items.append(token)
                if len(items) >= 80:
                    break
            if items:
                normalized[key] = items
        return normalized

    def _render_rulebook_options_markdown(self, name: str, index_payload: dict[str, list[str]]) -> str:
        lines = [f"# Ruleset Options: {name}", ""]
        mapping = [
            ("classes_or_jobs", "## Canonical Classes Or Jobs"),
            ("species_or_ancestries", "## Canonical Species Or Ancestries"),
            ("backgrounds", "## Canonical Backgrounds"),
            ("key_stats", "## Canonical Key Stats"),
        ]
        for key, heading in mapping:
            values = index_payload.get(key, [])
            if not values:
                continue
            lines.append(heading)
            lines.extend(f"- {item}" for item in values)
            lines.append("")
        if len(lines) <= 2:
            lines.extend(["No canonical options extracted yet.", ""])
        return "\n".join(lines).strip() + "\n"

    def _append_rulebook_index_sections(self, summary: str, index_payload: dict[str, list[str]]) -> str:
        body = summary.strip()
        if not body:
            return summary
        mapping = [
            ("classes_or_jobs", "## Canonical Classes Or Jobs"),
            ("species_or_ancestries", "## Canonical Species Or Ancestries"),
            ("backgrounds", "## Canonical Backgrounds"),
            ("key_stats", "## Canonical Key Stats"),
        ]
        for key, heading in mapping:
            values = index_payload.get(key, [])
            if not values:
                continue
            if heading in body:
                continue
            body += "\n\n" + heading + "\n" + "\n".join(f"- {item}" for item in values[:80])
        return body.strip() + "\n"

    def save_module_progress(self, slug: str, module_slug: str, progress_payload: dict[str, Any]) -> None:
        state = self.load_campaign_state(slug)
        progress = state.setdefault("module_progress", {})
        progress[module_slug] = progress_payload
        self.save_campaign_state(slug, state)
