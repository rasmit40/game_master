from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Callable

from app.core.config import AppSettings
from app.core.models import ChronicleEntry
from app.gm.context import assemble_context
from app.retrieval.index import retrieve
from app.llm.providers import create_provider
from app.storage.repository import Repository


class SessionService:
    WATCHES = ["Morning", "Afternoon", "Evening", "Night"]
    ProgressCallback = Callable[[int, str], None] | None

    def __init__(self, root: Path, settings: AppSettings, repository: Repository) -> None:
        self.root = root
        self.settings = settings
        self.repository = repository
        self.provider_error: str | None = None
        self.provider = self._load_provider()

    def _report_progress(self, progress_callback: ProgressCallback, percent: int, message: str) -> None:
        if progress_callback is None:
            return
        try:
            progress_callback(max(0, min(100, int(percent))), str(message))
        except Exception:  # pragma: no cover - progress reporting should never break session play
            pass

    def _load_provider(self):
        try:
            self.provider_error = None
            return create_provider(self.settings.provider)
        except Exception as exc:  # pragma: no cover - defensive fallback
            self.provider_error = str(exc)
            fallback_settings = AppSettings(
                data_dir=self.settings.data_dir,
                provider=self.settings.provider.__class__(name="offline", model="local-fallback", api_key_env=self.settings.provider.api_key_env),
                retrieval_max_chunks=self.settings.retrieval_max_chunks,
            )
            return create_provider(fallback_settings.provider)

    def run_turn(
        self,
        campaign_slug: str,
        user_message: str,
        module_slug: str | None = None,
        progress_callback: ProgressCallback = None,
    ) -> tuple[str, list[str]]:
        self._require_selected_ruleset(campaign_slug)
        self._apply_pre_turn_reveals(campaign_slug, user_message, module_slug)
        self._report_progress(progress_callback, 15, "Assembling session context")
        prompt, labels = assemble_context(
            self.root,
            self.repository,
            campaign_slug,
            user_message,
            self.settings.retrieval_max_chunks,
            module_slug=module_slug,
            include_hidden_module_knowledge=False,
        )
        self._report_progress(progress_callback, 55, "Generating GM response")
        response = self.provider.complete(prompt)
        if self.provider_error:
            response = f"[Provider fallback: {self.provider_error}]\n\n{response}"
        response = self._enforce_module_secrecy(campaign_slug, module_slug, response)
        response = self._apply_house_ruling_labels(campaign_slug, response)
        self._report_progress(progress_callback, 80, "Saving chronicle and state updates")
        self.repository.append_chronicle(campaign_slug, ChronicleEntry(speaker="Player", text=user_message, context_used=labels))
        self.repository.append_chronicle(campaign_slug, ChronicleEntry(speaker="GM", text=response, context_used=labels))
        self._update_state(campaign_slug, user_message, response, module_slug=module_slug)
        self._report_progress(progress_callback, 100, "Completed session turn")
        return response, labels

    def _update_state(self, campaign_slug: str, user_message: str, response: str, module_slug: str | None = None) -> None:
        state = self.repository.load_campaign_state(campaign_slug)
        state["turn_count"] = int(state.get("turn_count", 0)) + 1
        state.setdefault("last_major_update_turn", 0)
        if module_slug:
            state["active_module"] = module_slug
        unresolved = state.setdefault("unresolved_threads", [])
        state.setdefault("inferred_facts", [])
        state.setdefault("discovered_facts", [])
        state.setdefault("hidden_gm_facts", [])
        state.setdefault("event_summaries", [])
        state.setdefault("campaign_blueprint", {})
        state.setdefault("suggested_trails", [])
        if "?" in user_message:
            unresolved.append(user_message.strip())
        state.setdefault("discovered_facts", []).append(response[:180])
        state.setdefault("session_summaries", []).append(
            {
                "player": user_message[:160],
                "gm": response[:160],
            }
        )
        state["session_summaries"] = state["session_summaries"][-10:]
        self._advance_time(state)
        self._infer_location(state, user_message)
        self._infer_threads(state, user_message, response)
        self._infer_inventory(state, response)
        self._update_module_state(campaign_slug, state, user_message, response)
        self._update_record_state(campaign_slug, state, user_message, response)
        self._auto_reveal_module_facts(campaign_slug, state, user_message, response)
        planner = self._llm_post_turn_planner(campaign_slug, state, user_message, response)
        self._apply_planner_updates(state, planner, user_message, response)
        self.repository.save_campaign_state(campaign_slug, state)
        self.repository.append_session_summary(
            campaign_slug,
            self._build_session_summary(state, user_message, response, planner),
        )

    def _require_selected_ruleset(self, campaign_slug: str) -> None:
        if not self.repository.list_rulebooks():
            raise RuntimeError("Session play is blocked: no ingested rulesets. Ingest a ruleset first.")
        selected_rulebooks = self.repository.get_active_rulebooks(campaign_slug)
        if not selected_rulebooks:
            raise RuntimeError("Session play is blocked: no ruleset selected for this campaign. Select a ruleset first.")
        active_rules = self.repository.read_active_rules(campaign_slug)
        if "## Ruleset:" not in active_rules:
            raise RuntimeError("Session play is blocked: active rules could not be built from selected rulesets.")

    def _advance_time(self, state: dict) -> None:
        timekeeping = state.setdefault("timekeeping", {"current_day": 1, "current_watch": "Morning"})
        current_watch = timekeeping.get("current_watch", "Morning")
        try:
            idx = self.WATCHES.index(current_watch)
        except ValueError:
            idx = 0
        next_idx = (idx + 1) % len(self.WATCHES)
        timekeeping["current_watch"] = self.WATCHES[next_idx]
        if next_idx == 0:
            timekeeping["current_day"] = int(timekeeping.get("current_day", 1)) + 1

    def _infer_location(self, state: dict, user_message: str) -> None:
        lowered = user_message.lower()
        match = re.search(r"(go to|travel to|enter|head to)\s+([a-z0-9 '\-]+)", lowered)
        if match:
            location = match.group(2).strip(" .,!?:;")
            state["current_location"] = location.title()
            location_states = state.setdefault("location_states", {})
            location_states.setdefault(location.title(), {"last_seen": "recently active"})
            self._append_inferred_fact(state, f"Likely location shift inferred from player intent: {location.title()}.")

    def _infer_threads(self, state: dict, user_message: str, response: str) -> None:
        unresolved = state.setdefault("unresolved_threads", [])
        lowered = user_message.lower()
        if any(token in lowered for token in ["investigate", "search", "find", "track", "where"]):
            unresolved.append(user_message.strip())
            self._append_inferred_fact(state, "The party is pursuing an active investigative thread.")
        state["unresolved_threads"] = unresolved[-12:]
        if "npc" in lowered or "talk to" in lowered or "ask " in lowered:
            npc_states = state.setdefault("npc_states", {})
            npc_states["recent_contact"] = response[:120]
            self._append_inferred_fact(state, "An NPC interaction likely affected current faction or social state.")
        state["current_scene"] = response.splitlines()[0][:120]

    def _infer_inventory(self, state: dict, response: str) -> None:
        inventory = state.setdefault("inventory", [])
        treasure_log = state.setdefault("treasure_log", [])
        for pattern in [r"find ([a-z0-9 '\-]+)", r"gain ([a-z0-9 '\-]+)", r"recover ([a-z0-9 '\-]+)"]:
            match = re.search(pattern, response.lower())
            if match:
                item = match.group(1).strip(" .,!?:;").title()
                if item not in inventory:
                    inventory.append(item)
                if item not in treasure_log:
                    treasure_log.append(item)

    def _auto_reveal_module_facts(self, campaign_slug: str, state: dict, user_message: str, response: str) -> None:
        module_slug = state.get("active_module")
        if not module_slug:
            return
        candidates = self._candidate_hidden_facts(campaign_slug, module_slug, user_message, response)
        for fact_line in candidates[:1]:
            self.repository.reveal_module_fact(campaign_slug, module_slug, fact_line)
            revealed = state.setdefault("revealed_module_facts", {})
            facts = revealed.setdefault(module_slug, [])
            if fact_line not in facts:
                facts.append(fact_line)
            state.setdefault("discovered_facts", []).append(fact_line[:180])
            break

    def _apply_pre_turn_reveals(self, campaign_slug: str, user_message: str, module_slug: str | None) -> None:
        state = self.repository.load_campaign_state(campaign_slug)
        active_module = module_slug or state.get("active_module")
        if not active_module:
            return
        for fact_line in self._candidate_hidden_facts(campaign_slug, active_module, user_message, "")[:1]:
            self.repository.reveal_module_fact(campaign_slug, active_module, fact_line)

    def _candidate_hidden_facts(self, campaign_slug: str, module_slug: str, user_message: str, response: str) -> list[str]:
        lowered = f"{user_message} {response}".lower()
        if not any(
            token in lowered
            for token in ["search", "inspect", "study", "read", "examine", "open", "touch", "look", "investigate", "listen"]
        ):
            return []
        hidden_chunks = self.repository.load_module_chunks_by_visibility(module_slug, visibility="hidden")
        if not hidden_chunks:
            return []
        candidates = retrieve(user_message, hidden_chunks, limit=2)
        if not candidates and any(term in lowered for term in ["relic", "journal", "light", "secret", "hidden"]):
            candidates = hidden_chunks[:1]
        revealed = set(self.repository.get_revealed_module_facts(campaign_slug, module_slug))
        facts: list[str] = []
        for chunk in candidates:
            fact_line = self._to_fact_line(chunk.get("text", ""))
            if fact_line and fact_line not in revealed:
                facts.append(fact_line)
        return facts

    def _update_module_state(self, campaign_slug: str, state: dict, user_message: str, response: str) -> None:
        module_slug = state.get("active_module")
        if not module_slug:
            return
        manifest = self.repository.get_module_manifest(module_slug)
        lowered_turn = f"{user_message} {response}".lower()

        discovered_locations = state.setdefault("discovered_locations", [])
        location_states = state.setdefault("location_states", {})
        for location in manifest.get("locations", []):
            location_text = str(location)
            candidate = self._extract_named_fragment(location_text)
            if candidate and any(token in lowered_turn for token in self._keywords(candidate)) and candidate not in discovered_locations:
                discovered_locations.append(candidate)
                location_states.setdefault(candidate, {"status": "discovered through play"})
                if not state.get("current_location"):
                    state["current_location"] = candidate
                self._append_inferred_fact(state, f"Module location likely discovered: {candidate}.")

        quest_threads = state.setdefault("quest_threads", [])
        for hook in manifest.get("hooks", []):
            hook_text = str(hook)
            if hook_text not in quest_threads and any(term in lowered_turn for term in hook_text.lower().split()[:3]):
                quest_threads.append(hook_text)
                self._append_inferred_fact(state, f"Quest thread likely advanced: {hook_text[:120]}")
        state["quest_threads"] = quest_threads[-10:]

        npc_states = state.setdefault("npc_states", {})
        for npc in manifest.get("npcs", []):
            npc_text = str(npc)
            name = self._extract_named_fragment(npc_text)
            if name and any(token in lowered_turn for token in self._keywords(name)):
                npc_states[name] = {"status": "engaged in current scene", "last_turn": response[:120]}
                self._append_inferred_fact(state, f"Module NPC likely engaged: {name}.")

        for treasure in manifest.get("treasures", []):
            treasure_text = str(treasure)
            if any(term in lowered_turn for term in ["relic", "treasure", "journal", "orrery"]):
                trimmed = treasure_text[:180]
                if trimmed not in state.setdefault("hidden_gm_facts", []):
                    state["hidden_gm_facts"].append(trimmed)
                if any(term in lowered_turn for term in self._keywords(treasure_text)):
                    treasure_log = state.setdefault("treasure_log", [])
                    candidate = self._extract_named_fragment(treasure_text)
                    if candidate and candidate not in treasure_log:
                        treasure_log.append(candidate)
                    inventory = state.setdefault("inventory", [])
                    if candidate and candidate not in inventory and any(term in lowered_turn for term in ["take", "grab", "recover", "claim", "search"]):
                        inventory.append(candidate)

    def _update_record_state(self, campaign_slug: str, state: dict, user_message: str, response: str) -> None:
        lowered_turn = f"{user_message} {response}".lower()
        faction_states = state.setdefault("faction_states", {})
        for record in self.repository.list_records(campaign_slug, "factions"):
            title = record.get("title", "")
            if title and title.lower() in lowered_turn:
                faction_states[title] = {"attitude": "active in current situation", "last_turn": response[:120]}
                self._append_inferred_fact(state, f"Faction state likely shifted: {title}.")

        for record in self.repository.list_records(campaign_slug, "locations"):
            title = record.get("title", "")
            if title and title.lower() in lowered_turn:
                state["current_location"] = title
                state.setdefault("discovered_locations", [])
                if title not in state["discovered_locations"]:
                    state["discovered_locations"].append(title)
                self._append_inferred_fact(state, f"Current location likely matches known record: {title}.")

        quest_threads = state.setdefault("quest_threads", [])
        if any(term in lowered_turn for term in ["quest", "job", "contract", "mission", "goal", "relic"]):
            quest_threads.append(user_message[:180])
            self._append_inferred_fact(state, "A quest-like objective remains active.")
        state["quest_threads"] = list(dict.fromkeys(quest_threads))[-12:]

    def _enforce_module_secrecy(self, campaign_slug: str, module_slug: str | None, response: str) -> str:
        state = self.repository.load_campaign_state(campaign_slug)
        protected_fragments: set[str] = set()
        discovered = {str(item).lower() for item in state.get("discovered_facts", []) if str(item).strip()}
        for hidden_fact in state.get("hidden_gm_facts", []):
            candidate = str(hidden_fact).strip()
            if len(candidate) < 12:
                continue
            lowered = candidate.lower()
            if any(lowered in fact or fact in lowered for fact in discovered):
                continue
            protected_fragments.add(candidate)

        active_module = module_slug or state.get("active_module")
        if active_module:
            hidden_chunks = self.repository.load_module_chunks_by_visibility(active_module, visibility="hidden")
            revealed = {fact.lower() for fact in self.repository.get_revealed_module_facts(campaign_slug, active_module)}
            for chunk in hidden_chunks:
                text = str(chunk.get("text", "")).strip()
                if not text:
                    continue
                for fragment in re.split(r"(?<=[.!?])\s+", text):
                    candidate = fragment.strip()
                    if len(candidate) < 24 or len(candidate.split()) < 4:
                        continue
                    lowered = candidate.lower()
                    if any(lowered in fact or fact in lowered for fact in revealed):
                        continue
                    protected_fragments.add(candidate)

        if not protected_fragments:
            return response
        redacted = response
        redaction_count = 0
        for fragment in sorted(protected_fragments, key=len, reverse=True):
            pattern = re.compile(re.escape(fragment), flags=re.IGNORECASE)
            redacted, count = pattern.subn("[hidden detail withheld]", redacted)
            redaction_count += count
        if redaction_count > 0 and "hidden detail withheld" not in response.lower():
            redacted += "\n\n[Some module details remain hidden until discovered in play.]"
        return redacted

    def _apply_house_ruling_labels(self, campaign_slug: str, response: str) -> str:
        active_rules = self.repository.read_active_rules(campaign_slug)
        lowered_response = response.lower()
        if "[interpretation]" in active_rules and "house interpretation" not in lowered_response:
            return "HOUSE INTERPRETATION: This ruling uses table interpretation where explicit rules are unclear.\n\n" + response
        if "[override]" in active_rules and "house override" not in lowered_response:
            return "HOUSE OVERRIDE: A defined house-rule override applies to this ruling.\n\n" + response
        return response

    def _llm_post_turn_planner(self, campaign_slug: str, state: dict, user_message: str, response: str) -> dict:
        provider_name = self.settings.provider.name.strip().lower()
        if provider_name == "offline" or self.provider_error:
            return {}
        module_slug = state.get("active_module")
        module_manifest = self.repository.get_module_manifest(module_slug) if module_slug else {}
        chronicle_tail = self.repository.read_chronicle(campaign_slug)[-2200:]
        prompt = (
            "You are the hidden GM state planner for a tabletop campaign assistant.\n"
            "Given the latest turn, update campaign state in a continuity-safe way.\n"
            "Return JSON only.\n"
            "Schema:\n"
            "{\n"
            '  "public_summary": string,\n'
            '  "session_summary": string,\n'
            '  "major_world_change": boolean,\n'
            '  "world_reactions": [string],\n'
            '  "unresolved_threads": [string],\n'
            '  "quest_threads": [string],\n'
            '  "npc_state_updates": [{"name": string, "status": string}],\n'
            '  "location_state_updates": [{"name": string, "status": string}],\n'
            '  "faction_state_updates": [{"name": string, "status": string}],\n'
            '  "discovered_facts": [string],\n'
            '  "inferred_facts": [string],\n'
            '  "hidden_gm_facts": [string],\n'
            '  "secret_plans": [string],\n'
            '  "time_advance": {"watch_steps": number, "days": number},\n'
            '  "current_location": string,\n'
            '  "current_scene": string\n'
            "}\n"
            "Rules:\n"
            "- Keep player-facing and hidden GM knowledge separated.\n"
            "- Do not expose hidden facts in public_summary.\n"
            "- Keep every list concise (max 6 items).\n"
            "- Preserve consequences and world reactivity.\n"
            "- Most turns should have major_world_change=false.\n"
            "- Set major_world_change=true only when player action plausibly triggers broad external shifts.\n"
            "- suggested_trails are open leads and options, not scripted rails.\n\n"
            f"# Current Campaign State\n{json.dumps(state, ensure_ascii=True)[:9000]}\n\n"
            f"# Active Module Manifest\n{json.dumps(module_manifest, ensure_ascii=True)[:4500]}\n\n"
            f"# Recent Chronicle\n{chronicle_tail or 'No chronicle.'}\n\n"
            f"# Latest Player Message\n{user_message}\n\n"
            f"# Latest GM Response\n{response}"
        )
        try:
            raw = self.provider.complete(prompt)
        except Exception as exc:  # pragma: no cover - provider runtime failure
            self.provider_error = str(exc)
            return {}
        return self._extract_json(raw)

    def _apply_planner_updates(self, state: dict, planner: dict, user_message: str, response: str) -> None:
        if not planner:
            return
        turn_count = int(state.get("turn_count", 0))
        last_major = int(state.get("last_major_update_turn", 0))
        interval = max(1, int(getattr(self.settings, "story_update_interval_turns", 4)))
        major_requested = bool(planner.get("major_world_change", False))
        major_allowed = major_requested and (turn_count - last_major >= interval)
        public_summary = str(planner.get("public_summary", "")).strip()
        if public_summary:
            event_summaries = state.setdefault("event_summaries", [])
            event_summaries.append(public_summary)
            state["event_summaries"] = event_summaries[-24:]

        state["unresolved_threads"] = self._merge_unique(
            state.setdefault("unresolved_threads", []),
            self._coerce_list(planner.get("unresolved_threads"), [])[:1],
            limit=16,
        )
        state["quest_threads"] = self._merge_unique(
            state.setdefault("quest_threads", []),
            self._coerce_list(planner.get("quest_threads"), [])[:1],
            limit=16,
        )
        state["suggested_trails"] = self._merge_unique(
            state.setdefault("suggested_trails", []),
            self._coerce_list(planner.get("suggested_trails"), [])[:1],
            limit=24,
        )
        state["discovered_facts"] = self._merge_unique(
            state.setdefault("discovered_facts", []),
            self._coerce_list(planner.get("discovered_facts"), [])[:1],
            limit=32,
        )
        state["inferred_facts"] = self._merge_unique(
            state.setdefault("inferred_facts", []),
            self._coerce_list(planner.get("inferred_facts"), [])[:1],
            limit=32,
        )

        if major_allowed:
            hidden_facts = state.setdefault("hidden_gm_facts", [])
            major_hidden = self._coerce_list(planner.get("hidden_gm_facts"), [])[:1]
            world_reactions = [f"World reaction: {item}" for item in self._coerce_list(planner.get("world_reactions"), [])[:1]]
            secret_plans = [f"Secret plan: {item}" for item in self._coerce_list(planner.get("secret_plans"), [])[:1]]
            state["hidden_gm_facts"] = self._merge_unique(hidden_facts, major_hidden + world_reactions + secret_plans, limit=48)
            state["last_major_update_turn"] = turn_count

        context_text = f"{user_message} {response}".lower()
        self._apply_named_status_updates(state, "npc_states", planner.get("npc_state_updates"), response, context_text, major_allowed)
        self._apply_named_status_updates(state, "location_states", planner.get("location_state_updates"), response, context_text, major_allowed)
        self._apply_named_status_updates(state, "faction_states", planner.get("faction_state_updates"), response, context_text, major_allowed)

        location = str(planner.get("current_location", "")).strip()
        if location and (major_allowed or location.lower() in context_text):
            state["current_location"] = location
        scene = str(planner.get("current_scene", "")).strip()
        if scene:
            state["current_scene"] = scene[:140]

        time_advance = planner.get("time_advance", {})
        if isinstance(time_advance, dict):
            watch_steps = max(0, int(time_advance.get("watch_steps", 0))) if str(time_advance.get("watch_steps", "")).strip() else 0
            days = max(0, int(time_advance.get("days", 0))) if str(time_advance.get("days", "")).strip() else 0
            bonus_steps = min(8, watch_steps + (days * len(self.WATCHES)))
            for _ in range(bonus_steps):
                self._advance_time(state)

    def _apply_named_status_updates(
        self,
        state: dict,
        target_key: str,
        updates_raw: object,
        response: str,
        context_text: str,
        major_allowed: bool,
    ) -> None:
        if not isinstance(updates_raw, list):
            return
        target = state.setdefault(target_key, {})
        for item in updates_raw:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name", "")).strip()
            status = str(item.get("status", "")).strip()
            if not name or not status:
                continue
            if not major_allowed and name.lower() not in context_text and name not in target:
                continue
            target[name] = {"status": status[:220], "last_turn": response[:120]}

    def _build_session_summary(self, state: dict, user_message: str, response: str, planner: dict) -> str:
        planner_summary = str(planner.get("session_summary", "")).strip() if planner else ""
        public_summary = str(planner.get("public_summary", "")).strip() if planner else ""
        summary_lines = [
            f"Player action: {user_message[:220]}",
            "",
            f"GM result: {response[:320]}",
            "",
        ]
        if planner_summary:
            summary_lines.extend(["Planner summary:", planner_summary[:500], ""])
        if public_summary:
            summary_lines.extend(["Event summary:", public_summary[:500], ""])
        summary_lines.extend(
            [
                f"Current scene: {state.get('current_scene') or 'none'}",
                f"Location: {state.get('current_location') or 'unknown'}",
                f"Time: day {state.get('timekeeping', {}).get('current_day', 1)}, "
                f"{state.get('timekeeping', {}).get('current_watch', 'Morning')}",
                f"Suggested trail: {(state.get('suggested_trails') or ['none'])[0]}",
            ]
        )
        return "\n".join(summary_lines)

    def _append_inferred_fact(self, state: dict, fact: str) -> None:
        candidate = fact.strip()
        if not candidate:
            return
        inferred = state.setdefault("inferred_facts", [])
        if candidate not in inferred:
            inferred.append(candidate)
        state["inferred_facts"] = inferred[-20:]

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

    def _coerce_list(self, value: object, fallback: list[str]) -> list[str]:
        if not isinstance(value, list):
            return list(fallback)
        output = [str(item).strip() for item in value if str(item).strip()]
        return output or list(fallback)

    def _strip_code_fence(self, text: str) -> str:
        stripped = text.strip()
        if not stripped.startswith("```"):
            return stripped
        stripped = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", stripped)
        stripped = re.sub(r"\s*```$", "", stripped)
        return stripped.strip()

    def _extract_json(self, text: str) -> dict:
        if not text:
            return {}
        payload = self._strip_code_fence(text)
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

    def _to_fact_line(self, text: str) -> str:
        stripped = text.strip()
        if not stripped:
            return ""
        first = re.split(r"[.!?]\s+", stripped, maxsplit=1)[0].strip()
        return first[:220]

    def _extract_named_fragment(self, text: str) -> str:
        match = re.search(r"(?:the|a|an)\s+([a-zA-Z][a-zA-Z' -]{2,60})", text)
        if match:
            candidate = match.group(1).strip(" .,;:")
            words = [word for word in candidate.split() if word.lower() not in {"and", "who", "that", "with"}]
            return " ".join(words[:4]).title()
        tokens = re.findall(r"[a-zA-Z][a-zA-Z'-]+", text)
        return " ".join(tokens[:4]).title() if tokens else ""

    def _keywords(self, text: str) -> list[str]:
        tokens = [token.lower() for token in re.findall(r"[a-zA-Z][a-zA-Z'-]+", text)]
        return [token for token in tokens if token not in {"the", "and", "who", "that", "with", "important", "hidden", "information"}][:5]
