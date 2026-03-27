from app.ingest.pipeline import extract_module_manifest, split_module_visibility


def test_extract_module_manifest_captures_locations_and_secrets() -> None:
    text = (
        "Room A1: The ruined observatory contains the flooded gallery and the sealed cellar.\n\n"
        "Encounter: A clockwork sentinel attacks when the door is forced.\n\n"
        "Important NPCs include Vey the smuggler captain.\n\n"
        "Hidden information: the relic distorts lantern light."
    )

    public_text, hidden_text = split_module_visibility(text)
    manifest = extract_module_manifest(text, "Observatory")

    assert "Hidden information: the relic distorts lantern light." in hidden_text
    assert any("observatory" in item.lower() or "gallery" in item.lower() for item in manifest["locations"])
    assert manifest["secrets"]
    assert manifest["encounters"]
    assert any("a1" in key.lower() for key in manifest["room_keys"])
