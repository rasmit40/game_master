from __future__ import annotations

from typing import Any

from app.core.models import Character
from app.core.system_profiles import get_system_profile


def recommend_role(concept: str, system_name: str = "generic") -> str:
    profile = get_system_profile(system_name)
    lowered = concept.lower()
    keyword_map: dict[str, str] = profile.get("role_keywords", {})
    for role, raw_terms in keyword_map.items():
        terms = [item.strip() for item in str(raw_terms).split(",") if item.strip()]
        if any(term in lowered for term in terms):
            return role.title()
    default_role = str(profile.get("default_role", "adventurer"))
    return default_role.title()


def build_guided_character(
    name: str,
    role: str,
    concept: str,
    ancestry: str,
    background: str,
    drive: str,
    flaw: str,
    bonds: list[str],
    notes: str,
    stats: dict[str, str],
    system_fields: dict[str, str],
    system_name: str = "generic",
) -> Character:
    profile = get_system_profile(system_name)
    resolved_role = role.strip() or recommend_role(concept, system_name=system_name)
    template = _template_for_role(profile, resolved_role)
    resolved_stats: dict[str, str | int] = dict(template)
    resolved_stats.update({key: value for key, value in stats.items() if value != ""})

    summary_lines = [f"System: {system_name}"]
    if concept:
        summary_lines.append(f"Concept: {concept}")
    if drive:
        summary_lines.append(f"Drive: {drive}")
    if flaw:
        summary_lines.append(f"Flaw: {flaw}")
    if bonds:
        summary_lines.append(f"Bonds: {', '.join(bonds)}")
    if notes:
        summary_lines.append(notes)

    for field_name in suggested_system_fields(system_name):
        system_fields.setdefault(field_name, "")

    return Character(
        name=name.strip() or "Unnamed Hero",
        role=resolved_role,
        concept=concept.strip(),
        ancestry=ancestry.strip(),
        background=background.strip(),
        drive=drive.strip(),
        flaw=flaw.strip(),
        bonds=bonds,
        notes="\n".join(summary_lines).strip() or notes.strip(),
        stats=resolved_stats,
        system_fields=system_fields,
    )


def suggested_system_fields(system_name: str) -> list[str]:
    profile = get_system_profile(system_name)
    raw = profile.get("suggested_system_fields", "")
    return [item.strip() for item in str(raw).split(",") if item.strip()]


def system_role_names(system_name: str) -> list[str]:
    profile = get_system_profile(system_name)
    templates = profile.get("role_templates", {})
    return [role.title() for role in templates.keys()]


def _template_for_role(profile: dict[str, Any], role: str) -> dict[str, Any]:
    templates: dict[str, Any] = profile.get("role_templates", {})
    lowered = role.lower()
    if lowered in templates:
        return dict(templates[lowered])
    default_role = str(profile.get("default_role", "adventurer")).lower()
    return dict(templates.get(default_role, {}))
