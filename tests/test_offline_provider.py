from app.llm.providers import OfflineProvider


def test_offline_provider_returns_impartial_structure() -> None:
    prompt = """# Active Rules
- A total of 7 to 9 is a mixed success with a cost.

# Campaign State
current scene: flooded gallery

# Revealed Module Facts
- Broken glass is hidden in the water.

# Player Input
I search the flooded gallery carefully for traps.
"""
    response = OfflineProvider().complete(prompt)

    assert "Adjudication:" in response
    assert "Risk or consequence" in response
    assert "Rules anchor" in response
