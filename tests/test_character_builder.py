from app.core.character_builder import build_guided_character, recommend_role


def test_recommend_role_from_concept() -> None:
    assert recommend_role("a marsh scout and courier") == "Scout"


def test_build_guided_character_fills_template_stats() -> None:
    character = build_guided_character(
        name="Mira",
        role="",
        concept="Marsh scout and courier",
        ancestry="Human",
        background="Messenger",
        drive="Map the drowned roads",
        flaw="Too curious",
        bonds=["Seln", "Old Ferry"],
        notes="",
        stats={},
        system_fields={"gear": "lantern"},
    )

    assert character.role == "Scout"
    assert character.stats["agility"] == 2
    assert "Map the drowned roads" in character.notes


def test_build_guided_character_uses_system_profile() -> None:
    character = build_guided_character(
        name="Rook",
        role="",
        concept="Hardholder of a rusted fortress",
        ancestry="Human",
        background="Warlord",
        drive="Keep the hold together",
        flaw="Suspicious",
        bonds=[],
        notes="",
        stats={},
        system_fields={},
        system_name="pbta",
    )

    assert character.role == "Hardholder"
    assert "hard" in character.stats
