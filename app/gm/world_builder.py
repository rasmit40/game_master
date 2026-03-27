from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any, Callable

from app.core.config import AppSettings
from app.core.models import CampaignRecord, utc_now
from app.core.paths import bundled_path
from app.llm.providers import OfflineProvider, create_provider
from app.retrieval.index import retrieve
from app.storage.repository import Repository


class CampaignBuilderService:
    INTERACTIVE_SESSION_KEY = "worldbuild_session"
    BLUEPRINT_LIST_LIMITS = {
        "stable_facts": 16,
        "fronts": 16,
        "secret_truths": 16,
        "long_threads": 20,
        "major_arcs": 12,
        "opening_situations": 12,
        "pressure_clocks": 12,
        "likely_turning_points": 12,
        "endgame_vectors": 12,
        "suggested_trails": 16,
    }
    MINIMUM_HIDDEN_SURPRISES = 8
    ProgressCallback = Callable[[int, str], None] | None

    def __init__(self, root: Path, settings: AppSettings, repository: Repository) -> None:
        self.root = root
        self.settings = settings
        self.repository = repository
        self.provider = None
        self.provider_error: str | None = None
        self.last_role_profile_debug: str = ""
        self._last_role_profile_repair_response: str = ""
        self.worldbuilder_prompt = self._load_prompt("worldbuilder.md")
        if settings.provider.name.strip().lower() != "offline":
            try:
                candidate = create_provider(settings.provider)
                if isinstance(candidate, OfflineProvider):
                    self.provider_error = "Provider resolved to offline mode."
                else:
                    self.provider = candidate
            except Exception as exc:  # pragma: no cover - defensive fallback
                self.provider_error = str(exc)

    def _report_progress(self, progress_callback: ProgressCallback, percent: int, message: str) -> None:
        if progress_callback is None:
            return
        try:
            progress_callback(max(0, min(100, int(percent))), str(message))
        except Exception:  # pragma: no cover - progress reporting should never break work
            pass

    def _build_ruleset_raw_fallback_context(
        self,
        campaign_slug: str,
        campaign_name: str,
        system_name: str,
        brief: str,
        active_rules: str,
        max_chunks: int = 3,
    ) -> str:
        selected_rulebooks = self.repository.get_active_rulebooks(campaign_slug)
        if not selected_rulebooks:
            return "No raw rulebook fallback retrieved."
        raw_chunks: list[dict[str, Any]] = []
        for ruleset_slug in selected_rulebooks:
            raw_chunks.extend(self.repository.load_ruleset_raw_chunks(ruleset_slug))
        if not raw_chunks:
            return "No raw rulebook fallback retrieved."
        query = "\n".join([campaign_name, system_name, brief[:4000], active_rules[:6000]]).strip()
        matches = retrieve(query, raw_chunks, limit=max(1, max_chunks))
        if not matches:
            return "No raw rulebook fallback retrieved."
        return "\n\n".join(
            f"## {chunk.get('title', 'untitled')} ({chunk.get('source_slug', 'unknown')})\n{chunk.get('text', '')}"
            for chunk in matches
            if str(chunk.get("text", "")).strip()
        ) or "No raw rulebook fallback retrieved."

    def generate_campaign_foundation(
        self,
        campaign_slug: str,
        brief: str = "",
        require_ai: bool = False,
        progress_callback: ProgressCallback = None,
    ) -> dict[str, Any]:
        campaign = self.repository.get_campaign(campaign_slug)
        if not campaign:
            raise ValueError(f"Campaign not found: {campaign_slug}")
        if require_ai and not self.provider:
            reason = self.provider_error or "AI provider is not configured."
            raise RuntimeError(reason)
        self._report_progress(progress_callback, 5, f"Loading ruleset for {campaign.name}")
        active_rules = self._require_selected_ruleset(campaign_slug)
        self._report_progress(progress_callback, 15, f"Generating campaign foundation for {campaign.name}")
        payload = self._generate_payload(campaign_slug, campaign.name, campaign.system, brief, active_rules)
        mode = "ai" if payload.get("_mode") == "ai" else "fallback"
        if require_ai and mode != "ai":
            reason = self.provider_error or "AI provider did not return a valid campaign foundation payload."
            raise RuntimeError(reason)

        world_overview_md = payload.get("world_overview_md", "").strip()
        campaign_notes_md = payload.get("campaign_notes_md", "").strip()
        campaign_plot_md = payload.get("campaign_plot_md", "").strip()
        if world_overview_md:
            self.repository.save_world_overview(campaign_slug, world_overview_md)
        if campaign_notes_md:
            self.repository.save_campaign_notes(campaign_slug, campaign_notes_md)
        if campaign_plot_md:
            self.repository.save_campaign_plot(campaign_slug, campaign_plot_md)

        created_counts = {"lore": 0, "locations": 0, "factions": 0, "npcs": 0}
        self._report_progress(progress_callback, 55, f"Saving campaign records for {campaign.name}")
        for record_type in sorted(Repository.RECORD_FOLDERS):
            created_counts[record_type] += self._save_generated_records(
                campaign_slug,
                record_type,
                self._coerce_records(payload.get(record_type, [])),
            )
        expansion_counts = self._expand_record_sets(
            campaign_slug,
            campaign_name=campaign.name,
            system_name=campaign.system,
            brief=brief,
            active_rules=active_rules,
        )
        for record_type, amount in expansion_counts.items():
            created_counts[record_type] += amount

        state = self.repository.load_campaign_state(campaign_slug)
        blueprint = self._coerce_blueprint(payload.get("campaign_blueprint"))
        if blueprint:
            state["campaign_blueprint"] = blueprint
            existing_hidden = state.setdefault("hidden_gm_facts", [])
            state["hidden_gm_facts"] = self._merge_unique(
                existing_hidden,
                [f"Blueprint secret: {item}" for item in blueprint.get("secret_truths", [])],
                limit=40,
            )
        unresolved = state.setdefault("unresolved_threads", [])
        for item in payload.get("unresolved_threads", []):
            candidate = str(item).strip()
            if candidate and candidate not in unresolved:
                unresolved.append(candidate)
        state["unresolved_threads"] = unresolved[-16:]

        suggested_trails = self._coerce_suggested_trails(payload.get("suggested_trails", []), limit=24)
        if not suggested_trails and blueprint:
            suggested_trails = self._coerce_suggested_trails(blueprint.get("suggested_trails", []), limit=24)
        if suggested_trails:
            state["suggested_trails"] = self._merge_unique(
                state.setdefault("suggested_trails", []),
                suggested_trails,
                limit=24,
            )

        if campaign_plot_md:
            state["campaign_plot_excerpt"] = "\n".join(campaign_plot_md.splitlines()[:20]).strip()

        effective_world_overview = world_overview_md or self.repository.read_world_overview(campaign_slug)
        effective_campaign_plot = campaign_plot_md or self.repository.read_campaign_plot(campaign_slug)
        canonical_roles, canonical_ancestries = self._derive_canonical_character_axes(
            campaign_slug=campaign_slug,
            campaign_name=campaign.name,
            system_name=campaign.system,
            active_rules=active_rules,
            world_overview_md=effective_world_overview,
            campaign_plot_md=effective_campaign_plot,
            brief=brief,
        )
        role_profile = self._generate_campaign_role_profile(
            campaign_slug=campaign_slug,
            campaign_name=campaign.name,
            system_name=campaign.system,
            brief=brief,
            active_rules=active_rules,
            world_overview_md=effective_world_overview,
            campaign_plot_md=effective_campaign_plot,
            canonical_roles=canonical_roles,
            canonical_ancestries=canonical_ancestries,
        )
        if role_profile:
            state["campaign_role_profile"] = role_profile

        hidden_surprises_added = self._ensure_hidden_surprises(
            state,
            campaign_name=campaign.name,
            system_name=campaign.system,
            brief=brief,
            active_rules=active_rules,
            world_overview_md=self.repository.read_world_overview(campaign_slug),
            campaign_plot_md=self.repository.read_campaign_plot(campaign_slug),
            target=self.MINIMUM_HIDDEN_SURPRISES,
        )

        self._report_progress(progress_callback, 90, f"Finalizing campaign state for {campaign.name}")
        self.repository.save_campaign_state(campaign_slug, state)
        self._maybe_refine_campaign_workspace(
            campaign_slug=campaign_slug,
            campaign_name=campaign.name,
            progress_callback=progress_callback,
        )
        self._refresh_campaign_info(campaign_slug, campaign, created_counts=self._current_record_counts(campaign_slug))

        return {
            "mode": mode,
            "world_overview_updated": bool(world_overview_md),
            "campaign_notes_updated": bool(campaign_notes_md),
            "campaign_plot_updated": bool(campaign_plot_md),
            "campaign_info_updated": True,
            "hidden_surprises_added": hidden_surprises_added,
            **created_counts,
        }

    def backfill_existing_campaign(
        self,
        campaign_slug: str,
        brief: str = "",
        require_ai: bool = False,
        progress_callback: ProgressCallback = None,
    ) -> dict[str, Any]:
        campaign = self.repository.get_campaign(campaign_slug)
        if not campaign:
            raise ValueError(f"Campaign not found: {campaign_slug}")
        if require_ai and not self.provider:
            reason = self.provider_error or "AI provider is not configured."
            raise RuntimeError(reason)

        self._report_progress(progress_callback, 5, f"Loading campaign state for {campaign.name}")
        active_rules = self._require_selected_ruleset(campaign_slug)
        world_overview_md = self.repository.read_world_overview(campaign_slug)
        campaign_notes_md = self.repository.read_campaign_notes(campaign_slug)
        campaign_plot_md = self.repository.read_campaign_plot(campaign_slug)
        state = self.repository.load_campaign_state(campaign_slug)

        status = self._campaign_backfill_status(campaign_slug, world_overview_md, campaign_notes_md, campaign_plot_md, state)
        if status.get("nothing_missing"):
            self._refresh_campaign_info(campaign_slug, campaign, created_counts=self._current_record_counts(campaign_slug))
            return {
                "mode": "noop",
                "nothing_missing": True,
                "world_overview_filled": False,
                "campaign_notes_filled": False,
                "campaign_plot_filled": False,
                "blueprint_filled": False,
                "suggested_trails_added": 0,
                "role_profile_filled": False,
                "lore": 0,
                "locations": 0,
                "factions": 0,
                "npcs": 0,
            }

        payload = self._generate_backfill_payload(
            campaign_slug=campaign_slug,
            campaign_name=campaign.name,
            system_name=campaign.system,
            brief=brief,
            active_rules=active_rules,
            world_overview_md=world_overview_md,
            campaign_notes_md=campaign_notes_md,
            campaign_plot_md=campaign_plot_md,
            status=status,
        )
        mode = "ai" if payload.get("_mode") == "ai" else "fallback"
        if require_ai and mode != "ai":
            reason = self.provider_error or "AI provider did not return a valid backfill payload."
            raise RuntimeError(reason)

        self._report_progress(progress_callback, 45, f"Filling missing campaign sections for {campaign.name}")
        world_filled = False
        notes_filled = False
        plot_filled = False
        if status.get("world_missing"):
            world_candidate = str(payload.get("world_overview_md", "")).strip()
            if world_candidate:
                self.repository.save_world_overview(campaign_slug, world_candidate)
                world_filled = True
        if status.get("notes_missing"):
            notes_candidate = str(payload.get("campaign_notes_md", "")).strip()
            if notes_candidate:
                self.repository.save_campaign_notes(campaign_slug, notes_candidate)
                notes_filled = True
        if status.get("plot_missing"):
            plot_candidate = str(payload.get("campaign_plot_md", "")).strip()
            if plot_candidate:
                self.repository.save_campaign_plot(campaign_slug, plot_candidate)
                plot_filled = True

        created_counts = {"lore": 0, "locations": 0, "factions": 0, "npcs": 0}
        deficits = status.get("record_deficits", {}) if isinstance(status.get("record_deficits", {}), dict) else {}
        for record_type in sorted(Repository.RECORD_FOLDERS):
            if int(deficits.get(record_type, 0)) <= 0:
                continue
            created_counts[record_type] += self._save_generated_records(
                campaign_slug,
                record_type,
                self._coerce_records(payload.get(record_type, [])),
            )

        if any(int(value) > 0 for value in deficits.values()):
            expansion_counts = self._expand_record_sets(
                campaign_slug,
                campaign_name=campaign.name,
                system_name=campaign.system,
                brief=brief,
                active_rules=active_rules,
            )
            for record_type, amount in expansion_counts.items():
                created_counts[record_type] += amount

        state = self.repository.load_campaign_state(campaign_slug)
        blueprint_filled = False
        if status.get("blueprint_missing"):
            blueprint = self._coerce_blueprint(payload.get("campaign_blueprint"))
            if blueprint:
                state["campaign_blueprint"] = blueprint
                existing_hidden = state.setdefault("hidden_gm_facts", [])
                state["hidden_gm_facts"] = self._merge_unique(
                    existing_hidden,
                    [f"Blueprint secret: {item}" for item in blueprint.get("secret_truths", [])],
                    limit=40,
                )
                blueprint_filled = True

        unresolved = state.setdefault("unresolved_threads", [])
        if status.get("threads_missing"):
            for item in payload.get("unresolved_threads", []):
                candidate = str(item).strip()
                if candidate and candidate not in unresolved:
                    unresolved.append(candidate)
            state["unresolved_threads"] = unresolved[-16:]

        suggested_before = len(self._coerce_suggested_trails(state.get("suggested_trails", []), limit=24))
        suggested_additions = self._coerce_suggested_trails(payload.get("suggested_trails", []), limit=24)
        if not suggested_additions and isinstance(state.get("campaign_blueprint", {}), dict):
            suggested_additions = self._coerce_suggested_trails(state["campaign_blueprint"].get("suggested_trails", []), limit=24)
        state["suggested_trails"] = self._merge_unique(
            state.setdefault("suggested_trails", []),
            suggested_additions,
            limit=24,
        )
        suggested_after = len(self._coerce_suggested_trails(state.get("suggested_trails", []), limit=24))

        role_profile_filled = False
        if status.get("profile_missing"):
            canonical_roles, canonical_ancestries = self._derive_canonical_character_axes(
                campaign_slug=campaign_slug,
                campaign_name=campaign.name,
                system_name=campaign.system,
                active_rules=active_rules,
                world_overview_md=self.repository.read_world_overview(campaign_slug),
                campaign_plot_md=self.repository.read_campaign_plot(campaign_slug),
                brief=brief,
            )
            role_profile = self._generate_campaign_role_profile(
                campaign_slug=campaign_slug,
                campaign_name=campaign.name,
                system_name=campaign.system,
                brief=brief,
                active_rules=active_rules,
                world_overview_md=self.repository.read_world_overview(campaign_slug),
                campaign_plot_md=self.repository.read_campaign_plot(campaign_slug),
                canonical_roles=canonical_roles,
                canonical_ancestries=canonical_ancestries,
            )
            if role_profile:
                state["campaign_role_profile"] = role_profile
                role_profile_filled = True

        hidden_surprises_added = self._ensure_hidden_surprises(
            state,
            campaign_name=campaign.name,
            system_name=campaign.system,
            brief=brief,
            active_rules=active_rules,
            world_overview_md=self.repository.read_world_overview(campaign_slug),
            campaign_plot_md=self.repository.read_campaign_plot(campaign_slug),
            target=self.MINIMUM_HIDDEN_SURPRISES,
        )

        self._report_progress(progress_callback, 90, f"Saving backfilled campaign state for {campaign.name}")
        self.repository.save_campaign_state(campaign_slug, state)
        self._maybe_refine_campaign_workspace(
            campaign_slug=campaign_slug,
            campaign_name=campaign.name,
            progress_callback=progress_callback,
        )
        self._refresh_campaign_info(campaign_slug, campaign, created_counts=self._current_record_counts(campaign_slug))

        return {
            "mode": mode,
            "nothing_missing": False,
            "world_overview_filled": world_filled,
            "campaign_notes_filled": notes_filled,
            "campaign_plot_filled": plot_filled,
            "blueprint_filled": blueprint_filled,
            "suggested_trails_added": max(0, suggested_after - suggested_before),
            "role_profile_filled": role_profile_filled,
            "hidden_surprises_added": hidden_surprises_added,
            **created_counts,
        }

    def apply_campaign_directive(
        self,
        campaign_slug: str,
        directive: str,
        require_ai: bool = False,
        progress_callback: ProgressCallback = None,
    ) -> dict[str, Any]:
        campaign = self.repository.get_campaign(campaign_slug)
        if not campaign:
            raise ValueError(f"Campaign not found: {campaign_slug}")
        directive_text = directive.strip()
        if not directive_text:
            raise ValueError("Campaign directive is empty.")
        if require_ai and not self.provider:
            reason = self.provider_error or "AI provider is not configured."
            raise RuntimeError(reason)

        self._report_progress(progress_callback, 10, f"Applying directive to {campaign.name}")
        active_rules = self._require_selected_ruleset(campaign_slug)
        world_overview_md = self.repository.read_world_overview(campaign_slug)
        campaign_notes_md = self.repository.read_campaign_notes(campaign_slug)
        campaign_plot_md = self.repository.read_campaign_plot(campaign_slug)
        state = self.repository.load_campaign_state(campaign_slug)

        payload = self._generate_directive_payload(
            campaign_name=campaign.name,
            system_name=campaign.system,
            directive=directive_text,
            active_rules=active_rules,
            world_overview_md=world_overview_md,
            campaign_notes_md=campaign_notes_md,
            campaign_plot_md=campaign_plot_md,
            state=state,
        )
        mode = "ai" if payload.get("_mode") == "ai" else "fallback"
        if require_ai and mode != "ai":
            reason = self.provider_error or "AI provider did not return a valid campaign update payload."
            raise RuntimeError(reason)

        self._report_progress(progress_callback, 55, f"Writing directive changes for {campaign.name}")
        world_candidate = str(payload.get("world_overview_md", "")).strip()
        notes_candidate = str(payload.get("campaign_notes_md", "")).strip()
        plot_candidate = str(payload.get("campaign_plot_md", "")).strip()

        world_updated = False
        notes_updated = False
        plot_updated = False
        if world_candidate:
            self.repository.save_world_overview(campaign_slug, world_candidate)
            world_updated = True
        if notes_candidate:
            self.repository.save_campaign_notes(campaign_slug, notes_candidate)
            notes_updated = True
        if plot_candidate:
            self.repository.save_campaign_plot(campaign_slug, plot_candidate)
            plot_updated = True

        changes: dict[str, dict[str, int]] = {}
        for record_type in sorted(Repository.RECORD_FOLDERS):
            counts = self._upsert_generated_records(
                campaign_slug,
                record_type,
                self._coerce_records(payload.get(record_type, [])),
            )
            changes[record_type] = counts

        blueprint = self._coerce_blueprint(payload.get("campaign_blueprint"))
        if blueprint:
            merged_blueprint = self._merge_blueprint(state.get("campaign_blueprint", {}), blueprint)
            state["campaign_blueprint"] = merged_blueprint
            state["hidden_gm_facts"] = self._merge_unique(
                state.setdefault("hidden_gm_facts", []),
                [f"Blueprint secret: {item}" for item in merged_blueprint.get("secret_truths", [])],
                limit=64,
            )

        unresolved = state.setdefault("unresolved_threads", [])
        for item in payload.get("unresolved_threads", []):
            candidate = str(item).strip()
            if candidate and candidate not in unresolved:
                unresolved.append(candidate)
        state["unresolved_threads"] = unresolved[-20:]

        state["suggested_trails"] = self._merge_unique(
            state.setdefault("suggested_trails", []),
            self._coerce_suggested_trails(payload.get("suggested_trails", []), limit=24),
            limit=24,
        )

        hidden_additions = self._dedupe_string_list(payload.get("hidden_gm_facts", []), limit=24)
        if hidden_additions:
            state["hidden_gm_facts"] = self._merge_unique(
                state.setdefault("hidden_gm_facts", []),
                hidden_additions,
                limit=72,
            )

        regenerate_profile = self._coerce_bool(payload.get("regenerate_role_profile", False))
        if regenerate_profile or self._profile_needs_backfill(state.get("campaign_role_profile", {})):
            canonical_roles, canonical_ancestries = self._derive_canonical_character_axes(
                campaign_slug=campaign_slug,
                campaign_name=campaign.name,
                system_name=campaign.system,
                active_rules=active_rules,
                world_overview_md=self.repository.read_world_overview(campaign_slug),
                campaign_plot_md=self.repository.read_campaign_plot(campaign_slug),
                brief=directive_text,
            )
            role_profile = self._generate_campaign_role_profile(
                campaign_slug=campaign_slug,
                campaign_name=campaign.name,
                system_name=campaign.system,
                brief=directive_text,
                active_rules=active_rules,
                world_overview_md=self.repository.read_world_overview(campaign_slug),
                campaign_plot_md=self.repository.read_campaign_plot(campaign_slug),
                canonical_roles=canonical_roles,
                canonical_ancestries=canonical_ancestries,
            )
            if role_profile:
                state["campaign_role_profile"] = role_profile

        hidden_surprises_added = self._ensure_hidden_surprises(
            state,
            campaign_name=campaign.name,
            system_name=campaign.system,
            brief=directive_text,
            active_rules=active_rules,
            world_overview_md=self.repository.read_world_overview(campaign_slug),
            campaign_plot_md=self.repository.read_campaign_plot(campaign_slug),
            target=self.MINIMUM_HIDDEN_SURPRISES,
        )

        assistant_message = str(payload.get("assistant_message", "")).strip()
        session = state.get(self.INTERACTIVE_SESSION_KEY, {})
        if isinstance(session, dict) and session.get("active"):
            conversation = self._coerce_conversation(session.get("conversation", []))
            conversation.append({"role": "user", "content": directive_text})
            if assistant_message:
                conversation.append({"role": "assistant", "content": assistant_message})
            session["active"] = False
            session["ready_to_build"] = True
            session["updated_at"] = utc_now()
            session["finalized_at"] = utc_now()
            session["consolidated_brief"] = directive_text
            session["conversation"] = conversation[-60:]
            state[self.INTERACTIVE_SESSION_KEY] = session

        state["campaign_plot_excerpt"] = "\n".join(self.repository.read_campaign_plot(campaign_slug).splitlines()[:20]).strip()
        self._report_progress(progress_callback, 90, f"Saving directive changes for {campaign.name}")
        self.repository.save_campaign_state(campaign_slug, state)
        self._maybe_refine_campaign_workspace(
            campaign_slug=campaign_slug,
            campaign_name=campaign.name,
            progress_callback=progress_callback,
        )
        self._refresh_campaign_info(campaign_slug, campaign, created_counts=self._current_record_counts(campaign_slug))

        return {
            "mode": mode,
            "assistant_message": assistant_message,
            "world_overview_updated": world_updated,
            "campaign_notes_updated": notes_updated,
            "campaign_plot_updated": plot_updated,
            "hidden_surprises_added": hidden_surprises_added,
            "lore": int(changes.get("lore", {}).get("created", 0)) + int(changes.get("lore", {}).get("updated", 0)),
            "locations": int(changes.get("locations", {}).get("created", 0)) + int(changes.get("locations", {}).get("updated", 0)),
            "factions": int(changes.get("factions", {}).get("created", 0)) + int(changes.get("factions", {}).get("updated", 0)),
            "npcs": int(changes.get("npcs", {}).get("created", 0)) + int(changes.get("npcs", {}).get("updated", 0)),
        }

    def _generate_directive_payload(
        self,
        campaign_name: str,
        system_name: str,
        directive: str,
        active_rules: str,
        world_overview_md: str,
        campaign_notes_md: str,
        campaign_plot_md: str,
        state: dict[str, Any],
    ) -> dict[str, Any]:
        fallback = self._fallback_directive_payload(
            campaign_name=campaign_name,
            system_name=system_name,
            directive=directive,
            world_overview_md=world_overview_md,
            campaign_notes_md=campaign_notes_md,
            campaign_plot_md=campaign_plot_md,
        )
        if not self.provider:
            self.provider_error = self.provider_error or "AI provider is not configured."
            return fallback

        prompt = (
            f"{self.worldbuilder_prompt}\n\n"
            "Apply a direct campaign change request. Do not run a questionnaire.\n"
            "Make reasonable assumptions and execute the change immediately. Return JSON only.\n"
            "Schema:\n"
            "{\n"
            '  "assistant_message": string,\n'
            '  "world_overview_md": string,\n'
            '  "campaign_notes_md": string,\n'
            '  "campaign_plot_md": string,\n'
            '  "lore": [{"title": string, "body": string, "tags": [string], "hidden": boolean}],\n'
            '  "locations": [{"title": string, "body": string, "tags": [string], "hidden": boolean}],\n'
            '  "factions": [{"title": string, "body": string, "tags": [string], "hidden": boolean}],\n'
            '  "npcs": [{"title": string, "body": string, "tags": [string], "hidden": boolean}],\n'
            '  "campaign_blueprint": {\n'
            '    "premise": string,\n'
            '    "stable_facts": [string],\n'
            '    "fronts": [string],\n'
            '    "secret_truths": [string],\n'
            '    "long_threads": [string],\n'
            '    "major_arcs": [string],\n'
            '    "opening_situations": [string],\n'
            '    "pressure_clocks": [string],\n'
            '    "likely_turning_points": [string],\n'
            '    "endgame_vectors": [string],\n'
            '    "suggested_trails": [string]\n'
            '  },\n'
            '  "unresolved_threads": [string],\n'
            '  "suggested_trails": [string],\n'
            '  "hidden_gm_facts": [string],\n'
            '  "regenerate_role_profile": boolean\n'
            "}\n"
            "Rules:\n"
            "- Apply the request directly; do not ask follow-up questions unless absolutely blocked.\n"
            "- Preserve established continuity unless the request explicitly changes it.\n"
            "- Keep player-facing markdown spoiler-light. Put unrevealed twists in hidden_gm_facts or hidden records only.\n"
            "- Include 2-4 hidden_gm_facts that support future surprises.\n"
            "- Use hidden=true only for GM-only records.\n"
            "- If the request asks for classes/jobs/species/races, set regenerate_role_profile=true.\n"
            '- Leave any untouched section as empty output ("" or []).\n'
            "- Return JSON only.\n\n"
            f"# Campaign\nName: {campaign_name}\nSystem: {system_name}\n\n"
            f"# Directive\n{directive}\n\n"
            f"# World Overview\n{world_overview_md[:3200] or 'none'}\n\n"
            f"# Campaign Notes\n{campaign_notes_md[:3200] or 'none'}\n\n"
            f"# Campaign Plot\n{campaign_plot_md[:3200] or 'none'}\n\n"
            f"# Current Campaign State\n{json.dumps(state, ensure_ascii=True)[:7000]}\n\n"
            f"# Active Rules\n{active_rules[:7000]}"
        )
        raw = self._complete(prompt).strip()
        parsed = self._extract_json(raw)
        if not parsed:
            if not raw:
                self.provider_error = self.provider_error or "AI provider returned an empty directive response."
            else:
                self.provider_error = "AI provider returned an invalid JSON directive payload."
            return fallback
        self.provider_error = None
        parsed["_mode"] = "ai"
        return parsed

    def _fallback_directive_payload(
        self,
        campaign_name: str,
        system_name: str,
        directive: str,
        world_overview_md: str,
        campaign_notes_md: str,
        campaign_plot_md: str,
    ) -> dict[str, Any]:
        note_line = directive.strip()[:280]
        overview = ""
        if not world_overview_md.strip():
            overview = f"# {campaign_name}\n\nSystem: {system_name}\n\n{note_line}"

        notes_lines = [
            "# Campaign Notes",
            "",
            "## Applied Change Request",
            f"- {note_line}",
            "",
            "## GM Note",
            "- This was applied in fallback mode and should be refined with AI when available.",
        ]
        notes = "\n".join(notes_lines)

        return {
            "_mode": "fallback",
            "assistant_message": "Applied your change in fallback mode. AI mode can refine this further.",
            "world_overview_md": overview,
            "campaign_notes_md": notes if note_line else "",
            "campaign_plot_md": campaign_plot_md if campaign_plot_md.strip() else "",
            "lore": [],
            "locations": [],
            "factions": [],
            "npcs": [],
            "campaign_blueprint": {},
            "unresolved_threads": [
                f"Follow-up impact of directive: {note_line}" if note_line else "Review latest directive impact.",
            ],
            "suggested_trails": [
                "Stress-test the new campaign change in a short opening scene.",
                "Track second-order fallout from this directive across factions.",
            ],
            "hidden_gm_facts": [
                "A supporting ally has an undisclosed agenda tied to recent changes.",
                "A rival is adapting quietly and faster than expected.",
            ],
            "regenerate_role_profile": any(
                token in directive.lower() for token in ["class", "classes", "job", "jobs", "species", "race", "ancestry"]
            ),
        }

    def _upsert_generated_records(self, campaign_slug: str, record_type: str, items: list[dict[str, Any]]) -> dict[str, int]:
        existing = self.repository.list_records(campaign_slug, record_type)
        by_title = {str(item.get("title", "")).strip().lower(): item for item in existing if str(item.get("title", "")).strip()}
        counts = {"created": 0, "updated": 0}
        for item in items:
            title = str(item.get("title", "")).strip()
            body = str(item.get("body", "")).strip()
            if not title or not body:
                continue
            key = title.lower()
            existing_item = by_title.get(key)
            if existing_item:
                record_id = str(existing_item.get("id", "")).strip()
                if not record_id:
                    continue
                record = CampaignRecord(
                    title=title,
                    body=body,
                    record_type=record_type,
                    tags=item.get("tags", []),
                    hidden=bool(item.get("hidden", False)),
                    id=record_id,
                    created_at=str(existing_item.get("created_at", utc_now())),
                )
                self.repository.update_record(campaign_slug, record)
                counts["updated"] += 1
                continue
            record = CampaignRecord(
                title=title,
                body=body,
                record_type=record_type,
                tags=item.get("tags", []),
                hidden=bool(item.get("hidden", False)),
            )
            self.repository.save_record(campaign_slug, record)
            counts["created"] += 1
            by_title[key] = record.to_dict()
        return counts

    def _coerce_bool(self, value: Any) -> bool:
        if isinstance(value, bool):
            return value
        token = str(value).strip().lower()
        return token in {"1", "true", "yes", "y", "on"}

    def _merge_blueprint(self, existing: Any, additions: dict[str, Any]) -> dict[str, Any]:
        base = existing if isinstance(existing, dict) else {}
        incoming = self._coerce_blueprint(additions)
        if not base:
            return incoming
        if not incoming:
            return self._coerce_blueprint(base)

        merged: dict[str, Any] = {}
        premise = str(incoming.get("premise", "")).strip() or str(base.get("premise", "")).strip()
        if premise:
            merged["premise"] = premise
        for key, limit in self.BLUEPRINT_LIST_LIMITS.items():
            merged[key] = self._merge_unique(
                self._dedupe_string_list(base.get(key, []), limit=limit),
                self._dedupe_string_list(incoming.get(key, []), limit=limit),
                limit=limit,
            )
        return self._coerce_blueprint(merged)

    def _ensure_hidden_surprises(
        self,
        state: dict[str, Any],
        campaign_name: str,
        system_name: str,
        brief: str,
        active_rules: str,
        world_overview_md: str,
        campaign_plot_md: str,
        target: int,
    ) -> int:
        existing = self._dedupe_string_list(state.get("hidden_gm_facts", []), limit=96)
        shortfall = max(0, int(target) - len(existing))
        if shortfall <= 0:
            state["hidden_gm_facts"] = existing[-96:]
            return 0

        packet = self._generate_surprise_packet(
            campaign_name=campaign_name,
            system_name=system_name,
            brief=brief,
            active_rules=active_rules,
            world_overview_md=world_overview_md,
            campaign_plot_md=campaign_plot_md,
            count=max(shortfall + 2, 3),
            existing_hidden=existing,
        )
        additions = self._dedupe_string_list(packet.get("hidden_gm_facts", []), limit=32)
        if not additions:
            additions = [
                "A trusted intermediary is quietly working for a hidden sponsor.",
                "One core faction objective is a decoy masking a deeper agenda.",
                "A future crisis can be triggered by a seemingly small local event.",
            ]
        if len(additions) < shortfall:
            for index in range(shortfall * 2):
                filler = (
                    f"Hidden pressure point {index + 1}: an actor in {campaign_name} is moving resources for an undisclosed objective."
                )
                if filler not in additions:
                    additions.append(filler)
                if len(additions) >= shortfall:
                    break

        merged = self._merge_unique(existing, additions, limit=96)
        state["hidden_gm_facts"] = merged
        return max(0, len(merged) - len(existing))

    def _generate_surprise_packet(
        self,
        campaign_name: str,
        system_name: str,
        brief: str,
        active_rules: str,
        world_overview_md: str,
        campaign_plot_md: str,
        count: int,
        existing_hidden: list[str],
    ) -> dict[str, Any]:
        fallback = {
            "hidden_gm_facts": [
                "A hidden coalition is funding both sides of a visible conflict.",
                "An apparent ally intends to force a crisis to gain legitimacy.",
                "A location thought safe is compromised by a long-running covert network.",
            ]
        }
        if not self.provider:
            return fallback

        prompt = (
            f"{self.worldbuilder_prompt}\n\n"
            "Generate hidden GM-only surprise material for this campaign. Return JSON only.\n"
            "Schema:\n"
            "{\n"
            '  "hidden_gm_facts": [string]\n'
            "}\n"
            "Rules:\n"
            f"- Produce {max(3, count)} concise hidden facts.\n"
            "- Facts must be actionable in play and preserve continuity.\n"
            "- Do not include player-facing exposition or spoiler reveals in public terms.\n"
            "- Avoid duplicating existing hidden facts.\n"
            "- Keep each fact under 180 characters.\n"
            "- Return JSON only.\n\n"
            f"# Campaign\nName: {campaign_name}\nSystem: {system_name}\n\n"
            f"# Builder Brief\n{brief or 'No extra brief provided.'}\n\n"
            f"# Existing Hidden Facts\n{json.dumps(existing_hidden, ensure_ascii=True)}\n\n"
            f"# World Overview\n{world_overview_md[:2800]}\n\n"
            f"# Campaign Plot\n{campaign_plot_md[:2800]}\n\n"
            f"# Active Rules\n{active_rules[:4200]}"
        )
        raw = self._complete(prompt).strip()
        parsed = self._extract_json(raw)
        if not parsed:
            return fallback
        return {"hidden_gm_facts": self._dedupe_string_list(parsed.get("hidden_gm_facts", []), limit=32)}

    def _campaign_backfill_status(
        self,
        campaign_slug: str,
        world_overview_md: str,
        campaign_notes_md: str,
        campaign_plot_md: str,
        state: dict[str, Any],
    ) -> dict[str, Any]:
        world_missing = self._doc_needs_backfill(world_overview_md, ["no overview yet", "no world overview generated yet"])
        notes_missing = self._doc_needs_backfill(campaign_notes_md, ["no notes yet", "no campaign notes generated yet"])
        plot_missing = self._doc_needs_backfill(campaign_plot_md, ["no plot outline yet", "no campaign plot generated yet"])

        current_counts = self._current_record_counts(campaign_slug)
        targets = {"lore": 12, "locations": 14, "factions": 10, "npcs": 24}
        deficits = {key: max(0, targets[key] - int(current_counts.get(key, 0))) for key in targets}

        blueprint_missing = not bool(self._campaign_blueprint(campaign_slug))
        threads_missing = len(self._campaign_unresolved_threads(campaign_slug)) < 3
        profile_missing = self._profile_needs_backfill(state.get("campaign_role_profile", {}))
        suggested_trails_missing = len(self._coerce_suggested_trails(state.get("suggested_trails", []), limit=24)) < 3

        nothing_missing = not any(
            [
                world_missing,
                notes_missing,
                plot_missing,
                blueprint_missing,
                threads_missing,
                profile_missing,
                suggested_trails_missing,
                any(amount > 0 for amount in deficits.values()),
            ]
        )

        return {
            "world_missing": world_missing,
            "notes_missing": notes_missing,
            "plot_missing": plot_missing,
            "record_deficits": deficits,
            "blueprint_missing": blueprint_missing,
            "threads_missing": threads_missing,
            "profile_missing": profile_missing,
            "suggested_trails_missing": suggested_trails_missing,
            "nothing_missing": nothing_missing,
        }

    def _doc_needs_backfill(self, text: str, placeholder_tokens: list[str]) -> bool:
        body = text.strip()
        if not body:
            return True
        lowered = body.lower()
        if any(token in lowered for token in placeholder_tokens):
            return True
        non_heading_lines = [line.strip() for line in body.splitlines() if line.strip() and not line.strip().startswith("#")]
        content = " ".join(non_heading_lines).strip()
        if not content:
            return True
        if len(content) < 40 and any(token in lowered for token in ["tbd", "todo", "placeholder", "to be written"]):
            return True
        return False

    def _profile_needs_backfill(self, raw_profile: Any) -> bool:
        if not isinstance(raw_profile, dict):
            return True
        aliases = raw_profile.get("aliases", []) if isinstance(raw_profile.get("aliases", []), list) else []
        ancestry_aliases = raw_profile.get("ancestry_aliases", []) if isinstance(raw_profile.get("ancestry_aliases", []), list) else []
        role_count = len(
            [
                item
                for item in aliases
                if isinstance(item, dict)
                and str(item.get("display_name", "")).strip()
                and str(item.get("canonical_role", "")).strip()
            ]
        )
        ancestry_count = len(
            [
                item
                for item in ancestry_aliases
                if isinstance(item, dict)
                and str(item.get("display_name", "")).strip()
                and str(item.get("canonical_ancestry", "")).strip()
            ]
        )
        return role_count == 0 or ancestry_count == 0

    def _coerce_suggested_trails(self, raw: Any, limit: int = 24) -> list[str]:
        return self._dedupe_string_list(raw if isinstance(raw, list) else [], limit=limit)

    def generate_character_kit(
        self,
        campaign_slug: str,
        brief: str = "",
        require_ai: bool = False,
        progress_callback: ProgressCallback = None,
    ) -> dict[str, Any]:
        campaign = self.repository.get_campaign(campaign_slug)
        if not campaign:
            raise ValueError(f"Campaign not found: {campaign_slug}")
        if require_ai and not self.provider:
            reason = self.provider_error or "AI provider is not configured."
            raise RuntimeError(reason)
        self._report_progress(progress_callback, 10, f"Deriving character options for {campaign.name}")
        active_rules = self._require_selected_ruleset(campaign_slug)

        world_overview_md = self.repository.read_world_overview(campaign_slug)
        campaign_plot_md = self.repository.read_campaign_plot(campaign_slug)
        canonical_roles, canonical_ancestries = self._derive_canonical_character_axes(
            campaign_slug=campaign_slug,
            campaign_name=campaign.name,
            system_name=campaign.system,
            active_rules=active_rules,
            world_overview_md=world_overview_md,
            campaign_plot_md=campaign_plot_md,
            brief=brief,
        )
        profile = self._generate_campaign_role_profile(
            campaign_slug=campaign_slug,
            campaign_name=campaign.name,
            system_name=campaign.system,
            brief=brief,
            active_rules=active_rules,
            world_overview_md=world_overview_md,
            campaign_plot_md=campaign_plot_md,
            canonical_roles=canonical_roles,
            canonical_ancestries=canonical_ancestries,
        )
        mode = str(profile.get("mode", "fallback")).strip().lower() if isinstance(profile, dict) else "fallback"
        if require_ai and mode != "ai":
            reason = self.provider_error or "AI provider did not return a valid class/species profile."
            raise RuntimeError(reason)

        state = self.repository.load_campaign_state(campaign_slug)
        state["campaign_role_profile"] = profile if isinstance(profile, dict) else {}
        self._report_progress(progress_callback, 90, f"Saving character kit for {campaign.name}")
        self.repository.save_campaign_state(campaign_slug, state)
        self._refresh_campaign_info(campaign_slug, campaign, created_counts=self._current_record_counts(campaign_slug))

        aliases = profile.get("aliases", []) if isinstance(profile, dict) else []
        ancestry_aliases = profile.get("ancestry_aliases", []) if isinstance(profile, dict) else []
        role_alias_count = len([item for item in aliases if isinstance(item, dict) and str(item.get("display_name", "")).strip()])
        ancestry_alias_count = len(
            [item for item in ancestry_aliases if isinstance(item, dict) and str(item.get("display_name", "")).strip()]
        )
        return {
            "mode": mode,
            "role_aliases": role_alias_count,
            "ancestry_aliases": ancestry_alias_count,
        }

    def _refresh_campaign_info(self, campaign_slug: str, campaign: Any, created_counts: dict[str, int]) -> None:
        campaign_info_md = self._build_campaign_info_document(
            campaign_name=campaign.name,
            system_name=campaign.system,
            world_overview_md=self.repository.read_world_overview(campaign_slug),
            campaign_notes_md=self.repository.read_campaign_notes(campaign_slug),
            campaign_plot_md=self.repository.read_campaign_plot(campaign_slug),
            blueprint=self._campaign_blueprint(campaign_slug),
            unresolved_threads=self._campaign_unresolved_threads(campaign_slug),
            role_profile=self._campaign_role_profile(campaign_slug),
            suggested_trails=self._campaign_suggested_trails(campaign_slug),
            created_counts=created_counts,
        )
        self.repository.save_campaign_info(campaign_slug, campaign_info_md)

    def _campaign_blueprint(self, campaign_slug: str) -> dict[str, Any]:
        state = self.repository.load_campaign_state(campaign_slug)
        value = state.get("campaign_blueprint", {})
        return value if isinstance(value, dict) else {}

    def _campaign_unresolved_threads(self, campaign_slug: str) -> list[str]:
        state = self.repository.load_campaign_state(campaign_slug)
        value = state.get("unresolved_threads", [])
        if not isinstance(value, list):
            return []
        return [str(item).strip() for item in value if str(item).strip()]

    def _campaign_role_profile(self, campaign_slug: str) -> dict[str, Any]:
        state = self.repository.load_campaign_state(campaign_slug)
        value = state.get("campaign_role_profile", {})
        return value if isinstance(value, dict) else {}

    def _campaign_suggested_trails(self, campaign_slug: str) -> list[str]:
        state = self.repository.load_campaign_state(campaign_slug)
        state_trails = self._coerce_suggested_trails(state.get("suggested_trails", []), limit=24)
        if state_trails:
            return state_trails
        blueprint = self._campaign_blueprint(campaign_slug)
        return self._coerce_suggested_trails(blueprint.get("suggested_trails", []), limit=24)

    def _current_record_counts(self, campaign_slug: str) -> dict[str, int]:
        return {
            "lore": len(self.repository.list_records(campaign_slug, "lore")),
            "locations": len(self.repository.list_records(campaign_slug, "locations")),
            "factions": len(self.repository.list_records(campaign_slug, "factions")),
            "npcs": len(self.repository.list_records(campaign_slug, "npcs")),
        }

    def start_interactive_worldbuild(
        self,
        campaign_slug: str,
        seed_input: str = "",
        progress_callback: ProgressCallback = None,
    ) -> dict[str, Any]:
        campaign = self.repository.get_campaign(campaign_slug)
        if not campaign:
            raise ValueError(f"Campaign not found: {campaign_slug}")
        if not self.provider:
            reason = self.provider_error or "AI provider is not configured."
            raise RuntimeError(reason)

        active_rules = self._require_selected_ruleset(campaign_slug)
        conversation: list[dict[str, str]] = []
        if seed_input.strip():
            conversation.append({"role": "user", "content": seed_input.strip()})
        self._report_progress(progress_callback, 20, f"Starting interactive build for {campaign.name}")
        step = self._interactive_turn(campaign_slug, campaign.name, campaign.system, active_rules, conversation)
        conversation.append({"role": "assistant", "content": step["assistant_message"]})

        session = {
            "active": True,
            "created_at": utc_now(),
            "updated_at": utc_now(),
            "ready_to_build": step["ready_to_build"],
            "consolidated_brief": step["consolidated_brief"],
            "conversation": conversation,
        }
        self._save_interactive_session(campaign_slug, session)
        return step

    def continue_interactive_worldbuild(
        self,
        campaign_slug: str,
        user_message: str,
        progress_callback: ProgressCallback = None,
    ) -> dict[str, Any]:
        campaign = self.repository.get_campaign(campaign_slug)
        if not campaign:
            raise ValueError(f"Campaign not found: {campaign_slug}")
        if not self.provider:
            reason = self.provider_error or "AI provider is not configured."
            raise RuntimeError(reason)
        message = user_message.strip()
        if not message:
            raise ValueError("Interactive worldbuild message is empty.")

        session = self.get_interactive_worldbuild(campaign_slug)
        if not session.get("active"):
            raise RuntimeError("No active interactive worldbuild session. Start one first.")

        conversation = self._coerce_conversation(session.get("conversation", []))
        conversation.append({"role": "user", "content": message})
        active_rules = self._require_selected_ruleset(campaign_slug)
        self._report_progress(progress_callback, 20, f"Updating interactive build for {campaign.name}")
        step = self._interactive_turn(campaign_slug, campaign.name, campaign.system, active_rules, conversation)
        conversation.append({"role": "assistant", "content": step["assistant_message"]})

        session["updated_at"] = utc_now()
        session["ready_to_build"] = step["ready_to_build"]
        session["consolidated_brief"] = step["consolidated_brief"]
        session["conversation"] = conversation
        self._save_interactive_session(campaign_slug, session)
        return step

    def finalize_interactive_worldbuild(self, campaign_slug: str, progress_callback: ProgressCallback = None) -> dict[str, Any]:
        session = self.get_interactive_worldbuild(campaign_slug)
        if not session.get("active"):
            raise RuntimeError("No active interactive worldbuild session to finalize.")

        conversation = self._coerce_conversation(session.get("conversation", []))
        consolidated_brief = str(session.get("consolidated_brief", "")).strip()
        if not consolidated_brief:
            consolidated_brief = self._conversation_to_brief(conversation)
        if not consolidated_brief:
            raise RuntimeError("Interactive worldbuild session has no usable brief to finalize.")

        self._report_progress(progress_callback, 15, "Finalizing interactive build brief")
        result = self.generate_campaign_foundation(
            campaign_slug,
            brief=consolidated_brief,
            require_ai=True,
            progress_callback=progress_callback,
        )
        session["active"] = False
        session["updated_at"] = utc_now()
        session["finalized_at"] = utc_now()
        session["consolidated_brief"] = consolidated_brief
        session["build_result"] = result
        self._save_interactive_session(campaign_slug, session)
        return {"consolidated_brief": consolidated_brief, **result}

    def get_interactive_worldbuild(self, campaign_slug: str) -> dict[str, Any]:
        state = self.repository.load_campaign_state(campaign_slug)
        session = state.get(self.INTERACTIVE_SESSION_KEY, {})
        return session if isinstance(session, dict) else {}

    def _require_selected_ruleset(self, campaign_slug: str) -> str:
        if not self.repository.list_rulebooks():
            raise RuntimeError("No ingested rulesets found. Ingest a ruleset before world building.")
        selected_rulebooks = self.repository.get_active_rulebooks(campaign_slug)
        if not selected_rulebooks:
            raise RuntimeError("No ruleset selected for this campaign. Select at least one ruleset before world building.")
        active_rules = self.repository.read_active_rules(campaign_slug)
        if "## Ruleset:" not in active_rules:
            raise RuntimeError("Active rules reference is empty for selected rulesets. Re-ingest and re-attach the ruleset.")
        return active_rules

    def _generate_payload(self, campaign_slug: str, campaign_name: str, system_name: str, brief: str, active_rules: str) -> dict[str, Any]:
        fallback = self._fallback_payload(campaign_name, system_name, brief)
        if not self.provider:
            self.provider_error = self.provider_error or "AI provider is not configured."
            return fallback
        raw_fallback = self._build_ruleset_raw_fallback_context(
            campaign_slug=campaign_slug,
            campaign_name=campaign_name,
            system_name=system_name,
            brief=brief,
            active_rules=active_rules,
            max_chunks=3,
        )
        prompt = (
            f"{self.worldbuilder_prompt}\n\n"
            "Build a campaign foundation and return JSON only.\n"
            "Schema:\n"
            "{\n"
            '  "world_overview_md": string,\n'
            '  "campaign_notes_md": string,\n'
            '  "campaign_plot_md": string,\n'
            '  "lore": [{"title": string, "body": string, "tags": [string], "hidden": boolean}],\n'
            '  "locations": [{"title": string, "body": string, "tags": [string], "hidden": boolean}],\n'
            '  "factions": [{"title": string, "body": string, "tags": [string], "hidden": boolean}],\n'
            '  "npcs": [{"title": string, "body": string, "tags": [string], "hidden": boolean}],\n'
            '  "campaign_blueprint": {\n'
            '    "premise": string,\n'
            '    "stable_facts": [string],\n'
            '    "fronts": [string],\n'
            '    "secret_truths": [string],\n'
            '    "long_threads": [string],\n'
            '    "major_arcs": [string],\n'
            '    "opening_situations": [string],\n'
            '    "pressure_clocks": [string],\n'
            '    "likely_turning_points": [string],\n'
            '    "endgame_vectors": [string],\n'
            '    "suggested_trails": [string]\n'
            '  },\n'
            '  "unresolved_threads": [string],\n'
            '  "suggested_trails": [string]\n'
            "}\n"
            "Rules:\n"
            "- Keep entries concrete, non-generic, and easy to run at the table.\n"
            "- Generate a substantial campaign foundation in one pass.\n"
            "- Target counts: lore 10-16, locations 12-20, factions 8-14, npcs 18-30.\n"
            "- campaign_plot_md must include opening act, pressure timeline, escalation beats, and 3+ future branch paths.\n"
            "- campaign_blueprint must include durable continuity anchors and long-horizon conflict structure.\n"
            "- Include suggested trails as optional future directions, not mandatory rails.\n"
            "- No spoilers that should be hidden from player-facing records unless hidden=true.\n"
            "- Keep markdown concise and practical for play.\n\n"
            f"# Campaign\nName: {campaign_name}\nSystem: {system_name}\n\n"
            f"# Builder Brief\n{brief or 'No extra brief provided.'}\n\n"
            f"# Active Rules\n{active_rules[:7000]}\n\n"
            f"# Raw Rulebook Fallback\n{raw_fallback}"
        )
        raw = self._complete(prompt).strip()
        parsed = self._extract_json(raw)
        if not parsed:
            if not raw:
                self.provider_error = self.provider_error or "AI provider returned an empty response."
            else:
                self.provider_error = "AI provider returned an invalid JSON payload."
            return fallback
        self.provider_error = None
        parsed["_mode"] = "ai"
        return parsed

    def _generate_backfill_payload(
        self,
        campaign_slug: str,
        campaign_name: str,
        system_name: str,
        brief: str,
        active_rules: str,
        world_overview_md: str,
        campaign_notes_md: str,
        campaign_plot_md: str,
        status: dict[str, Any],
    ) -> dict[str, Any]:
        fallback = self._fallback_payload(campaign_name, system_name, brief)
        fallback = {
            **fallback,
            "_mode": "fallback",
            "world_overview_md": fallback.get("world_overview_md", "") if bool(status.get("world_missing")) else "",
            "campaign_notes_md": fallback.get("campaign_notes_md", "") if bool(status.get("notes_missing")) else "",
            "campaign_plot_md": fallback.get("campaign_plot_md", "") if bool(status.get("plot_missing")) else "",
            "campaign_blueprint": fallback.get("campaign_blueprint", {}) if bool(status.get("blueprint_missing")) else {},
            "unresolved_threads": fallback.get("unresolved_threads", []) if bool(status.get("threads_missing")) else [],
            "suggested_trails": fallback.get("suggested_trails", []) if bool(status.get("suggested_trails_missing")) else [],
        }

        deficits = status.get("record_deficits", {}) if isinstance(status.get("record_deficits", {}), dict) else {}
        for record_type in sorted(Repository.RECORD_FOLDERS):
            if int(deficits.get(record_type, 0)) > 0:
                fallback[record_type] = fallback.get(record_type, [])
            else:
                fallback[record_type] = []

        if not self.provider:
            self.provider_error = self.provider_error or "AI provider is not configured."
            return fallback
        raw_fallback = self._build_ruleset_raw_fallback_context(
            campaign_slug=campaign_slug,
            campaign_name=campaign_name,
            system_name=system_name,
            brief=brief,
            active_rules=active_rules,
            max_chunks=2,
        )

        prompt = (
            f"{self.worldbuilder_prompt}\n\n"
            "Backfill an existing campaign by filling only missing or underspecified sections. Return JSON only.\n"
            "Schema:\n"
            "{\n"
            '  "world_overview_md": string,\n'
            '  "campaign_notes_md": string,\n'
            '  "campaign_plot_md": string,\n'
            '  "lore": [{"title": string, "body": string, "tags": [string], "hidden": boolean}],\n'
            '  "locations": [{"title": string, "body": string, "tags": [string], "hidden": boolean}],\n'
            '  "factions": [{"title": string, "body": string, "tags": [string], "hidden": boolean}],\n'
            '  "npcs": [{"title": string, "body": string, "tags": [string], "hidden": boolean}],\n'
            '  "campaign_blueprint": {\n'
            '    "premise": string,\n'
            '    "stable_facts": [string],\n'
            '    "fronts": [string],\n'
            '    "secret_truths": [string],\n'
            '    "long_threads": [string],\n'
            '    "major_arcs": [string],\n'
            '    "opening_situations": [string],\n'
            '    "pressure_clocks": [string],\n'
            '    "likely_turning_points": [string],\n'
            '    "endgame_vectors": [string],\n'
            '    "suggested_trails": [string]\n'
            '  },\n'
            '  "unresolved_threads": [string],\n'
            '  "suggested_trails": [string]\n'
            "}\n"
            "Rules:\n"
            "- Preserve existing campaign continuity and do not rewrite established facts.\n"
            "- Fill only sections explicitly marked as missing/underspecified.\n"
            "- For sections marked complete, return empty values ("" or []).\n"
            "- Suggested trails are optional hooks, not mandatory story rails.\n"
            "- Avoid forced outcomes; provide branching pressure and opportunities.\n"
            "- Keep records table-usable and concrete.\n"
            "- Do not reduce previously generated depth.\n"
            "- Return JSON only.\n\n"
            f"# Campaign\nName: {campaign_name}\nSystem: {system_name}\n\n"
            f"# Backfill Status\n{json.dumps(status, ensure_ascii=True, indent=2)}\n\n"
            f"# Builder Brief\n{brief or 'No extra brief provided.'}\n\n"
            f"# Existing World Overview\n{world_overview_md[:3500] or 'none'}\n\n"
            f"# Existing Campaign Notes\n{campaign_notes_md[:3500] or 'none'}\n\n"
            f"# Existing Campaign Plot\n{campaign_plot_md[:3500] or 'none'}\n\n"
            f"# Active Rules\n{active_rules[:7000]}\n\n"
            f"# Raw Rulebook Fallback\n{raw_fallback}"
        )
        raw = self._complete(prompt).strip()
        parsed = self._extract_json(raw)
        if not parsed:
            if not raw:
                self.provider_error = self.provider_error or "AI provider returned an empty backfill response."
            else:
                self.provider_error = "AI provider returned an invalid JSON backfill payload."
            return fallback
        self.provider_error = None
        parsed["_mode"] = "ai"
        return parsed

    def _interactive_turn(
        self,
        campaign_slug: str,
        campaign_name: str,
        system_name: str,
        active_rules: str,
        conversation: list[dict[str, str]],
    ) -> dict[str, Any]:
        if not self.provider:
            reason = self.provider_error or "AI provider is not configured."
            raise RuntimeError(reason)

        transcript = self._format_conversation(conversation)
        raw_fallback = self._build_ruleset_raw_fallback_context(
            campaign_slug=campaign_slug,
            campaign_name=campaign_name,
            system_name=system_name,
            brief=transcript,
            active_rules=active_rules,
            max_chunks=2,
        )
        prompt = (
            f"{self.worldbuilder_prompt}\n\n"
            "You are running an interactive campaign/world build interview.\n"
            "Goal: ask focused questions to gather setting, tone, themes, scope, factions, conflicts, and play style.\n"
            "Return JSON only with this schema:\n"
            "{\n"
            '  "assistant_message": string,\n'
            '  "ready_to_build": boolean,\n'
            '  "consolidated_brief": string\n'
            "}\n"
            "Rules:\n"
            "- Prefer direct execution when the latest user message is an actionable change request.\n"
            "- If the user gave a concrete directive, set ready_to_build=true and provide a consolidated_brief.\n"
            "- Ask one focused question only when a blocker prevents a coherent build.\n"
            "- When ready_to_build=true, assistant_message should confirm readiness and next step.\n"
            "- consolidated_brief must be empty until ready_to_build=true.\n"
            "- Keep assistant_message concise and practical.\n\n"
            f"# Campaign\nName: {campaign_name}\nSystem: {system_name}\n\n"
            f"# Active Rules\n{active_rules[:6000]}\n\n"
            f"# Raw Rulebook Fallback\n{raw_fallback}\n\n"
            f"# Conversation So Far\n{transcript}"
        )
        raw = self._complete(prompt).strip()
        payload = self._extract_json(raw)
        if not payload:
            if not raw:
                self.provider_error = self.provider_error or "AI provider returned an empty interactive worldbuild response."
            else:
                self.provider_error = "AI provider returned invalid JSON for interactive worldbuild."
            raise RuntimeError(self.provider_error)

        assistant_message = str(payload.get("assistant_message", "")).strip()
        consolidated_brief = str(payload.get("consolidated_brief", "")).strip()
        ready_to_build = bool(payload.get("ready_to_build", False))
        if not assistant_message:
            raise RuntimeError("Interactive worldbuild response did not include assistant_message.")
        if not ready_to_build:
            consolidated_brief = ""
        if ready_to_build and not consolidated_brief:
            consolidated_brief = self._conversation_to_brief(conversation)
        self.provider_error = None
        return {
            "assistant_message": assistant_message,
            "ready_to_build": ready_to_build,
            "consolidated_brief": consolidated_brief,
        }

    def _fallback_payload(self, campaign_name: str, system_name: str, brief: str) -> dict[str, Any]:
        brief_line = brief.strip() or f"{campaign_name} begins with unresolved tensions and dangerous opportunities."
        return {
            "_mode": "fallback",
            "world_overview_md": (
                f"# {campaign_name}\n\n"
                f"System: {system_name}\n\n"
                f"{brief_line}\n\n"
                "The world should react to player actions with grounded consequences."
            ),
            "campaign_notes_md": (
                f"# Campaign Notes: {campaign_name}\n\n"
                "- Start with a pressure point that demands action.\n"
                "- Track time, faction moves, and resource pressure.\n"
                "- Resolve uncertainty with impartial consequences."
            ),
            "campaign_plot_md": (
                f"# Plot Framework: {campaign_name}\n\n"
                "## Opening Situation\n"
                "- The campaign starts with active political and military tension.\n"
                "- A visible crisis masks a deeper long-game conflict.\n\n"
                "## Escalation Timeline\n"
                "- Early: local incident reveals structural instability.\n"
                "- Mid: factions commit irreversible resources and alliances shift.\n"
                "- Late: hidden truths become actionable and force strategic choices.\n\n"
                "## Branch Paths\n"
                "- Reform path: broker fragile order with hard concessions.\n"
                "- Rupture path: accelerate conflict to break entrenched powers.\n"
                "- Shadow path: expose and dismantle hidden manipulators.\n"
            ),
            "lore": [
                {"title": "Founding Myth", "body": f"The common story of {campaign_name} is contested by scholars.", "tags": ["history"]},
                {"title": "Recent Upheaval", "body": "A recent event destabilized local norms and opened new risks.", "tags": ["current-events"]},
                {"title": "Aetheric Economy", "body": "Core trade and logistics depend on regulated aether resources.", "tags": ["economy"]},
                {"title": "Old Treaties", "body": "Multiple peace accords are technically active but widely violated.", "tags": ["politics"]},
                {"title": "Border Customs", "body": "Regional border law differs enough to create legal gray zones.", "tags": ["law"]},
                {"title": "Military Doctrine Split", "body": "Command circles disagree on rapid offense versus defensive control.", "tags": ["military"]},
                {"title": "Forbidden Research History", "body": "Prior experiments caused public disasters now used as propaganda.", "tags": ["secrets"]},
                {"title": "Faith Networks", "body": "Competing religious institutions influence diplomacy and morale.", "tags": ["religion"]},
                {"title": "Transport Arteries", "body": "A few strategic transit corridors determine campaign mobility.", "tags": ["infrastructure"]},
                {"title": "Cultural Fault Lines", "body": "Ethnic and class divides can ignite under political stress.", "tags": ["society"]},
            ],
            "locations": [
                {"title": "Starting Hub", "body": "A practical base of operations where factions intersect.", "tags": ["hub"]},
                {"title": "Frontier Site", "body": "A dangerous location with incomplete information and hidden threats.", "tags": ["danger"]},
                {"title": "Imperial Capital", "body": "Central authority seat with layered court politics and security.", "tags": ["capital"]},
                {"title": "Occupied Border City", "body": "Heavily monitored crossroads with active resistance networks.", "tags": ["occupation"]},
                {"title": "Free Trade Port", "body": "Neutral market where smuggling and diplomacy overlap.", "tags": ["trade"]},
                {"title": "Skyport District", "body": "Airship logistics node contested by privateers and state agents.", "tags": ["travel"]},
                {"title": "Aether Foundry", "body": "Industrial core producing strategic energy components.", "tags": ["industry"]},
                {"title": "Ruined Citadel", "body": "Collapsed fortress containing buried historical intelligence.", "tags": ["ruins"]},
                {"title": "Arcane Archive", "body": "Restricted records vault with curated historical redactions.", "tags": ["knowledge"]},
                {"title": "Mountain Pass", "body": "Chokepoint route critical for troop and cargo movement.", "tags": ["strategic"]},
                {"title": "Floodplain Settlements", "body": "At-risk communities impacted by upstream policy decisions.", "tags": ["civilian"]},
                {"title": "Hidden Relay Station", "body": "Secret communication node used by covert operators.", "tags": ["covert"]},
            ],
            "factions": [
                {"title": "Local Authority", "body": "Wants stability and control, but lacks full reach.", "tags": ["power"]},
                {"title": "Opposition Network", "body": "Challenges authority through covert influence and leverage.", "tags": ["conflict"]},
                {"title": "Imperial Intelligence Bureau", "body": "Runs counter-subversion operations and narrative control.", "tags": ["security"]},
                {"title": "Border Garrison Coalition", "body": "Regional commanders balancing orders with local realities.", "tags": ["military"]},
                {"title": "Merchant Charter Bloc", "body": "Trade houses steering policy through supply-chain leverage.", "tags": ["economy"]},
                {"title": "Artificer Syndicate", "body": "Engineers controlling scarce technical expertise.", "tags": ["technology"]},
                {"title": "Temple Concord", "body": "Religious actors mediating legitimacy and social order.", "tags": ["faith"]},
                {"title": "Free City League", "body": "Semi-independent city-states resisting central consolidation.", "tags": ["diplomacy"]},
            ],
            "npcs": [
                {"title": "Complicated Patron", "body": "Offers opportunities while advancing their own agenda.", "tags": ["patron"]},
                {"title": "Field Rival", "body": "Competent and motivated; may become ally or adversary.", "tags": ["rival"]},
                {"title": "Imperial Legate Soren Vale", "body": "Enforces strategic directives with pragmatic severity.", "tags": ["authority"]},
                {"title": "Quartermaster Iria Nox", "body": "Controls military supply lines and selective shortages.", "tags": ["logistics"]},
                {"title": "Archivist Tal Ren", "body": "Curates restricted records and quietly tracks anomalies.", "tags": ["knowledge"]},
                {"title": "Captain Mira Dane", "body": "Border commander torn between civilian safety and orders.", "tags": ["military"]},
                {"title": "Broker Cail Thorne", "body": "Neutral dealmaker who monetizes intelligence asymmetry.", "tags": ["underworld"]},
                {"title": "Engineer Lysa Kett", "body": "Develops unstable prototype systems under political pressure.", "tags": ["technology"]},
                {"title": "Envoy Jana Serik", "body": "Negotiator seeking regional truce without losing leverage.", "tags": ["diplomacy"]},
                {"title": "Watcher Pell", "body": "Covert observer linking events across distant theaters.", "tags": ["spy"]},
                {"title": "Healer Orin Voss", "body": "Community physician with access to informal rumor networks.", "tags": ["civilian"]},
                {"title": "Smuggler Rook Halden", "body": "Runs high-risk routes that bypass official checkpoints.", "tags": ["smuggling"]},
                {"title": "Magister Elowen Pryce", "body": "Arcane expert defending old orthodoxy against new methods.", "tags": ["arcane"]},
                {"title": "Union Steward Bren Alar", "body": "Labor organizer whose support can halt production chains.", "tags": ["labor"]},
                {"title": "Scout Nia Corven", "body": "Field operative mapping hidden crossings and fallback paths.", "tags": ["recon"]},
                {"title": "Judge Verrin Kade", "body": "Interprets emergency law with politically selective rigor.", "tags": ["law"]},
                {"title": "Pilot Ash Calder", "body": "Independent captain tied to fragile neutrality agreements.", "tags": ["travel"]},
                {"title": "Fixer Tamsin Rell", "body": "Solves problems discreetly while accruing quiet debt markers.", "tags": ["fixer"]},
                {"title": "Priestess Maelin Vire", "body": "Faith leader influencing morale in contested districts.", "tags": ["faith"]},
                {"title": "Strategist Corvus Hale", "body": "War planner who treats politics as logistics by other means.", "tags": ["strategy"]},
                {"title": "Clerk Yori Finch", "body": "Low-rank bureaucrat with access to critical paperwork trails.", "tags": ["bureaucracy"]},
                {"title": "Courier Sia March", "body": "Reliable message-runner with unusual reach across factions.", "tags": ["network"]},
            ],
            "campaign_blueprint": {
                "premise": f"{campaign_name} begins in unstable equilibrium.",
                "stable_facts": [
                    f"{campaign_name} has entrenched local power blocs.",
                    "Player actions trigger measurable world reactions.",
                ],
                "fronts": [
                    "Institutional pressure to restore control.",
                    "Opportunistic groups exploiting instability.",
                ],
                "major_arcs": [
                    "Escalating conflict between centralized control and distributed resistance.",
                    "Technology diffusion changes military and political balance.",
                    "Revelation of hidden sponsors behind the conflict economy.",
                ],
                "secret_truths": [
                    "A hidden actor is shaping conflicts from behind intermediaries.",
                ],
                "long_threads": [
                    "Identify who profits from escalating conflict.",
                    "Decide which power structure survives reform or collapse.",
                ],
                "opening_situations": [
                    "A convoy operation under surveillance pressure.",
                    "A diplomatic event vulnerable to sabotage and disinformation.",
                    "A research handoff that could trigger faction realignment.",
                ],
                "pressure_clocks": [
                    "Border militarization reaches irreversible threshold.",
                    "Food and fuel scarcity ignites urban unrest.",
                    "Counterintelligence sweeps degrade covert safe routes.",
                ],
                "likely_turning_points": [
                    "A high-visibility betrayal reframes alliance assumptions.",
                    "A failed operation exposes hidden command structure.",
                    "Public release of suppressed records shifts legitimacy.",
                ],
                "endgame_vectors": [
                    "Negotiated reform with fragmented sovereignty.",
                    "Decisive military consolidation under emergency rule.",
                    "Multi-polar settlement after systemic collapse.",
                ],
                "suggested_trails": [
                    "Follow logistics weak points to pressure stronger factions indirectly.",
                    "Build trust with civic groups before attempting high-risk direct action.",
                    "Investigate hidden sponsors through financial or supply-chain anomalies.",
                ],
            },
            "unresolved_threads": [
                "Who benefits most from the current instability?",
                "What hidden cost is attached to early success?",
                "Which neutral actors can no longer remain neutral?",
                "Which institution fails first under compounding pressure?",
                "What truth, if revealed now, would redraw all alliances?",
            ],
            "suggested_trails": [
                "Pursue reform through coalition building and legitimacy pressure.",
                "Escalate direct action against strategic infrastructure to force concessions.",
                "Uncover and expose hidden orchestrators before open confrontation.",
            ],
        }

    def _generate_campaign_role_profile(
        self,
        campaign_slug: str,
        campaign_name: str,
        system_name: str,
        brief: str,
        active_rules: str,
        world_overview_md: str,
        campaign_plot_md: str,
        canonical_roles: list[str],
        canonical_ancestries: list[str],
    ) -> dict[str, Any]:
        self.last_role_profile_debug = ""
        self._last_role_profile_repair_response = ""
        canonical = self._dedupe_string_list(canonical_roles, limit=64)
        canonical_ancestry = self._dedupe_string_list(canonical_ancestries, limit=64)
        if not canonical and not canonical_ancestry:
            return {}

        fallback_aliases = [
            {
                "canonical_role": role,
                "display_name": role,
                "tagline": "",
                "mechanics_anchor": role,
            }
            for role in canonical
        ]
        fallback_ancestry_aliases = [
            {
                "canonical_ancestry": ancestry,
                "display_name": ancestry,
                "tagline": "",
                "mechanics_anchor": ancestry,
            }
            for ancestry in canonical_ancestry
        ]

        if not self.provider:
            return {
                "mode": "fallback",
                "generated_at": utc_now(),
                "canonical_roles": canonical,
                "aliases": fallback_aliases,
                "canonical_ancestries": canonical_ancestry,
                "ancestry_aliases": fallback_ancestry_aliases,
                "notes": [
                    "Using canonical class/species names because AI provider is unavailable.",
                ],
            }

        raw_fallback = self._build_ruleset_raw_fallback_context(
            campaign_slug=campaign_slug,
            campaign_name=campaign_name,
            system_name=system_name,
            brief=f"{brief}\n{world_overview_md}\n{campaign_plot_md}",
            active_rules=active_rules,
            max_chunks=2,
        )

        prompt = (
            f"{self.worldbuilder_prompt}\n\n"
            "Generate setting-flavored class/job and ancestry/species names mapped to strict canonical ruleset entries. Return JSON only.\n"
            "Schema:\n"
            "{\n"
            '  "aliases": [\n'
            '    {"canonical_role": string, "display_name": string, "tagline": string, "mechanics_anchor": string}\n'
            '  ],\n'
            '  "ancestry_aliases": [\n'
            '    {"canonical_ancestry": string, "display_name": string, "tagline": string, "mechanics_anchor": string}\n'
            '  ],\n'
            '  "notes": [string]\n'
            "}\n"
            "Hard Rules:\n"
            "- Include every canonical_role exactly once when canonical roles are provided.\n"
            "- Include every canonical_ancestry exactly once when canonical ancestries are provided.\n"
            "- Canonical keys must be copied exactly from provided lists.\n"
            "- display_name should fit campaign tone and setting language.\n"
            "- mechanics_anchor must preserve original mechanics intent.\n"
            "- No mechanical rewrites. Flavor naming only.\n"
            "- Return JSON only.\n\n"
            f"# Campaign\nName: {campaign_name}\nSystem: {system_name}\n\n"
            f"# Canonical Roles\n{json.dumps(canonical, ensure_ascii=True)}\n\n"
            f"# Canonical Ancestries\n{json.dumps(canonical_ancestry, ensure_ascii=True)}\n\n"
            f"# Builder Brief\n{brief or 'No extra brief provided.'}\n\n"
            f"# World Overview\n{world_overview_md[:3000]}\n\n"
            f"# Campaign Plot\n{campaign_plot_md[:2500]}\n\n"
            f"# Active Rules\n{active_rules[:5000]}\n\n"
            f"# Raw Rulebook Fallback\n{raw_fallback}"
        )
        raw = self._complete(prompt).strip()
        self.last_role_profile_debug = (
            "Role profile generation response excerpt:\n"
            + (raw[:1800] if raw else "[empty response]")
        )
        parsed = self._extract_json(raw)
        if not parsed and raw:
            parsed = self._repair_role_profile_payload(
                raw=raw,
                canonical_roles=canonical,
                canonical_ancestries=canonical_ancestry,
            )
            if self._last_role_profile_repair_response:
                self.last_role_profile_debug += (
                    "\n\nRole profile repair response excerpt:\n"
                    + self._last_role_profile_repair_response[:1800]
                )
        if not parsed:
            if raw:
                self.provider_error = "AI provider returned invalid class/species profile JSON."
            elif not self.provider_error:
                self.provider_error = "AI provider returned an empty class/species profile response."
        aliases = self._coerce_role_aliases(parsed.get("aliases") if isinstance(parsed, dict) else None, canonical)
        ancestry_aliases = self._coerce_ancestry_aliases(
            parsed.get("ancestry_aliases") if isinstance(parsed, dict) else None,
            canonical_ancestry,
        )
        notes = self._dedupe_string_list(parsed.get("notes") if isinstance(parsed, dict) else [], limit=20)

        mode = "ai"
        if canonical and not aliases:
            aliases = fallback_aliases
            mode = "fallback"
        if canonical_ancestry and not ancestry_aliases:
            ancestry_aliases = fallback_ancestry_aliases
            mode = "fallback"
        if mode == "fallback" and not notes:
            notes = ["Falling back to canonical class/species names because alias generation failed."]
        if mode == "ai":
            self.provider_error = None
            self.last_role_profile_debug = "Role profile generation parsed as valid JSON."

        return {
            "mode": mode,
            "generated_at": utc_now(),
            "canonical_roles": canonical,
            "aliases": aliases,
            "canonical_ancestries": canonical_ancestry,
            "ancestry_aliases": ancestry_aliases,
            "notes": notes,
        }

    def _repair_role_profile_payload(
        self,
        raw: str,
        canonical_roles: list[str],
        canonical_ancestries: list[str],
    ) -> dict[str, Any]:
        if not self.provider or not raw.strip():
            return {}
        prompt = (
            "Convert the following assistant output into strict JSON with no additional text.\n"
            "Required schema:\n"
            "{\n"
            '  "aliases": [{"canonical_role": string, "display_name": string, "tagline": string, "mechanics_anchor": string}],\n'
            '  "ancestry_aliases": [{"canonical_ancestry": string, "display_name": string, "tagline": string, "mechanics_anchor": string}],\n'
            '  "notes": [string]\n'
            "}\n"
            "Rules:\n"
            "- Use these canonical roles exactly when present.\n"
            f"{json.dumps(canonical_roles, ensure_ascii=True)}\n"
            "- Use these canonical ancestries exactly when present.\n"
            f"{json.dumps(canonical_ancestries, ensure_ascii=True)}\n"
            "- Do not add explanations outside JSON.\n\n"
            "# Raw Output\n"
            f"{raw[:10000]}"
        )
        repaired = self._complete(prompt).strip()
        self._last_role_profile_repair_response = repaired
        return self._extract_json(repaired)

    def _coerce_role_aliases(self, raw: Any, canonical_roles: list[str]) -> list[dict[str, str]]:
        canonical_lookup = {item.lower(): item for item in canonical_roles}
        if not isinstance(raw, list):
            return []
        aliases: list[dict[str, str]] = []
        seen_display: set[str] = set()
        covered: set[str] = set()
        for item in raw:
            if not isinstance(item, dict):
                continue
            canonical_role = str(item.get("canonical_role", "")).strip()
            canonical = canonical_lookup.get(canonical_role.lower())
            if not canonical:
                continue
            display_name = str(item.get("display_name", "")).strip() or canonical
            display_key = display_name.lower()
            if display_key in seen_display:
                continue
            tagline = str(item.get("tagline", "")).strip()
            mechanics_anchor = str(item.get("mechanics_anchor", "")).strip() or canonical
            aliases.append(
                {
                    "canonical_role": canonical,
                    "display_name": display_name,
                    "tagline": tagline,
                    "mechanics_anchor": mechanics_anchor,
                }
            )
            seen_display.add(display_key)
            covered.add(canonical.lower())

        for canonical in canonical_roles:
            if canonical.lower() not in covered:
                aliases.append(
                    {
                        "canonical_role": canonical,
                        "display_name": canonical,
                        "tagline": "",
                        "mechanics_anchor": canonical,
                    }
                )
        return aliases[:64]

    def _coerce_ancestry_aliases(self, raw: Any, canonical_ancestries: list[str]) -> list[dict[str, str]]:
        canonical_lookup = {item.lower(): item for item in canonical_ancestries}
        if not isinstance(raw, list):
            return []
        aliases: list[dict[str, str]] = []
        seen_display: set[str] = set()
        covered: set[str] = set()
        for item in raw:
            if not isinstance(item, dict):
                continue
            canonical_ancestry = str(item.get("canonical_ancestry", "")).strip()
            canonical = canonical_lookup.get(canonical_ancestry.lower())
            if not canonical:
                continue
            display_name = str(item.get("display_name", "")).strip() or canonical
            display_key = display_name.lower()
            if display_key in seen_display:
                continue
            tagline = str(item.get("tagline", "")).strip()
            mechanics_anchor = str(item.get("mechanics_anchor", "")).strip() or canonical
            aliases.append(
                {
                    "canonical_ancestry": canonical,
                    "display_name": display_name,
                    "tagline": tagline,
                    "mechanics_anchor": mechanics_anchor,
                }
            )
            seen_display.add(display_key)
            covered.add(canonical.lower())

        for canonical in canonical_ancestries:
            if canonical.lower() not in covered:
                aliases.append(
                    {
                        "canonical_ancestry": canonical,
                        "display_name": canonical,
                        "tagline": "",
                        "mechanics_anchor": canonical,
                    }
                )
        return aliases[:64]

    def _derive_canonical_character_axes(
        self,
        campaign_slug: str,
        campaign_name: str,
        system_name: str,
        active_rules: str,
        world_overview_md: str,
        campaign_plot_md: str,
        brief: str,
    ) -> tuple[list[str], list[str]]:
        canonical_roles = self._extract_canonical_roles(active_rules)
        canonical_ancestries = self._extract_canonical_ancestries(active_rules)
        if canonical_roles and canonical_ancestries:
            return canonical_roles, canonical_ancestries
        ai_roles, ai_ancestries = self._ai_extract_canonical_character_axes(
            campaign_slug=campaign_slug,
            campaign_name=campaign_name,
            system_name=system_name,
            active_rules=active_rules,
            world_overview_md=world_overview_md,
            campaign_plot_md=campaign_plot_md,
            brief=brief,
            need_roles=not bool(canonical_roles),
            need_ancestries=not bool(canonical_ancestries),
        )
        if not canonical_roles:
            canonical_roles = ai_roles
        if not canonical_ancestries:
            canonical_ancestries = ai_ancestries
        return canonical_roles, canonical_ancestries

    def _ai_extract_canonical_character_axes(
        self,
        campaign_slug: str,
        campaign_name: str,
        system_name: str,
        active_rules: str,
        world_overview_md: str,
        campaign_plot_md: str,
        brief: str,
        need_roles: bool,
        need_ancestries: bool,
    ) -> tuple[list[str], list[str]]:
        if not self.provider or (not need_roles and not need_ancestries):
            return [], []

        fallback_roles = self._extract_inline_labeled_options(
            active_rules,
            label_tokens=["class", "classes", "job", "jobs", "role", "roles", "archetype", "playbook"],
            exclude_tokens=["ancestry", "species", "race", "lineage", "heritage"],
            limit=64,
        )
        fallback_ancestries = self._extract_inline_labeled_options(
            active_rules,
            label_tokens=["ancestry", "species", "race", "lineage", "heritage"],
            exclude_tokens=["class", "classes", "job", "jobs", "role", "roles", "archetype", "playbook"],
            limit=64,
        )
        raw_fallback = self._build_ruleset_raw_fallback_context(
            campaign_slug=campaign_slug,
            campaign_name=campaign_name,
            system_name=system_name,
            brief=brief,
            active_rules=active_rules,
            max_chunks=2,
        )

        prompt = (
            f"{self.worldbuilder_prompt}\n\n"
            "Extract canonical character options from active rules text. Return JSON only.\n"
            "Schema:\n"
            "{\n"
            '  "roles": [string],\n'
            '  "ancestries": [string]\n'
            "}\n"
            "Rules:\n"
            "- Extract only explicit player option names present in the rules text.\n"
            "- Do not invent new mechanics entries.\n"
            "- Preserve official wording where possible.\n"
            "- If a category is truly absent, return an empty list.\n"
            "- Keep options concise and de-duplicated.\n"
            "- Return JSON only.\n\n"
            f"# Campaign\nName: {campaign_name}\nSystem: {system_name}\n\n"
            f"# Need Roles\n{need_roles}\n"
            f"# Need Ancestries\n{need_ancestries}\n\n"
            f"# Builder Brief\n{brief or 'No extra brief provided.'}\n\n"
            f"# World Overview\n{world_overview_md[:1800]}\n\n"
            f"# Campaign Plot\n{campaign_plot_md[:1600]}\n\n"
            f"# Active Rules\n{active_rules[:11000]}\n\n"
            f"# Raw Rulebook Fallback\n{raw_fallback}"
        )
        raw = self._complete(prompt).strip()
        parsed = self._extract_json(raw)
        roles = self._dedupe_string_list(parsed.get("roles") if isinstance(parsed, dict) else [], limit=64)
        ancestries = self._dedupe_string_list(parsed.get("ancestries") if isinstance(parsed, dict) else [], limit=64)
        if not roles and need_roles:
            roles = fallback_roles
        if not ancestries and need_ancestries:
            ancestries = fallback_ancestries
        return roles, ancestries

    def _extract_canonical_roles(self, active_rules: str) -> list[str]:
        roles = self._extract_options_from_headings(
            active_rules,
            ["class", "classes", "job", "jobs", "role", "roles", "archetype", "playbook"],
            limit=64,
        )
        if roles:
            return roles
        return self._extract_inline_labeled_options(
            active_rules,
            label_tokens=["class", "classes", "job", "jobs", "role", "roles", "archetype", "playbook"],
            exclude_tokens=["ancestry", "species", "race", "lineage", "heritage"],
            limit=64,
        )

    def _extract_canonical_ancestries(self, active_rules: str) -> list[str]:
        ancestries = self._extract_options_from_headings(
            active_rules,
            ["ancestry", "species", "race", "lineage", "heritage"],
            limit=64,
        )
        if ancestries:
            return ancestries
        return self._extract_inline_labeled_options(
            active_rules,
            label_tokens=["ancestry", "species", "race", "lineage", "heritage"],
            exclude_tokens=["class", "classes", "job", "jobs", "role", "roles", "archetype", "playbook"],
            limit=64,
        )

    def _extract_inline_labeled_options(
        self,
        text: str,
        label_tokens: list[str],
        exclude_tokens: list[str] | None = None,
        limit: int = 24,
    ) -> list[str]:
        if not text.strip():
            return []
        output: list[str] = []
        seen: set[str] = set()
        token_set = {token.lower() for token in label_tokens}
        excluded = {token.lower() for token in (exclude_tokens or [])}
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            normalized = self._parse_option_line(stripped)
            if not normalized:
                continue
            lowered = normalized.lower()
            if not any(token in lowered for token in token_set):
                continue
            if excluded and any(token in lowered for token in excluded):
                continue
            parts = re.split(r":", normalized, maxsplit=1)
            right = parts[1] if len(parts) == 2 else normalized
            candidates = re.split(r"[,/;|]", right)
            for candidate in candidates:
                cleaned = re.sub(r"\(.*?\)", "", candidate).strip(" -–—.\t")
                cleaned = re.sub(r"\s{2,}", " ", cleaned)
                if not cleaned:
                    continue
                if len(cleaned.split()) > 8:
                    continue
                if cleaned.lower() in token_set:
                    continue
                key = cleaned.lower()
                if key in seen:
                    continue
                seen.add(key)
                output.append(cleaned)
                if len(output) >= limit:
                    return output
        return output

    def _extract_options_from_headings(self, text: str, heading_keywords: list[str], limit: int = 24) -> list[str]:
        if not text.strip():
            return []
        lines = text.splitlines()
        collecting = False
        output: list[str] = []
        seen: set[str] = set()

        for line in lines:
            stripped = line.strip()
            if not stripped:
                continue
            if stripped.startswith("#"):
                heading = stripped.lstrip("#").strip().lower()
                collecting = any(token in heading for token in heading_keywords)
                continue
            if not collecting:
                continue
            candidate = self._parse_option_line(stripped)
            if not candidate:
                continue
            candidate = re.split(r"\s[-:]\s", candidate, maxsplit=1)[0].strip()
            candidate = re.sub(r"\s{2,}", " ", candidate)
            if len(candidate.split()) > 8:
                continue
            lowered = candidate.lower()
            if lowered in seen:
                continue
            seen.add(lowered)
            output.append(candidate)
            if len(output) >= limit:
                break
        return output

    def _parse_option_line(self, line: str) -> str:
        candidate = line.strip()
        candidate = re.sub(r"^[-*\u2022]\s*", "", candidate)
        candidate = re.sub(r"^\d+[.)]\s*", "", candidate)
        candidate = candidate.strip("`*_ ").strip()
        if not candidate:
            return ""
        if candidate.startswith("#"):
            return ""
        return candidate

    def _dedupe_string_list(self, raw: Any, limit: int = 24) -> list[str]:
        if not isinstance(raw, list):
            return []
        output: list[str] = []
        seen: set[str] = set()
        for item in raw:
            token = str(item).strip()
            if not token:
                continue
            key = token.lower()
            if key in seen:
                continue
            output.append(token)
            seen.add(key)
            if len(output) >= limit:
                break
        return output

    def _coerce_records(self, raw: Any) -> list[dict[str, Any]]:
        if not isinstance(raw, list):
            return []
        output: list[dict[str, Any]] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title", "")).strip()
            body = str(item.get("body", "")).strip()
            tags_value = item.get("tags", [])
            tags = [str(tag).strip() for tag in tags_value if str(tag).strip()] if isinstance(tags_value, list) else []
            hidden = bool(item.get("hidden", False))
            if title and body:
                output.append({"title": title, "body": body, "tags": tags, "hidden": hidden})
        return output

    def _build_campaign_info_document(
        self,
        campaign_name: str,
        system_name: str,
        world_overview_md: str,
        campaign_notes_md: str,
        campaign_plot_md: str,
        blueprint: dict[str, Any],
        unresolved_threads: Any,
        role_profile: dict[str, Any],
        suggested_trails: list[str],
        created_counts: dict[str, int],
    ) -> str:
        lines: list[str] = [
            f"# Campaign Info: {campaign_name}",
            "",
            f"- System: {system_name}",
            f"- Current record totals: lore {created_counts.get('lore', 0)}, locations {created_counts.get('locations', 0)}, factions {created_counts.get('factions', 0)}, npcs {created_counts.get('npcs', 0)}",
            "",
            "## World Overview",
            (world_overview_md or "No world overview generated yet.").strip(),
            "",
            "## Campaign Plot",
            (campaign_plot_md or "No campaign plot generated yet.").strip(),
            "",
            "## Campaign Notes",
            (campaign_notes_md or "No campaign notes generated yet.").strip(),
            "",
            "## Character Class Profile",
        ]
        aliases = role_profile.get("aliases", []) if isinstance(role_profile, dict) else []
        if isinstance(aliases, list) and aliases:
            for item in aliases[:30]:
                if not isinstance(item, dict):
                    continue
                display_name = str(item.get("display_name", "")).strip()
                canonical_role = str(item.get("canonical_role", "")).strip()
                tagline = str(item.get("tagline", "")).strip()
                mechanics_anchor = str(item.get("mechanics_anchor", "")).strip()
                if not display_name or not canonical_role:
                    continue
                lines.append(f"- {display_name} -> {canonical_role}")
                if tagline:
                    lines.append(f"  flavor: {tagline}")
                if mechanics_anchor:
                    lines.append(f"  mechanics anchor: {mechanics_anchor}")
            lines.append("")
        else:
            lines.extend(["No class flavor profile generated yet.", ""])

        lines.append("## Character Species Profile")
        ancestry_aliases = role_profile.get("ancestry_aliases", []) if isinstance(role_profile, dict) else []
        if isinstance(ancestry_aliases, list) and ancestry_aliases:
            for item in ancestry_aliases[:30]:
                if not isinstance(item, dict):
                    continue
                display_name = str(item.get("display_name", "")).strip()
                canonical_ancestry = str(item.get("canonical_ancestry", "")).strip()
                tagline = str(item.get("tagline", "")).strip()
                mechanics_anchor = str(item.get("mechanics_anchor", "")).strip()
                if not display_name or not canonical_ancestry:
                    continue
                lines.append(f"- {display_name} -> {canonical_ancestry}")
                if tagline:
                    lines.append(f"  flavor: {tagline}")
                if mechanics_anchor:
                    lines.append(f"  mechanics anchor: {mechanics_anchor}")
            lines.append("")
        else:
            lines.extend(["No species flavor profile generated yet.", ""])

        lines.append("## Suggested Trails (Open Directions)")
        trail_items = self._coerce_suggested_trails(suggested_trails, limit=24)
        if trail_items:
            lines.extend(f"- {item}" for item in trail_items[:20])
            lines.append("")
        else:
            lines.extend(["- none", ""])

        lines.append("## Blueprint")
        if isinstance(blueprint, dict) and blueprint:
            premise = str(blueprint.get("premise", "")).strip()
            if premise:
                lines.extend(["Premise:", premise, ""])
            for key in [
                "stable_facts",
                "fronts",
                "major_arcs",
                "opening_situations",
                "pressure_clocks",
                "likely_turning_points",
                "endgame_vectors",
                "long_threads",
            ]:
                value = blueprint.get(key, [])
                if not isinstance(value, list):
                    continue
                items = [str(item).strip() for item in value if str(item).strip()]
                if not items:
                    continue
                lines.append(f"{key.replace('_', ' ').title()}:")
                lines.extend(f"- {item}" for item in items[:20])
                lines.append("")
        else:
            lines.extend(["No blueprint details generated yet.", ""])

        lines.extend(
            [
                "## GM Hidden Layer",
                "- Hidden surprises and unrevealed truths are tracked in GM state and kept out of this player-facing dossier.",
                "",
            ]
        )

        lines.append("## Unresolved Threads")
        threads = unresolved_threads if isinstance(unresolved_threads, list) else []
        thread_items = [str(item).strip() for item in threads if str(item).strip()]
        if thread_items:
            lines.extend(f"- {item}" for item in thread_items[:30])
        else:
            lines.append("- none")
        lines.append("")
        return "\n".join(lines).strip() + "\n"

    def _save_generated_records(self, campaign_slug: str, record_type: str, items: list[dict[str, Any]]) -> int:
        existing_titles = {item.get("title", "").strip().lower() for item in self.repository.list_records(campaign_slug, record_type)}
        created = 0
        for item in items:
            title = item["title"].strip()
            body = item["body"].strip()
            if not title or not body or title.lower() in existing_titles:
                continue
            record = CampaignRecord(
                title=title,
                body=body,
                record_type=record_type,
                tags=item.get("tags", []),
                hidden=bool(item.get("hidden", False)),
            )
            self.repository.save_record(campaign_slug, record)
            created += 1
            existing_titles.add(title.lower())
        return created

    def _expand_record_sets(
        self,
        campaign_slug: str,
        campaign_name: str,
        system_name: str,
        brief: str,
        active_rules: str,
    ) -> dict[str, int]:
        if not self.provider:
            return {"lore": 0, "locations": 0, "factions": 0, "npcs": 0}
        targets = {"lore": 12, "locations": 14, "factions": 10, "npcs": 24}
        created_counts = {"lore": 0, "locations": 0, "factions": 0, "npcs": 0}
        for record_type, target_count in targets.items():
            attempts = 0
            while attempts < 2:
                current_count = len(self.repository.list_records(campaign_slug, record_type))
                deficit = target_count - current_count
                if deficit <= 0:
                    break
                batch_size = min(max(deficit, 4), 14 if record_type == "npcs" else 10)
                items = self._generate_record_batch(
                    campaign_slug,
                    campaign_name=campaign_name,
                    system_name=system_name,
                    brief=brief,
                    active_rules=active_rules,
                    record_type=record_type,
                    batch_size=batch_size,
                )
                if not items:
                    break
                added = self._save_generated_records(campaign_slug, record_type, items)
                created_counts[record_type] += added
                if added == 0:
                    break
                attempts += 1
        return created_counts

    def _generate_record_batch(
        self,
        campaign_slug: str,
        campaign_name: str,
        system_name: str,
        brief: str,
        active_rules: str,
        record_type: str,
        batch_size: int,
    ) -> list[dict[str, Any]]:
        world_overview = self.repository.read_world_overview(campaign_slug)
        campaign_notes = self.repository.read_campaign_notes(campaign_slug)
        campaign_plot = self.repository.read_campaign_plot(campaign_slug)
        existing_titles = [item.get("title", "").strip() for item in self.repository.list_records(campaign_slug, record_type)]
        title_block = "\n".join(f"- {title}" for title in existing_titles[:120] if title) or "- none yet"
        prompt = (
            f"{self.worldbuilder_prompt}\n\n"
            "Generate additional campaign records in JSON only.\n"
            "Schema:\n"
            "{\n"
            '  "items": [{"title": string, "body": string, "tags": [string], "hidden": boolean}]\n'
            "}\n"
            "Rules:\n"
            f"- Generate exactly {batch_size} items.\n"
            "- Titles must be unique and not collide with existing titles.\n"
            "- Keep body practical for active play, 2-5 sentences.\n"
            "- hidden=true only for GM-only information.\n"
            "- Preserve continuity with existing overview, notes, plot, and blueprint.\n\n"
            f"# Campaign\nName: {campaign_name}\nSystem: {system_name}\n\n"
            f"# Record Type\n{record_type}\n\n"
            f"# Builder Brief\n{brief or 'No extra brief provided.'}\n\n"
            f"# Active Rules\n{active_rules[:5000]}\n\n"
            f"# World Overview\n{world_overview[:2500]}\n\n"
            f"# Campaign Notes\n{campaign_notes[:2500]}\n\n"
            f"# Campaign Plot\n{campaign_plot[:2500]}\n\n"
            f"# Existing {record_type.title()} Titles\n{title_block}\n"
        )
        raw = self._complete(prompt).strip()
        return self._coerce_record_batch(raw)

    def _coerce_record_batch(self, raw: str) -> list[dict[str, Any]]:
        parsed = self._extract_json(raw)
        if not parsed:
            return []
        if isinstance(parsed.get("items"), list):
            return self._coerce_records(parsed.get("items", []))
        if isinstance(parsed.get("records"), list):
            return self._coerce_records(parsed.get("records", []))
        return []

    def _coerce_blueprint(self, raw: Any) -> dict[str, Any]:
        if not isinstance(raw, dict):
            return {}
        blueprint: dict[str, Any] = {}
        premise = str(raw.get("premise", "")).strip()
        if premise:
            blueprint["premise"] = premise
        for key, limit in self.BLUEPRINT_LIST_LIMITS.items():
            value = raw.get(key, [])
            if not isinstance(value, list):
                continue
            items = [str(item).strip() for item in value if str(item).strip()]
            if items:
                blueprint[key] = items[:limit]
        if not blueprint:
            return {}
        return blueprint

    def _coerce_conversation(self, raw: Any) -> list[dict[str, str]]:
        if not isinstance(raw, list):
            return []
        output: list[dict[str, str]] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            role = str(item.get("role", "")).strip().lower()
            content = str(item.get("content", "")).strip()
            if role not in {"user", "assistant"} or not content:
                continue
            output.append({"role": role, "content": content})
        return output[-60:]

    def _format_conversation(self, conversation: list[dict[str, str]]) -> str:
        if not conversation:
            return "No prior messages."
        lines: list[str] = []
        for item in conversation[-60:]:
            role = item.get("role", "user").strip().upper()
            content = item.get("content", "").strip()
            if not content:
                continue
            lines.append(f"{role}: {content}")
        return "\n".join(lines) if lines else "No prior messages."

    def _conversation_to_brief(self, conversation: list[dict[str, str]]) -> str:
        lines = [item.get("content", "").strip() for item in conversation if item.get("content", "").strip()]
        if not lines:
            return ""
        return "\n".join(lines[-12:])

    def _save_interactive_session(self, campaign_slug: str, session: dict[str, Any]) -> None:
        state = self.repository.load_campaign_state(campaign_slug)
        state[self.INTERACTIVE_SESSION_KEY] = session
        self.repository.save_campaign_state(campaign_slug, state)

    def _maybe_refine_campaign_workspace(
        self,
        *,
        campaign_slug: str,
        campaign_name: str,
        progress_callback: ProgressCallback = None,
    ) -> None:
        if not self.provider or not self.settings:
            return
        if not self.settings.provider.workspace_agentic:
            return
        if self.settings.provider.name.strip().lower() != "codex":
            return
        if not hasattr(self.provider, "run_scoped_workspace_task"):
            return

        campaign_path = self.repository.campaign_path(campaign_slug)
        if not campaign_path.exists():
            return
        prompt = (
            "Refine the files in this campaign workspace.\n"
            "Keep all edits inside this folder only.\n"
            "Improve the generated campaign reference files, state, records, and notes without changing established facts.\n"
            "Focus on:\n"
            "- world_overview.md\n"
            "- campaign_notes.md\n"
            "- campaign_plot.md\n"
            "- campaign_info.md\n"
            "- state/campaign_state.json\n"
            "- state/active_rules.md\n"
            "- state/ruleset_compendium.md\n"
            "- chronicle.md\n"
            "- sessions/session_summaries.md\n"
            "- character and record folders if they already exist\n\n"
            "Goals:\n"
            "- Keep continuity intact.\n"
            "- Preserve hidden GM facts and unresolved threads.\n"
            "- Add clarity and depth where the folder already contains supporting evidence.\n"
            "- Do not invent campaign history that is not grounded in the existing files.\n"
            "- Do not touch files outside this campaign folder.\n"
        )
        self._report_progress(progress_callback, 98, f"Refining campaign workspace for {campaign_name}")
        try:
            result = self.provider.run_scoped_workspace_task(prompt, campaign_path)
            self.logger.info(
                "Scoped Codex campaign refinement completed: campaign_slug=%s synced_files=%s deleted_files=%s response_chars=%s",
                campaign_slug,
                len(result.synced_files),
                len(result.deleted_files),
                len(result.output_text),
            )
        except Exception as exc:  # pragma: no cover - optional refinement
            self.logger.warning("Scoped Codex campaign refinement failed: campaign_slug=%s error=%s", campaign_slug, exc)

    def _merge_unique(self, existing: list[str], additions: list[str], limit: int) -> list[str]:
        output: list[str] = []
        seen: set[str] = set()
        for item in existing + additions:
            token = str(item).strip()
            if not token:
                continue
            key = token.lower()
            if key in seen:
                continue
            output.append(token)
            seen.add(key)
        return output[-limit:]

    def _complete(self, prompt: str) -> str:
        if not self.provider:
            return ""
        try:
            return self.provider.complete(prompt)
        except Exception as exc:  # pragma: no cover - provider runtime failure
            self.provider_error = str(exc)
            return ""

    def _load_prompt(self, filename: str) -> str:
        path = bundled_path("prompts", filename)
        if path.exists():
            return path.read_text(encoding="utf-8")
        return ""

    def _strip_code_fence(self, text: str) -> str:
        stripped = text.strip()
        if not stripped.startswith("```"):
            return stripped
        stripped = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", stripped)
        stripped = re.sub(r"\s*```$", "", stripped)
        return stripped.strip()

    def _extract_json(self, text: str) -> dict[str, Any]:
        if not text:
            return {}
        payload = self._strip_code_fence(text).strip()
        start = payload.find("{")
        end = payload.rfind("}")
        if start == -1 or end == -1 or end <= start:
            return {}
        fragment = payload[start : end + 1]
        try:
            result = json.loads(fragment)
        except Exception:
            return {}
        return result if isinstance(result, dict) else {}
