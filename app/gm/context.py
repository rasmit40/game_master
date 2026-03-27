from __future__ import annotations

import json
from pathlib import Path

from app.gm.constitution import load_constitution
from app.core.system_profiles import load_system_pack
from app.retrieval.index import (
    TASK_CHARACTER_CREATION,
    TASK_MODULE_RUNNING,
    TASK_RULES_QUESTION,
    TASK_SESSION_PLAY,
    TASK_WORLDBUILDING,
    chunk_text,
    detect_task,
    retrieve,
)
from app.storage.files import read_text
from app.storage.repository import Repository


def assemble_context(
    root: Path,
    repository: Repository,
    campaign_slug: str,
    user_message: str,
    max_chunks: int,
    module_slug: str | None = None,
    include_hidden_module_knowledge: bool = False,
) -> tuple[str, list[str]]:
    campaign_path = repository.campaign_path(campaign_slug)
    campaign = repository.get_campaign(campaign_slug)
    system_name = campaign.system if campaign else "generic"
    task = detect_task(user_message)
    system_pack = load_system_pack(system_name)
    state = repository.load_campaign_state(campaign_slug)
    selected_rulebooks = repository.get_active_rulebooks(campaign_slug)
    state.setdefault("inferred_facts", [])
    state.setdefault("campaign_blueprint", {})
    state.setdefault("suggested_trails", [])
    state.setdefault("event_summaries", [])
    active_rules = repository.read_active_rules(campaign_slug) or repository.rebuild_active_rules(campaign_slug)
    house_rule_conflicts = repository.load_house_rule_conflicts(campaign_slug)
    chronicle = repository.read_chronicle(campaign_slug)
    world_overview = repository.read_world_overview(campaign_slug)
    campaign_notes = repository.read_campaign_notes(campaign_slug)
    campaign_plot = repository.read_campaign_plot(campaign_slug)
    active_module_slug = module_slug or state.get("active_module") or None
    revealed_module_facts = repository.get_revealed_module_facts(campaign_slug, active_module_slug) if active_module_slug else []

    source_chunks = {
        "active_rules": repository.load_active_rule_chunks(campaign_slug),
        "global_rules": repository.load_rule_chunks(),
        "module_public": repository.load_module_chunks_by_visibility(active_module_slug, visibility="public"),
        "lore": _load_campaign_markdown_chunks(campaign_path, ["lore", "locations", "factions", "npcs"]),
        "characters": _load_campaign_markdown_chunks(campaign_path, ["characters"]),
        "chronicle": _build_chronicle_chunks(chronicle, campaign_slug),
    }
    plan = _task_retrieval_plan(task, max_chunks)
    selected_by_source: dict[str, list[dict]] = {}
    retrieved: list[dict] = []
    for source_name, limit in plan:
        matches = retrieve(user_message, source_chunks.get(source_name, []), limit=limit)
        selected_by_source[source_name] = matches
        retrieved.extend(matches)

    deduped = _dedupe_chunks(retrieved)
    top_chunks = deduped[:max_chunks]
    labels = [f"{chunk.get('source_type', 'unknown')}:{chunk.get('title', 'untitled')}" for chunk in top_chunks]

    raw_rule_chunks: list[dict] = []
    raw_rule_labels: list[str] = []
    if task in {TASK_RULES_QUESTION, TASK_CHARACTER_CREATION, TASK_MODULE_RUNNING, TASK_SESSION_PLAY} and selected_rulebooks:
        raw_source_chunks: list[dict] = []
        for rulebook_slug in selected_rulebooks:
            raw_source_chunks.extend(repository.load_ruleset_raw_chunks(rulebook_slug))
        raw_rule_chunks = retrieve(user_message, raw_source_chunks, limit=max(1, max_chunks // 2))
        raw_rule_labels = [f"{chunk.get('source_type', 'ruleset_raw')}:{chunk.get('title', 'untitled')}" for chunk in raw_rule_chunks]

    hidden_module_chunks: list[dict] = []
    hidden_labels: list[str] = []
    if include_hidden_module_knowledge:
        hidden_module_chunks = retrieve(
            user_message,
            repository.load_module_chunks_by_visibility(active_module_slug, visibility="hidden"),
            limit=max(1, max_chunks // 2),
        )
        hidden_labels = [f"{chunk.get('source_type', 'module_hidden')}:{chunk.get('title', 'untitled')}" for chunk in hidden_module_chunks]

    chronicle_hits = selected_by_source.get("chronicle", [])
    chronicle_context = "\n\n".join(hit.get("text", "") for hit in chronicle_hits[: max(1, max_chunks // 2)] if hit.get("text"))
    if not chronicle_context:
        chronicle_context = "No chronicle context retrieved."

    context = "\n\n".join(
        [
            load_constitution(root),
            "# Task Mode",
            task,
            "# Rules Authority",
            "1. Use the active rules summary and retrieved context first.\n"
            "2. If the answer is still unclear, consult the raw rulebook fallback below.\n"
            "3. If both are unclear, say so and give the most rules-consistent answer available.",
            "# Active Campaign",
            world_overview or "No world overview.",
            "# System Pack",
            f"System: {system_name}",
            system_pack.get("gm_guide", "") or "No system GM guide loaded.",
            system_pack.get("rules_notes", "") or "No system rules notes loaded.",
            "# Campaign Notes",
            campaign_notes or "No campaign notes.",
            "# Campaign Plot",
            campaign_plot or "No campaign plot.",
            "# Active Rules",
            active_rules or "No active rules.",
            "# House Rule Conflicts",
            "\n".join(f"- {item.get('title', 'rule')}: {item.get('message', '')}" for item in house_rule_conflicts)
            or "No detected house-rule conflicts.",
            "# Campaign State",
            str(state),
            "# Campaign Blueprint",
            json.dumps(state.get("campaign_blueprint", {}), ensure_ascii=True, indent=2) or "{}",
            "# Suggested Trails",
            "\n".join(f"- {item}" for item in state.get("suggested_trails", [])[-12:]) or "No suggested trails yet.",
            "# Event Summaries",
            "\n".join(f"- {item}" for item in state.get("event_summaries", [])[-8:]) or "No event summaries yet.",
            "# Known Facts",
            "\n".join(f"- {fact}" for fact in state.get("discovered_facts", [])[-8:]) or "No known facts recorded.",
            "# Inferred Facts",
            "\n".join(f"- {fact}" for fact in state.get("inferred_facts", [])[-8:]) or "No inferred facts recorded.",
            "# Hidden GM Facts",
            "\n".join(f"- {fact}" for fact in state.get("hidden_gm_facts", [])[-8:]) or "No hidden GM facts recorded.",
            "# Recent Chronicle",
            chronicle_context,
            "# Revealed Module Facts",
            "\n".join(f"- {fact}" for fact in revealed_module_facts) or "No revealed module facts.",
            "# Retrieved Context",
            "\n\n".join(f"## {label}\n{chunk.get('text', '')}" for label, chunk in zip(labels, top_chunks)),
            "# Raw Rulebook Fallback",
            (
                "\n\n".join(f"## {label}\n{chunk.get('text', '')}" for label, chunk in zip(raw_rule_labels, raw_rule_chunks))
                if raw_rule_chunks
                else "No raw rulebook fallback retrieved."
            ),
            "# Player Input",
            user_message,
        ]
    )
    if include_hidden_module_knowledge:
        hidden_block = (
            "\n\n# Hidden GM Module Knowledge\n"
            + (
                "\n\n".join(
                    f"## {label}\n{chunk.get('text', '')}"
                    for label, chunk in zip(hidden_labels, hidden_module_chunks)
                )
                or "No hidden module context retrieved."
            )
        )
        context += hidden_block
    return context, labels + raw_rule_labels + hidden_labels


def _task_retrieval_plan(task: str, max_chunks: int) -> list[tuple[str, int]]:
    half = max(1, max_chunks // 2)
    third = max(1, max_chunks // 3)
    if task == TASK_RULES_QUESTION:
        return [("active_rules", max_chunks), ("global_rules", half), ("module_public", third), ("chronicle", third)]
    if task == TASK_CHARACTER_CREATION:
        return [("characters", max_chunks), ("active_rules", half), ("global_rules", third), ("lore", third), ("chronicle", third)]
    if task == TASK_WORLDBUILDING:
        return [("lore", max_chunks), ("chronicle", half), ("module_public", third), ("active_rules", third), ("characters", third)]
    if task == TASK_MODULE_RUNNING:
        return [("module_public", max_chunks), ("chronicle", half), ("lore", half), ("active_rules", third)]
    if task == TASK_SESSION_PLAY:
        return [("chronicle", half), ("module_public", half), ("lore", half), ("active_rules", third), ("characters", third)]
    return [("active_rules", half), ("lore", half), ("chronicle", half), ("module_public", third)]


def _load_campaign_markdown_chunks(campaign_path: Path, folders: list[str]) -> list[dict[str, str]]:
    chunks: list[dict[str, str]] = []
    for folder in folders:
        for path in (campaign_path / folder).glob("*.md"):
            chunks.append(
                {
                    "id": f"{folder}:{path.name}",
                    "source_type": folder,
                    "title": path.stem,
                    "text": read_text(path),
                }
            )
    return chunks


def _build_chronicle_chunks(chronicle: str, campaign_slug: str) -> list[dict[str, str | int]]:
    payload: list[dict[str, str | int]] = []
    for index, chunk in enumerate(chunk_text(chronicle, target_words=120)):
        payload.append(
            {
                "id": f"chronicle:{campaign_slug}:{index}",
                "source_type": "chronicle",
                "title": campaign_slug,
                "chunk_index": index,
                "text": chunk,
            }
        )
    return payload


def _dedupe_chunks(chunks: list[dict]) -> list[dict]:
    deduped: list[dict] = []
    seen: set[str] = set()
    for chunk in chunks:
        chunk_id = str(chunk.get("id", ""))
        if chunk_id and chunk_id not in seen:
            deduped.append(chunk)
            seen.add(chunk_id)
    return deduped
