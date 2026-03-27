from pathlib import Path

from app.core.config import AppSettings, ProviderSettings
from app.gm.authoring import AuthoringService
from app.storage.repository import Repository


def test_authoring_service_ai_character_and_record_refinement(tmp_path: Path, monkeypatch) -> None:
    class FakeProvider:
        def complete(self, prompt: str) -> str:
            if "Normalize this house rule and classify precedence." in prompt:
                return (
                    '{"title":"Critical Fumbles","text":"Natural 1 causes a setback.","'
                    '"rationale":"Adds risk under pressure.","precedence":"interpretation"}'
                )
            if "Refine this campaign record for storage and retrieval." in prompt:
                return '{"title":"South Gate","body":"Checkpoint with rotating watch shifts.","tags":["city","security"],"hidden":false}'
            return (
                '{"name":"Ari","role":"Scout","concept":"street courier","ancestry":"human","background":"runner",'
                '"drive":"pay off debt","flaw":"impulsive","bonds":["Dockside Mentor"],'
                '"notes":"Fast reconnaissance specialist.","stats":{"agility":"3","wits":"2"},'
                '"system_fields":{"origin":"Low Quarter"}}'
            )

    monkeypatch.setattr("app.gm.authoring.create_provider", lambda _: FakeProvider())
    repository = Repository(tmp_path / "data")
    campaign = repository.create_campaign("Neon Harbor")
    settings = AppSettings(
        data_dir=tmp_path / "data",
        provider=ProviderSettings(name="codex", model="gpt-5"),
        retrieval_max_chunks=6,
    )
    service = AuthoringService(Path.cwd(), settings, repository)

    character, char_mode = service.draft_character(
        campaign.slug,
        "generic",
        {
            "name": "",
            "role": "",
            "concept": "street courier",
            "ancestry": "",
            "background": "",
            "drive": "",
            "flaw": "",
            "bonds": [],
            "notes": "",
            "stats": {},
            "system_fields": {},
        },
    )
    record, record_mode = service.refine_record(
        campaign.slug,
        record_type="locations",
        title="South Gate",
        body="Guard post",
        tags=[],
        hidden=False,
    )
    house_rule, house_mode = service.refine_house_rule(
        campaign.slug,
        title="Critical Fumbles",
        text="Nat 1 means trouble.",
        rationale="Add danger",
    )

    assert char_mode == "ai"
    assert character.name == "Ari"
    assert record_mode == "ai"
    assert "rotating watch shifts" in record.body
    assert house_mode == "ai"
    assert house_rule.precedence == "interpretation"


def test_authoring_service_fallback_when_ai_payload_invalid(tmp_path: Path, monkeypatch) -> None:
    class BadProvider:
        def complete(self, prompt: str) -> str:
            return "not-json"

    monkeypatch.setattr("app.gm.authoring.create_provider", lambda _: BadProvider())
    repository = Repository(tmp_path / "data")
    campaign = repository.create_campaign("Fallback Harbor")
    settings = AppSettings(
        data_dir=tmp_path / "data",
        provider=ProviderSettings(name="codex", model="gpt-5"),
        retrieval_max_chunks=6,
    )
    service = AuthoringService(Path.cwd(), settings, repository)

    character, mode = service.draft_character(
        campaign.slug,
        "generic",
        {
            "name": "",
            "role": "",
            "concept": "arcane scholar",
            "ancestry": "",
            "background": "",
            "drive": "",
            "flaw": "",
            "bonds": [],
            "notes": "",
            "stats": {},
            "system_fields": {},
        },
    )

    assert mode == "fallback"
    assert character.role
