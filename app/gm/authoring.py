from __future__ import annotations

import json
import hashlib
from pathlib import Path
import re
from typing import Any, Callable

from app.core.config import AppSettings
from app.core.models import CampaignRecord, Character, HouseRule, utc_now
from app.core.paths import bundled_path
from app.llm.providers import OfflineProvider, create_provider
from app.storage.repository import Repository


class AuthoringService:
    ProgressCallback = Callable[[int, str], None] | None

    def __init__(self, root: Path, settings: AppSettings, repository: Repository) -> None:
        self.root = root
        self.settings = settings
        self.repository = repository
        self.provider = None
        self.provider_error: str | None = None
        self.character_prompt = self._load_prompt("character_creator.md")
        self.worldbuilder_prompt = self._load_prompt("worldbuilder.md")
        self.session_prompt = self._load_prompt("session_runner.md")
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
        except Exception:  # pragma: no cover - progress reporting should never break authoring
            pass

    def draft_character(
        self,
        campaign_slug: str | None,
        system_name: str,
        payload: dict[str, Any],
        progress_callback: ProgressCallback = None,
    ) -> tuple[Character, str]:
        constraints: dict[str, Any] = {}
        if campaign_slug:
            self._require_selected_ruleset(campaign_slug)
            constraints, _ = self.get_character_constraints(campaign_slug, system_name)

        normalized_payload = self._normalize_character_payload(payload)
        self._validate_character_payload(normalized_payload, constraints)
        fallback = self._build_strict_character(normalized_payload, constraints)

        if not self.provider:
            return fallback, "fallback"

        active_rules = self.repository.read_active_rules(campaign_slug) if campaign_slug else ""
        self._report_progress(progress_callback, 15, f"Drafting character for {system_name}")
        prompt = (
            f"{self.character_prompt}\n\n"
            "Build a single character sheet from the provided payload using strict ruleset constraints. Return JSON only.\n"
            "Schema:\n"
            "{\n"
            '  "name": string,\n'
            '  "role": string,\n'
            '  "concept": string,\n'
            '  "ancestry": string,\n'
            '  "background": string,\n'
            '  "drive": string,\n'
            '  "flaw": string,\n'
            '  "bonds": [string],\n'
            '  "notes": string,\n'
            '  "stats": {string: string},\n'
            '  "system_fields": {string: string}\n'
            "}\n"
            "Hard Rules:\n"
            "- Do not invent or rename class/job/role names.\n"
            "- Do not invent or rename ancestry/species names.\n"
            "- Role and ancestry must stay within allowed options.\n"
            "- Use only allowed stat and system field keys when those lists are provided.\n"
            "- Preserve user intent and fill missing details conservatively.\n"
            "- Return JSON only.\n\n"
            f"# Allowed Character Constraints\n{json.dumps(constraints, ensure_ascii=True)}\n\n"
            f"# Active Rules\n{active_rules[:9000] if active_rules else 'No active rules.'}\n\n"
            f"# Input Payload\n{json.dumps(normalized_payload, ensure_ascii=True)}"
        )

        raw = self._complete(prompt)
        parsed = self._extract_json(raw)
        if not parsed:
            return fallback, "fallback"

        candidate_payload = {
            "name": self._value_or(parsed.get("name"), fallback.name),
            "role": self._value_or(parsed.get("role"), fallback.role),
            "concept": self._value_or(parsed.get("concept"), fallback.concept),
            "ancestry": self._value_or(parsed.get("ancestry"), fallback.ancestry),
            "background": self._value_or(parsed.get("background"), fallback.background),
            "drive": self._value_or(parsed.get("drive"), fallback.drive),
            "flaw": self._value_or(parsed.get("flaw"), fallback.flaw),
            "bonds": self._coerce_list(parsed.get("bonds"), fallback.bonds),
            "notes": self._value_or(parsed.get("notes"), fallback.notes),
            "stats": self._coerce_mapping(parsed.get("stats"), fallback.stats),
            "system_fields": self._coerce_mapping(parsed.get("system_fields"), fallback.system_fields),
        }
        self._validate_character_payload(candidate_payload, constraints)
        self._report_progress(progress_callback, 100, f"Completed character draft for {system_name}")
        return self._build_strict_character(candidate_payload, constraints), "ai"

    def suggest_character_options(
        self,
        campaign_slug: str,
        system_name: str,
        concept_hint: str = "",
        progress_callback: ProgressCallback = None,
    ) -> tuple[dict[str, Any], str]:
        self._require_selected_ruleset(campaign_slug)
        self._report_progress(progress_callback, 10, f"Reading character constraints for {system_name}")
        constraints, mode = self.get_character_constraints(
            campaign_slug,
            system_name,
            force_refresh=True,
            progress_callback=progress_callback,
        )

        roles = self._coerce_string_list(constraints.get("roles"), [], limit=40)
        if not roles:
            raise RuntimeError(
                "No classes/jobs could be extracted from the selected ruleset. "
                "Re-ingest source books with explicit character creation sections and reload ruleset options."
            )

        ancestries = self._coerce_string_list(constraints.get("ancestries"), [], limit=40)
        backgrounds = self._coerce_string_list(constraints.get("backgrounds"), [], limit=40)
        starter_concepts = [concept_hint.strip()] if concept_hint.strip() else []
        build_notes = self._coerce_string_list(
            constraints.get("notes"),
            [
                "Character creation is locked to terms extracted from attached rulebooks.",
                "Class/job options come from ruleset extraction, not ad-hoc generation.",
            ],
            limit=16,
        )

        active_rules = self.repository.read_active_rules(campaign_slug)
        role_aliases = constraints.get("role_aliases", {}) if isinstance(constraints.get("role_aliases", {}), dict) else {}
        canonical_roles = self._coerce_string_list(constraints.get("canonical_roles"), roles, limit=64)
        ancestry_aliases = constraints.get("ancestry_aliases", {}) if isinstance(constraints.get("ancestry_aliases", {}), dict) else {}
        canonical_ancestries = self._coerce_string_list(constraints.get("canonical_ancestries"), ancestries, limit=64)

        role_details: dict[str, str] = {}
        for name in roles[:24]:
            canonical_name = str(role_aliases.get(name, name)).strip() or name
            snippet = self._extract_option_snippet(active_rules, canonical_name)
            if canonical_name.lower() != name.lower():
                snippet = f"Setting Name: {name}\nCanonical Rules Class: {canonical_name}\n\n{snippet}"
            role_details[name] = snippet

        ancestry_details: dict[str, str] = {}
        for name in ancestries[:24]:
            canonical_name = str(ancestry_aliases.get(name, name)).strip() or name
            snippet = self._extract_option_snippet(active_rules, canonical_name)
            if canonical_name.lower() != name.lower():
                snippet = f"Setting Name: {name}\nCanonical Rules Species: {canonical_name}\n\n{snippet}"
            ancestry_details[name] = snippet

        options = {
            "roles": roles,
            "canonical_roles": canonical_roles,
            "role_aliases": role_aliases,
            "role_details": role_details,
            "ancestries": ancestries,
            "canonical_ancestries": canonical_ancestries,
            "ancestry_aliases": ancestry_aliases,
            "ancestry_details": ancestry_details,
            "backgrounds": backgrounds,
            "stats_fields": self._coerce_string_list(constraints.get("stats_fields"), [], limit=48),
            "system_fields": self._coerce_string_list(constraints.get("system_fields"), [], limit=48),
            "starter_concepts": starter_concepts,
            "build_notes": build_notes,
        }
        self._report_progress(progress_callback, 100, f"Completed character option load for {system_name}")
        return options, mode

    def explain_character_option(
        self,
        campaign_slug: str,
        system_name: str,
        option_kind: str,
        option_name: str,
    ) -> tuple[str, str]:
        self._require_selected_ruleset(campaign_slug)
        name = option_name.strip()
        if not name:
            return "No option selected.", "fallback"

        constraints, _ = self.get_character_constraints(campaign_slug, system_name, force_refresh=True)
        kind = option_kind.strip().lower()
        resolved_name = name
        if kind in {"role", "class", "job"}:
            resolved_role = self._resolve_role_choice(name, constraints)
            if resolved_role:
                resolved_name = resolved_role["canonical"]
        elif kind in {"species", "ancestry", "race", "lineage", "heritage"}:
            resolved_ancestry = self._resolve_ancestry_choice(name, constraints)
            if resolved_ancestry:
                resolved_name = resolved_ancestry["canonical"]

        active_rules = self.repository.read_active_rules(campaign_slug)
        fallback = self._extract_option_snippet(active_rules, resolved_name)
        if resolved_name.lower() != name.lower():
            fallback = f"Setting Name: {name}\nCanonical Rules Entry: {resolved_name}\n\n{fallback}"

        if not self.provider:
            return fallback, "fallback"

        prompt = (
            f"{self.character_prompt}\n\n"
            "Explain this character option from the active rules.\n"
            "Return concise markdown only.\n"
            "Required sections:\n"
            "- What It Is\n"
            "- How It Works In Play\n"
            "- Build Tips\n"
            "Rules:\n"
            "- Use only active rules context when possible.\n"
            "- If uncertain, explicitly say uncertainty.\n"
            "- Keep under 180 words.\n\n"
            f"# System\n{system_name}\n\n"
            f"# Option Kind\n{option_kind}\n\n"
            f"# Option Name (Display)\n{name}\n\n"
            f"# Option Name (Canonical Rules)\n{resolved_name}\n\n"
            f"# Active Rules\n{active_rules[:9000]}"
        )
        raw = self._complete(prompt).strip()
        if not raw:
            return fallback, "fallback"
        return self._strip_code_fence(raw), "ai"

    def refine_record(

        self,
        campaign_slug: str | None,
        record_type: str,
        title: str,
        body: str,
        tags: list[str],
        hidden: bool,
    ) -> tuple[CampaignRecord, str]:
        fallback = CampaignRecord(title=title, body=body, record_type=record_type, tags=tags, hidden=hidden)
        if not self.provider:
            return fallback, "fallback"
        active_rules = self.repository.read_active_rules(campaign_slug) if campaign_slug else ""
        prompt = (
            f"{self.worldbuilder_prompt}\n\n"
            "Refine this campaign record for storage and retrieval. Return JSON only.\n"
            "Schema:\n"
            "{\n"
            '  "title": string,\n'
            '  "body": string,\n'
            '  "tags": [string],\n'
            '  "hidden": boolean\n'
            "}\n"
            "Rules:\n"
            "- Keep body factual and concise.\n"
            "- Preserve established continuity.\n"
            "- Keep hidden=true only for GM-only information.\n\n"
            f"# Record Type\n{record_type}\n\n"
            f"# Active Rules\n{active_rules[:4000] if active_rules else 'No active rules.'}\n\n"
            f"# Input Record\n"
            f"{json.dumps({'title': title, 'body': body, 'tags': tags, 'hidden': hidden}, ensure_ascii=True)}"
        )
        raw = self._complete(prompt)
        parsed = self._extract_json(raw)
        if not parsed:
            return fallback, "fallback"
        record = CampaignRecord(
            title=self._value_or(parsed.get("title"), title),
            body=self._value_or(parsed.get("body"), body),
            record_type=record_type,
            tags=self._coerce_list(parsed.get("tags"), tags),
            hidden=bool(parsed.get("hidden", hidden)),
        )
        return record, "ai"

    def refine_house_rule(
        self,
        campaign_slug: str | None,
        title: str,
        text: str,
        rationale: str,
        precedence: str = "additive",
    ) -> tuple[HouseRule, str]:
        fallback = HouseRule(title=title, text=text, rationale=rationale, precedence=precedence)
        if not self.provider:
            return fallback, "fallback"
        active_rules = self.repository.read_active_rules(campaign_slug) if campaign_slug else ""
        prompt = (
            f"{self.session_prompt}\n\n"
            "Normalize this house rule and classify precedence. Return JSON only.\n"
            "Schema:\n"
            "{\n"
            '  "title": string,\n'
            '  "text": string,\n'
            '  "rationale": string,\n'
            '  "precedence": "additive" | "interpretation" | "override"\n'
            "}\n"
            "Rules:\n"
            "- Preserve the original intent and do not invent unrelated mechanics.\n"
            "- Use 'override' only when it explicitly supersedes baseline rules.\n"
            "- Use 'interpretation' only for resolving ambiguous rules.\n\n"
            f"# Active Rules\n{active_rules[:4500] if active_rules else 'No active rules.'}\n\n"
            f"# Input House Rule\n"
            f"{json.dumps({'title': title, 'text': text, 'rationale': rationale, 'precedence': precedence}, ensure_ascii=True)}"
        )
        raw = self._complete(prompt)
        parsed = self._extract_json(raw)
        if not parsed:
            return fallback, "fallback"
        precedence_value = str(parsed.get("precedence", precedence)).strip().lower()
        if precedence_value not in {"additive", "interpretation", "override"}:
            precedence_value = precedence
        house_rule = HouseRule(
            title=self._value_or(parsed.get("title"), title),
            text=self._value_or(parsed.get("text"), text),
            rationale=self._value_or(parsed.get("rationale"), rationale),
            precedence=precedence_value,
        )
        return house_rule, "ai"

    def improve_world_and_notes(
        self,
        campaign_slug: str | None,
        world_overview: str,
        campaign_notes: str,
        progress_callback: ProgressCallback = None,
    ) -> tuple[str, str, str]:
        fallback_world = world_overview.strip() or "No overview yet."
        fallback_notes = campaign_notes.strip() or "No notes yet."
        if not self.provider:
            return fallback_world, fallback_notes, "fallback"
        chronicle_tail = self.repository.read_chronicle(campaign_slug)[-2000:] if campaign_slug else ""
        self._report_progress(progress_callback, 15, "Refining world overview and campaign notes")
        prompt = (
            f"{self.worldbuilder_prompt}\n\n"
            "Refine and normalize world overview + campaign notes. Return JSON only.\n"
            "Schema:\n"
            "{\n"
            '  "world_overview_md": string,\n'
            '  "campaign_notes_md": string\n'
            "}\n"
            "Rules:\n"
            "- Preserve existing facts and continuity.\n"
            "- Keep both outputs concise and structured for session use.\n"
            "- Use markdown headings and short bullet points when useful.\n\n"
            f"# Current World Overview\n{fallback_world[:5500]}\n\n"
            f"# Current Campaign Notes\n{fallback_notes[:5500]}\n\n"
            f"# Recent Chronicle Tail\n{chronicle_tail or 'No chronicle yet.'}"
        )
        raw = self._complete(prompt)
        self._report_progress(progress_callback, 70, "Validating world and notes output")
        parsed = self._extract_json(raw)
        if not parsed:
            return fallback_world, fallback_notes, "fallback"
        self._report_progress(progress_callback, 100, "Completed world and notes refinement")
        return (
            self._value_or(parsed.get("world_overview_md"), fallback_world),
            self._value_or(parsed.get("campaign_notes_md"), fallback_notes),
            "ai",
        )

    def get_character_constraints(
        self,
        campaign_slug: str,
        system_name: str,
        force_refresh: bool = False,
        progress_callback: ProgressCallback = None,
    ) -> tuple[dict[str, Any], str]:
        self._require_selected_ruleset(campaign_slug)
        active_rules = self.repository.read_active_rules(campaign_slug)
        selected_rulebooks = sorted(self.repository.get_active_rulebooks(campaign_slug))
        signature = "|".join(selected_rulebooks)
        rules_digest = hashlib.sha256(active_rules.encode("utf-8")).hexdigest()

        state = self.repository.load_campaign_state(campaign_slug)
        role_profile = state.get("campaign_role_profile", {})
        role_profile_digest = hashlib.sha256(
            json.dumps(role_profile if isinstance(role_profile, dict) else {}, sort_keys=True, ensure_ascii=True).encode("utf-8")
        ).hexdigest()

        cached = state.get("character_ruleset_profile")
        if not force_refresh and isinstance(cached, dict):
            cached_signature = str(cached.get("rulebook_signature", "")).strip()
            cached_constraints = cached.get("constraints", {})
            cached_digest = str(cached.get("rules_digest", "")).strip()
            cached_role_digest = str(cached.get("role_profile_digest", "")).strip()
            if (
                cached_signature == signature
                and cached_digest == rules_digest
                and cached_role_digest == role_profile_digest
                and isinstance(cached_constraints, dict)
            ):
                normalized_cached = self._normalize_constraints(cached_constraints)
                if normalized_cached.get("roles"):
                    return normalized_cached, str(cached.get("mode", "cached"))

        constraints = self._extract_character_constraints_from_active_rules(active_rules)
        mode = "rules-index" if self._coerce_string_list(constraints.get("roles"), [], limit=64) else "heuristic"
        if self.provider:
            ai_constraints = self._extract_character_constraints_with_ai(
                system_name,
                active_rules,
                progress_callback=progress_callback,
            )
            if ai_constraints:
                constraints = self._merge_character_constraints(constraints, ai_constraints)
                mode = "ai"
        if not self._coerce_string_list(constraints.get("roles"), [], limit=64):
            heuristic_constraints = self._extract_character_constraints_heuristic(active_rules)
            constraints = self._merge_character_constraints(constraints, heuristic_constraints)
            if mode != "ai":
                mode = "heuristic"

        normalized = self._normalize_constraints(constraints)
        normalized = self._apply_campaign_role_profile(normalized, role_profile)
        if not normalized.get("roles"):
            raise RuntimeError(
                "No classes/jobs could be extracted from selected ruleset. "
                "Re-ingest source books with explicit character creation sections, then reload ruleset options."
            )

        state["character_ruleset_profile"] = {
            "rulebook_signature": signature,
            "mode": mode,
            "generated_at": utc_now(),
            "rules_digest": rules_digest,
            "role_profile_digest": role_profile_digest,
            "constraints": normalized,
        }
        self.repository.save_campaign_state(campaign_slug, state)
        return normalized, mode

    def _extract_character_constraints_from_active_rules(self, active_rules: str) -> dict[str, Any]:
        roles = self._extract_options_from_headings(
            active_rules,
            [
                "canonical classes or jobs",
                "classes or jobs",
                "class",
                "classes",
                "job",
                "jobs",
                "role",
                "roles",
                "archetype",
                "playbook",
            ],
            limit=64,
        )
        ancestries = self._extract_options_from_headings(
            active_rules,
            [
                "canonical species or ancestries",
                "species or ancestries",
                "ancestry",
                "species",
                "race",
                "lineage",
                "heritage",
            ],
            limit=64,
        )
        backgrounds = self._extract_options_from_headings(
            active_rules,
            ["canonical backgrounds", "background", "origin", "upbringing", "calling"],
            limit=64,
        )
        key_stats = self._extract_options_from_headings(
            active_rules,
            ["canonical key stats", "attributes", "ability scores", "abilities", "stats", "core stats", "characteristics"],
            limit=48,
        )
        return {
            "roles": self._clean_option_list(roles, limit=64),
            "canonical_roles": self._clean_option_list(roles, limit=64),
            "ancestries": self._clean_option_list(ancestries, limit=64),
            "canonical_ancestries": self._clean_option_list(ancestries, limit=64),
            "backgrounds": self._clean_option_list(backgrounds, limit=64),
            "stats_fields": self._clean_option_list(key_stats, limit=48),
            "system_fields": [],
            "required_fields": ["name", "role"] + (["ancestry"] if ancestries else []),
            "notes": ["Character constraints preloaded from active rules canonical sections."],
        }

    def _extract_character_constraints_with_ai(
        self,
        system_name: str,
        active_rules: str,
        progress_callback: ProgressCallback = None,
    ) -> dict[str, Any]:
        option_context = self._extract_character_option_context(active_rules, max_chars=20000)
        prompt = self._build_character_constraints_prompt(system_name, option_context)
        raw = self._complete(prompt)
        self._report_progress(progress_callback, 65, f"Validating character draft for {system_name}")
        parsed = self._extract_json(raw)
        if parsed:
            return parsed
        # Retry once against head context in case extraction snippets miss early definitions.
        if option_context != active_rules[:16000]:
            retry_prompt = self._build_character_constraints_prompt(system_name, active_rules[:16000])
            retry_raw = self._complete(retry_prompt)
            retry_parsed = self._extract_json(retry_raw)
            if retry_parsed:
                return retry_parsed
        return {}

    def _build_character_constraints_prompt(self, system_name: str, rules_context: str) -> str:
        prompt = (
            f"{self.character_prompt}\n\n"
            "Extract strict character creation constraints from active rules. Return JSON only.\n"
            "Schema:\n"
            "{\n"
            '  "roles": [string],\n'
            '  "ancestries": [string],\n'
            '  "backgrounds": [string],\n'
            '  "stats_fields": [string],\n'
            '  "system_fields": [string],\n'
            '  "required_fields": [string],\n'
            '  "notes": [string]\n'
            "}\n"
            "Rules:\n"
            "- Use only explicit terms from active rules.\n"
            "- Do not invent generic placeholders.\n"
            "- If a category is absent in the rules, return an empty list for it.\n"
            "- required_fields may only include: name, role, ancestry, background, drive, flaw, bonds, stats, system_fields.\n"
            "- Keep option names short and exact.\n\n"
            f"# System\n{system_name}\n\n"
            f"# Active Rules\n{rules_context}"
        )
        return prompt

    def _extract_character_option_context(self, active_rules: str, max_chars: int = 20000) -> str:
        normalized = active_rules.replace("\r\n", "\n").replace("\r", "\n")
        if not normalized.strip():
            return ""
        lines = normalized.splitlines()
        keywords = [
            "canonical classes or jobs",
            "canonical species or ancestries",
            "canonical backgrounds",
            "canonical key stats",
            "classes or jobs",
            "species or ancestries",
            "class",
            "job",
            "ancestry",
            "species",
            "background",
            "attribute",
            "stat",
        ]
        snippets: list[str] = []
        for index, raw_line in enumerate(lines):
            lowered = raw_line.strip().lower()
            if not lowered:
                continue
            if not any(token in lowered for token in keywords):
                continue
            start = max(0, index - 8)
            end = min(len(lines), index + 24)
            snippet = "\n".join(lines[start:end]).strip()
            if snippet:
                snippets.append(snippet)
            if len(snippets) >= 120:
                break
        if not snippets:
            return normalized[:max_chars]
        joined = "\n\n".join(snippets)
        if len(joined) < min(6000, max_chars // 2):
            head = normalized[: max_chars // 2]
            joined = f"{joined}\n\n{head}".strip()
        return joined[:max_chars]

    def _extract_character_constraints_heuristic(self, active_rules: str) -> dict[str, Any]:
        roles = self._extract_options_from_headings(
            active_rules,
            ["class", "classes", "job", "jobs", "role", "roles", "archetype", "playbook"],
            limit=48,
        )
        ancestries = self._extract_options_from_headings(
            active_rules,
            ["ancestry", "species", "race", "lineage", "heritage"],
            limit=48,
        )
        backgrounds = self._extract_options_from_headings(
            active_rules,
            ["background", "origin", "upbringing", "calling"],
            limit=48,
        )
        stats_fields = self._extract_options_from_headings(
            active_rules,
            ["attributes", "ability scores", "abilities", "stats", "core stats", "characteristics"],
            limit=32,
        )
        system_fields = self._extract_options_from_headings(
            active_rules,
            ["character sheet", "resources", "derived", "tracks", "meters", "slots"],
            limit=32,
        )

        notes = [
            "Options were derived from headings and bullet lists in active rules.",
            "If expected classes/species are missing, improve rulebook formatting and re-ingest.",
        ]
        return {
            "roles": roles,
            "ancestries": ancestries,
            "backgrounds": backgrounds,
            "stats_fields": stats_fields,
            "system_fields": system_fields,
            "required_fields": ["name", "role"] + (["ancestry"] if ancestries else []),
            "notes": notes,
        }

    def _merge_character_constraints(self, base: dict[str, Any], extra: dict[str, Any]) -> dict[str, Any]:
        merged = dict(base)
        merged["roles"] = self._merge_string_lists(base.get("roles"), extra.get("roles"), limit=64)
        merged["canonical_roles"] = self._merge_string_lists(
            base.get("canonical_roles"),
            extra.get("canonical_roles"),
            limit=64,
        )
        if not merged["canonical_roles"]:
            merged["canonical_roles"] = merged["roles"][:]
        merged["ancestries"] = self._merge_string_lists(base.get("ancestries"), extra.get("ancestries"), limit=64)
        merged["canonical_ancestries"] = self._merge_string_lists(
            base.get("canonical_ancestries"),
            extra.get("canonical_ancestries"),
            limit=64,
        )
        if not merged["canonical_ancestries"]:
            merged["canonical_ancestries"] = merged["ancestries"][:]
        merged["backgrounds"] = self._merge_string_lists(base.get("backgrounds"), extra.get("backgrounds"), limit=64)
        merged["stats_fields"] = self._merge_string_lists(base.get("stats_fields"), extra.get("stats_fields"), limit=48)
        merged["system_fields"] = self._merge_string_lists(base.get("system_fields"), extra.get("system_fields"), limit=48)
        merged["required_fields"] = self._merge_string_lists(
            base.get("required_fields"),
            extra.get("required_fields"),
            limit=24,
        )
        merged["notes"] = self._merge_string_lists(base.get("notes"), extra.get("notes"), limit=24)

        role_aliases: dict[str, str] = {}
        for payload in [base.get("role_aliases", {}), extra.get("role_aliases", {})]:
            if not isinstance(payload, dict):
                continue
            for display_name, canonical_name in payload.items():
                display = str(display_name).strip()
                canonical = str(canonical_name).strip()
                if display and canonical:
                    role_aliases[display] = canonical
        if role_aliases:
            merged["role_aliases"] = role_aliases

        ancestry_aliases: dict[str, str] = {}
        for payload in [base.get("ancestry_aliases", {}), extra.get("ancestry_aliases", {})]:
            if not isinstance(payload, dict):
                continue
            for display_name, canonical_name in payload.items():
                display = str(display_name).strip()
                canonical = str(canonical_name).strip()
                if display and canonical:
                    ancestry_aliases[display] = canonical
        if ancestry_aliases:
            merged["ancestry_aliases"] = ancestry_aliases

        return merged

    def _merge_string_lists(self, first: Any, second: Any, limit: int) -> list[str]:
        output: list[str] = []
        seen: set[str] = set()
        for source in [first, second]:
            if not isinstance(source, list):
                continue
            for item in source:
                token = str(item).strip()
                if not token:
                    continue
                lowered = token.lower()
                if lowered in seen:
                    continue
                seen.add(lowered)
                output.append(token)
                if len(output) >= limit:
                    return self._clean_option_list(output, limit=limit)
        return self._clean_option_list(output, limit=limit)

    def _clean_option_list(self, values: list[str], limit: int) -> list[str]:
        blocked_prefixes = [
            "no explicit",
            "no canonical",
            "no active",
            "no selected",
            "no rulebook",
            "none",
            "n/a",
            "not available",
        ]
        output: list[str] = []
        seen: set[str] = set()
        for raw in values:
            token = str(raw).strip()
            if not token:
                continue
            lowered = token.lower()
            if any(lowered.startswith(prefix) for prefix in blocked_prefixes):
                continue
            if lowered in {"none", "n/a", "na"}:
                continue
            if len(token) > 96:
                continue
            if lowered in seen:
                continue
            seen.add(lowered)
            output.append(token)
            if len(output) >= limit:
                break
        return output

    def _normalize_constraints(self, constraints: dict[str, Any]) -> dict[str, Any]:
        roles = self._clean_option_list(self._coerce_string_list(constraints.get("roles"), [], limit=64), limit=64)
        ancestries = self._clean_option_list(self._coerce_string_list(constraints.get("ancestries"), [], limit=64), limit=64)
        backgrounds = self._clean_option_list(self._coerce_string_list(constraints.get("backgrounds"), [], limit=64), limit=64)
        stats_fields = self._clean_option_list(self._coerce_string_list(constraints.get("stats_fields"), [], limit=48), limit=48)
        system_fields = self._clean_option_list(self._coerce_string_list(constraints.get("system_fields"), [], limit=48), limit=48)
        notes = self._coerce_string_list(constraints.get("notes"), [], limit=24)

        canonical_roles = self._clean_option_list(
            self._coerce_string_list(constraints.get("canonical_roles"), roles, limit=64),
            limit=64,
        )
        if not canonical_roles:
            canonical_roles = roles[:]

        role_aliases_raw = constraints.get("role_aliases", {})
        role_aliases: dict[str, str] = {}
        canonical_role_lookup = {item.lower(): item for item in canonical_roles}
        if isinstance(role_aliases_raw, dict):
            for alias_name, canonical_name in role_aliases_raw.items():
                alias = str(alias_name).strip()
                canonical_token = str(canonical_name).strip()
                canonical = canonical_role_lookup.get(canonical_token.lower())
                if alias and canonical:
                    role_aliases[alias] = canonical
        for canonical in canonical_roles:
            role_aliases.setdefault(canonical, canonical)

        canonical_ancestries = self._clean_option_list(
            self._coerce_string_list(constraints.get("canonical_ancestries"), ancestries, limit=64),
            limit=64,
        )
        if not canonical_ancestries:
            canonical_ancestries = ancestries[:]

        ancestry_aliases_raw = constraints.get("ancestry_aliases", {})
        ancestry_aliases: dict[str, str] = {}
        canonical_ancestry_lookup = {item.lower(): item for item in canonical_ancestries}
        if isinstance(ancestry_aliases_raw, dict):
            for alias_name, canonical_name in ancestry_aliases_raw.items():
                alias = str(alias_name).strip()
                canonical_token = str(canonical_name).strip()
                canonical = canonical_ancestry_lookup.get(canonical_token.lower())
                if alias and canonical:
                    ancestry_aliases[alias] = canonical
        for canonical in canonical_ancestries:
            ancestry_aliases.setdefault(canonical, canonical)

        valid_required = {"name", "role", "ancestry", "background", "drive", "flaw", "bonds", "stats", "system_fields"}
        required_fields_raw = self._coerce_string_list(constraints.get("required_fields"), [], limit=24)
        required_fields: list[str] = []
        for field_name in required_fields_raw:
            lowered = field_name.strip().lower()
            if lowered in valid_required and lowered not in required_fields:
                required_fields.append(lowered)
        if "name" not in required_fields:
            required_fields.insert(0, "name")
        if "role" not in required_fields:
            required_fields.append("role")
        if ancestries and "ancestry" not in required_fields:
            required_fields.append("ancestry")

        return {
            "roles": roles,
            "canonical_roles": canonical_roles,
            "role_aliases": role_aliases,
            "ancestries": ancestries,
            "canonical_ancestries": canonical_ancestries,
            "ancestry_aliases": ancestry_aliases,
            "backgrounds": backgrounds,
            "stats_fields": stats_fields,
            "system_fields": system_fields,
            "required_fields": required_fields,
            "notes": notes,
        }

    def _apply_campaign_role_profile(self, constraints: dict[str, Any], raw_profile: Any) -> dict[str, Any]:
        if not isinstance(raw_profile, dict):
            return constraints

        updated = dict(constraints)
        notes = self._coerce_string_list(updated.get("notes"), [], limit=24)

        canonical_roles = self._coerce_string_list(updated.get("canonical_roles"), updated.get("roles", []), limit=64)
        aliases_raw = raw_profile.get("aliases", [])
        if canonical_roles and isinstance(aliases_raw, list):
            canonical_lookup = {item.lower(): item for item in canonical_roles}
            display_roles: list[str] = []
            role_aliases: dict[str, str] = {}
            seen_display: set[str] = set()
            covered_canonical: set[str] = set()

            for item in aliases_raw:
                if not isinstance(item, dict):
                    continue
                canonical_in = str(item.get("canonical_role", "")).strip()
                canonical = canonical_lookup.get(canonical_in.lower())
                if not canonical:
                    continue
                display_name = str(item.get("display_name", "")).strip() or canonical
                display_key = display_name.lower()
                if display_key in seen_display:
                    continue
                seen_display.add(display_key)
                display_roles.append(display_name)
                role_aliases[display_name] = canonical
                covered_canonical.add(canonical.lower())

            if display_roles:
                for canonical in canonical_roles:
                    if canonical.lower() not in covered_canonical:
                        if canonical.lower() not in seen_display:
                            display_roles.append(canonical)
                            seen_display.add(canonical.lower())
                        role_aliases.setdefault(canonical, canonical)
                updated["roles"] = display_roles
                updated["canonical_roles"] = canonical_roles
                updated["role_aliases"] = role_aliases
                notes.append("Class names are setting-flavored aliases mapped to canonical ruleset classes.")

        canonical_ancestries = self._coerce_string_list(
            updated.get("canonical_ancestries"),
            updated.get("ancestries", []),
            limit=64,
        )
        ancestry_aliases_raw = raw_profile.get("ancestry_aliases", [])
        if canonical_ancestries and isinstance(ancestry_aliases_raw, list):
            canonical_lookup = {item.lower(): item for item in canonical_ancestries}
            display_ancestries: list[str] = []
            ancestry_aliases: dict[str, str] = {}
            seen_display: set[str] = set()
            covered_canonical: set[str] = set()

            for item in ancestry_aliases_raw:
                if not isinstance(item, dict):
                    continue
                canonical_in = str(item.get("canonical_ancestry", "")).strip()
                canonical = canonical_lookup.get(canonical_in.lower())
                if not canonical:
                    continue
                display_name = str(item.get("display_name", "")).strip() or canonical
                display_key = display_name.lower()
                if display_key in seen_display:
                    continue
                seen_display.add(display_key)
                display_ancestries.append(display_name)
                ancestry_aliases[display_name] = canonical
                covered_canonical.add(canonical.lower())

            if display_ancestries:
                for canonical in canonical_ancestries:
                    if canonical.lower() not in covered_canonical:
                        if canonical.lower() not in seen_display:
                            display_ancestries.append(canonical)
                            seen_display.add(canonical.lower())
                        ancestry_aliases.setdefault(canonical, canonical)
                updated["ancestries"] = display_ancestries
                updated["canonical_ancestries"] = canonical_ancestries
                updated["ancestry_aliases"] = ancestry_aliases
                notes.append("Species names are setting-flavored aliases mapped to canonical ruleset entries.")

        updated["notes"] = self._coerce_string_list(notes, [], limit=24)
        return updated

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

    def _normalize_character_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        return {
            "name": str(payload.get("name", "")).strip(),
            "role": str(payload.get("role", "")).strip(),
            "concept": str(payload.get("concept", "")).strip(),
            "ancestry": str(payload.get("ancestry", "")).strip(),
            "background": str(payload.get("background", "")).strip(),
            "drive": str(payload.get("drive", "")).strip(),
            "flaw": str(payload.get("flaw", "")).strip(),
            "bonds": self._coerce_list(payload.get("bonds"), []),
            "notes": str(payload.get("notes", "")).strip(),
            "stats": self._coerce_mapping(payload.get("stats"), {}),
            "system_fields": self._coerce_mapping(payload.get("system_fields"), {}),
        }

    def _validate_character_payload(self, payload: dict[str, Any], constraints: dict[str, Any]) -> None:
        name = str(payload.get("name", "")).strip()
        if not name:
            raise RuntimeError("Character name is required.")

        role_options = self._coerce_string_list(constraints.get("roles"), [], limit=64)
        role = str(payload.get("role", "")).strip()
        if role_options:
            resolved_role = self._resolve_role_choice(role, constraints)
            if not resolved_role:
                preview = ", ".join(role_options[:12])
                raise RuntimeError(
                    "Role/class must match selected ruleset options. "
                    f"Allowed: {preview}{'...' if len(role_options) > 12 else ''}"
                )
            payload["role"] = resolved_role["display"]
            payload["_canonical_role"] = resolved_role["canonical"]
        elif not role:
            raise RuntimeError("Role/class is required.")

        ancestry_options = self._coerce_string_list(constraints.get("ancestries"), [], limit=64)
        ancestry = str(payload.get("ancestry", "")).strip()
        if ancestry_options:
            resolved_ancestry = self._resolve_ancestry_choice(ancestry, constraints)
            if not resolved_ancestry:
                preview = ", ".join(ancestry_options[:12])
                raise RuntimeError(
                    "Ancestry/species must match selected ruleset options. "
                    f"Allowed: {preview}{'...' if len(ancestry_options) > 12 else ''}"
                )
            payload["ancestry"] = resolved_ancestry["display"]
            payload["_canonical_ancestry"] = resolved_ancestry["canonical"]

        background_options = self._coerce_string_list(constraints.get("backgrounds"), [], limit=64)
        background = str(payload.get("background", "")).strip()
        if background and background_options:
            canonical_background = self._canonical_choice(background, background_options)
            if not canonical_background:
                preview = ", ".join(background_options[:12])
                raise RuntimeError(
                    "Background must match selected ruleset options when provided. "
                    f"Allowed: {preview}{'...' if len(background_options) > 12 else ''}"
                )
            payload["background"] = canonical_background

        allowed_stats = self._coerce_string_list(constraints.get("stats_fields"), [], limit=64)
        stats = self._coerce_mapping(payload.get("stats"), {})
        if allowed_stats:
            unknown_stats = [key for key in stats.keys() if not self._canonical_choice(key, allowed_stats)]
            if unknown_stats:
                raise RuntimeError(
                    "Stats include unsupported keys for the selected ruleset: "
                    + ", ".join(unknown_stats[:8])
                )

        allowed_system_fields = self._coerce_string_list(constraints.get("system_fields"), [], limit=64)
        system_fields = self._coerce_mapping(payload.get("system_fields"), {})
        if allowed_system_fields:
            unknown_fields = [key for key in system_fields.keys() if not self._canonical_choice(key, allowed_system_fields)]
            if unknown_fields:
                raise RuntimeError(
                    "System fields include unsupported keys for the selected ruleset: "
                    + ", ".join(unknown_fields[:8])
                )

        required_fields = self._coerce_string_list(constraints.get("required_fields"), ["name", "role"], limit=24)
        missing = [field for field in required_fields if self._is_missing_payload_field(payload, field)]
        if missing:
            raise RuntimeError(
                "Character payload is missing required ruleset fields: " + ", ".join(missing)
            )

    def _build_strict_character(self, payload: dict[str, Any], constraints: dict[str, Any]) -> Character:
        ancestry_options = self._coerce_string_list(constraints.get("ancestries"), [], limit=64)
        background_options = self._coerce_string_list(constraints.get("backgrounds"), [], limit=64)
        stat_options = self._coerce_string_list(constraints.get("stats_fields"), [], limit=64)
        system_field_options = self._coerce_string_list(constraints.get("system_fields"), [], limit=64)

        resolved_role = self._resolve_role_choice(str(payload.get("role", "")).strip(), constraints)
        role_display = resolved_role["display"] if resolved_role else str(payload.get("role", "")).strip()
        role_canonical = resolved_role["canonical"] if resolved_role else str(payload.get("_canonical_role", "")).strip()

        resolved_ancestry = self._resolve_ancestry_choice(str(payload.get("ancestry", "")).strip(), constraints)
        ancestry_display = resolved_ancestry["display"] if resolved_ancestry else str(payload.get("ancestry", "")).strip()
        ancestry_canonical = (
            resolved_ancestry["canonical"]
            if resolved_ancestry
            else self._canonical_choice(str(payload.get("ancestry", "")).strip(), ancestry_options)
            or str(payload.get("_canonical_ancestry", "")).strip()
        )

        background = self._canonical_choice(str(payload.get("background", "")).strip(), background_options) or str(payload.get("background", "")).strip()

        stats_raw = self._coerce_mapping(payload.get("stats"), {})
        stats: dict[str, Any] = {}
        if stat_options:
            for key in stat_options:
                matched = self._canonical_choice(key, list(stats_raw.keys()))
                if matched:
                    stats[key] = str(stats_raw.get(matched, "")).strip()
                else:
                    stats[key] = ""
        else:
            stats = {key: str(value).strip() for key, value in stats_raw.items()}

        system_raw = self._coerce_mapping(payload.get("system_fields"), {})
        system_fields: dict[str, Any] = {}
        if system_field_options:
            for key in system_field_options:
                matched = self._canonical_choice(key, list(system_raw.keys()))
                if matched:
                    system_fields[key] = str(system_raw.get(matched, "")).strip()
                else:
                    system_fields[key] = ""
        else:
            system_fields = {key: str(value).strip() for key, value in system_raw.items()}

        if role_canonical and role_canonical.lower() != role_display.lower():
            system_fields.setdefault("canonical_role", role_canonical)
        if ancestry_canonical and ancestry_canonical.lower() != ancestry_display.lower():
            system_fields.setdefault("canonical_ancestry", ancestry_canonical)

        return Character(
            name=str(payload.get("name", "")).strip(),
            role=role_display,
            concept=str(payload.get("concept", "")).strip(),
            ancestry=ancestry_display,
            background=background,
            drive=str(payload.get("drive", "")).strip(),
            flaw=str(payload.get("flaw", "")).strip(),
            bonds=self._coerce_list(payload.get("bonds"), []),
            notes=str(payload.get("notes", "")).strip(),
            stats=stats,
            system_fields=system_fields,
        )

    def _canonical_choice(self, value: str, options: list[str]) -> str | None:
        token = value.strip().lower()
        if not token:
            return None
        for option in options:
            if option.strip().lower() == token:
                return option
        return None

    def _resolve_role_choice(self, value: str, constraints: dict[str, Any]) -> dict[str, str] | None:
        token = value.strip().lower()
        if not token:
            return None

        role_aliases_raw = constraints.get("role_aliases", {})
        if isinstance(role_aliases_raw, dict):
            for display_name, canonical_name in role_aliases_raw.items():
                display = str(display_name).strip()
                canonical = str(canonical_name).strip()
                if display and canonical and display.lower() == token:
                    return {"display": display, "canonical": canonical}

        canonical_roles = self._coerce_string_list(
            constraints.get("canonical_roles"),
            self._coerce_string_list(constraints.get("roles"), [], limit=64),
            limit=64,
        )
        for canonical in canonical_roles:
            if canonical.lower() == token:
                return {"display": canonical, "canonical": canonical}

        role_options = self._coerce_string_list(constraints.get("roles"), [], limit=64)
        for display in role_options:
            if display.lower() == token:
                return {"display": display, "canonical": display}
        return None

    def _resolve_ancestry_choice(self, value: str, constraints: dict[str, Any]) -> dict[str, str] | None:
        token = value.strip().lower()
        if not token:
            return None

        ancestry_aliases_raw = constraints.get("ancestry_aliases", {})
        if isinstance(ancestry_aliases_raw, dict):
            for display_name, canonical_name in ancestry_aliases_raw.items():
                display = str(display_name).strip()
                canonical = str(canonical_name).strip()
                if display and canonical and display.lower() == token:
                    return {"display": display, "canonical": canonical}

        canonical_ancestries = self._coerce_string_list(
            constraints.get("canonical_ancestries"),
            self._coerce_string_list(constraints.get("ancestries"), [], limit=64),
            limit=64,
        )
        for canonical in canonical_ancestries:
            if canonical.lower() == token:
                return {"display": canonical, "canonical": canonical}

        ancestry_options = self._coerce_string_list(constraints.get("ancestries"), [], limit=64)
        for display in ancestry_options:
            if display.lower() == token:
                return {"display": display, "canonical": display}
        return None

    def _is_missing_payload_field(self, payload: dict[str, Any], field_name: str) -> bool:
        field = field_name.strip().lower()
        if field in {"name", "role", "concept", "ancestry", "background", "drive", "flaw", "notes"}:
            return not str(payload.get(field, "")).strip()
        if field == "bonds":
            bonds = payload.get("bonds", [])
            return not isinstance(bonds, list) or not any(str(item).strip() for item in bonds)
        if field == "stats":
            stats = payload.get("stats", {})
            return not isinstance(stats, dict) or not any(str(value).strip() for value in stats.values())
        if field == "system_fields":
            system_fields = payload.get("system_fields", {})
            return not isinstance(system_fields, dict) or not any(str(value).strip() for value in system_fields.values())
        return False

    def _complete(self, prompt: str) -> str:
        if not self.provider:
            return ""
        try:
            return self.provider.complete(prompt).strip()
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
        payload = self._strip_code_fence(text)
        start = payload.find("{")
        end = payload.rfind("}")
        if start == -1 or end == -1 or end <= start:
            return {}
        try:
            parsed = json.loads(payload[start : end + 1])
        except Exception:
            return {}
        return parsed if isinstance(parsed, dict) else {}

    def _value_or(self, value: Any, fallback: str) -> str:
        candidate = str(value).strip() if value is not None else ""
        return candidate or fallback

    def _coerce_mapping(self, value: Any, fallback: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(value, dict):
            return dict(fallback)
        output: dict[str, Any] = {}
        for key, item in value.items():
            token = str(key).strip()
            if token:
                output[token] = str(item).strip()
        if not output:
            return dict(fallback)
        return output

    def _coerce_list(self, value: Any, fallback: list[str]) -> list[str]:
        if not isinstance(value, list):
            return list(fallback)
        items = [str(item).strip() for item in value if str(item).strip()]
        return items or list(fallback)

    def _coerce_string_list(self, value: Any, fallback: list[str], limit: int = 12) -> list[str]:
        if not isinstance(value, list):
            return list(fallback)[:limit]
        items: list[str] = []
        seen: set[str] = set()
        for item in value:
            token = str(item).strip()
            if not token:
                continue
            lowered = token.lower()
            if lowered in seen:
                continue
            items.append(token)
            seen.add(lowered)
            if len(items) >= limit:
                break
        return items if items else list(fallback)[:limit]

    def _extract_option_snippet(self, active_rules: str, option_name: str) -> str:
        name = option_name.strip()
        if not name:
            return "No option selected."
        lines = active_rules.splitlines()
        lowered = name.lower()
        for idx, line in enumerate(lines):
            if lowered in line.lower():
                start = max(0, idx - 3)
                end = min(len(lines), idx + 8)
                excerpt = "\n".join(lines[start:end]).strip()
                if excerpt:
                    return excerpt
        return (
            f"No explicit '{name}' rule text was found in the active rules excerpt. "
            "Try regenerating options after attaching the most relevant rulebook."
        )

    def _require_selected_ruleset(self, campaign_slug: str) -> None:
        if not self.repository.list_rulebooks():
            raise RuntimeError("Character generation blocked: no ingested rulesets. Ingest a ruleset first.")
        selected_rulebooks = self.repository.get_active_rulebooks(campaign_slug)
        if not selected_rulebooks:
            raise RuntimeError(
                "Character generation blocked: no ruleset selected for this campaign. Select at least one ruleset."
            )
        active_rules = self.repository.read_active_rules(campaign_slug)
        if "## Ruleset:" not in active_rules:
            raise RuntimeError("Character generation blocked: active rules are unavailable for selected rulesets.")
