from pathlib import Path

import pytest

from app.core.config import AppSettings, ProviderSettings
from app.gm.world_builder import CampaignBuilderService
from app.storage.repository import Repository


def _attach_minimal_rulebook(repository: Repository, campaign_slug: str) -> None:
    repository.save_rulebook_artifacts(
        "generic-core",
        "# Generic Core",
        "# Rules\n\n## Classes\n- Vanguard\n\n## Species\n- Human\n",
        [
            {
                "id": "rulebook:generic-core:0",
                "source_type": "rulebook",
                "title": "generic-core",
                "text": "Classes Vanguard. Species Human.",
            }
        ],
    )
    repository.attach_rulebook(campaign_slug, "generic-core")
    repository.rebuild_active_rules(campaign_slug)


def test_campaign_builder_fallback_creates_foundation_records(tmp_path: Path) -> None:
    repository = Repository(tmp_path)
    campaign = repository.create_campaign("Builder Bay")
    _attach_minimal_rulebook(repository, campaign.slug)
    settings = AppSettings(
        data_dir=tmp_path,
        provider=ProviderSettings(name="offline", model="local-fallback"),
        retrieval_max_chunks=6,
    )
    builder = CampaignBuilderService(Path.cwd(), settings, repository)

    result = builder.generate_campaign_foundation(campaign.slug, brief="A coastal city after a magical blackout.")

    assert result["mode"] == "fallback"
    assert "Builder Bay" in repository.read_world_overview(campaign.slug)
    assert repository.list_records(campaign.slug, "lore")
    assert repository.list_records(campaign.slug, "locations")
    assert repository.list_records(campaign.slug, "factions")
    assert repository.list_records(campaign.slug, "npcs")
    state = repository.load_campaign_state(campaign.slug)
    assert state.get("campaign_blueprint")


def test_campaign_builder_uses_ai_payload_when_provider_available(tmp_path: Path, monkeypatch) -> None:
    class FakeProvider:
        def complete(self, prompt: str) -> str:
            return """{
  "world_overview_md": "# Neon Delta\\n\\nRival guilds contest the floodwalls.",
  "campaign_notes_md": "# Notes\\n\\n- Start at the flood market.",
  "lore": [{"title": "Floodwall Protocol", "body": "Emergency gates fail once per season.", "tags": ["infrastructure"], "hidden": false}],
  "locations": [{"title": "Flood Market", "body": "Night trading bazaar on raised platforms.", "tags": ["hub"], "hidden": false}],
  "factions": [{"title": "Silt Syndicate", "body": "Controls salvage licenses and patrol bribes.", "tags": ["power"], "hidden": false}],
  "npcs": [{"title": "Marshal Iven", "body": "Broker between city watch and smugglers.", "tags": ["npc"], "hidden": false}],
  "campaign_blueprint": {
    "premise": "A city of floodwalls and political sabotage.",
    "stable_facts": ["Floodwalls require seasonal maintenance."],
    "fronts": ["Guild corruption vs city watch oversight."],
    "secret_truths": ["A magistrate bankrolls sabotage through cutouts."],
    "long_threads": ["Expose the sponsor network without collapsing the district."]
  },
  "unresolved_threads": ["Who sabotaged the north gate alarms?"]
}"""

    monkeypatch.setattr("app.gm.world_builder.create_provider", lambda _: FakeProvider())
    repository = Repository(tmp_path)
    campaign = repository.create_campaign("Neon Delta")
    _attach_minimal_rulebook(repository, campaign.slug)
    settings = AppSettings(
        data_dir=tmp_path,
        provider=ProviderSettings(name="codex", model="gpt-5"),
        retrieval_max_chunks=6,
    )
    builder = CampaignBuilderService(Path.cwd(), settings, repository)

    result = builder.generate_campaign_foundation(campaign.slug, brief="Post-flood intrigue in a vertical city.")

    assert result["mode"] == "ai"
    assert "Rival guilds contest the floodwalls" in repository.read_world_overview(campaign.slug)
    assert any(record.get("title") == "Flood Market" for record in repository.list_records(campaign.slug, "locations"))
    state = repository.load_campaign_state(campaign.slug)
    assert state.get("campaign_blueprint", {}).get("premise")


def test_campaign_builder_require_ai_raises_when_provider_missing(tmp_path: Path) -> None:
    repository = Repository(tmp_path)
    campaign = repository.create_campaign("Strict Bay")
    _attach_minimal_rulebook(repository, campaign.slug)
    settings = AppSettings(
        data_dir=tmp_path,
        provider=ProviderSettings(name="offline", model="local-fallback"),
        retrieval_max_chunks=6,
    )
    builder = CampaignBuilderService(Path.cwd(), settings, repository)

    with pytest.raises(RuntimeError):
        builder.generate_campaign_foundation(
            campaign.slug,
            brief="A city where every guild keeps ledgers of forbidden debts.",
            require_ai=True,
        )


def test_campaign_builder_require_ai_raises_on_invalid_payload(tmp_path: Path, monkeypatch) -> None:
    class FakeProvider:
        def complete(self, prompt: str) -> str:
            return "this is not json"

    monkeypatch.setattr("app.gm.world_builder.create_provider", lambda _: FakeProvider())
    repository = Repository(tmp_path)
    campaign = repository.create_campaign("Strict Payload")
    _attach_minimal_rulebook(repository, campaign.slug)
    settings = AppSettings(
        data_dir=tmp_path,
        provider=ProviderSettings(name="codex", model="gpt-5"),
        retrieval_max_chunks=6,
    )
    builder = CampaignBuilderService(Path.cwd(), settings, repository)

    with pytest.raises(RuntimeError):
        builder.generate_campaign_foundation(
            campaign.slug,
            brief="A failed peace summit leaves armed factions in the streets.",
            require_ai=True,
        )


def test_interactive_worldbuild_requires_ai_provider(tmp_path: Path) -> None:
    repository = Repository(tmp_path)
    campaign = repository.create_campaign("Interactive Gate")
    _attach_minimal_rulebook(repository, campaign.slug)
    settings = AppSettings(
        data_dir=tmp_path,
        provider=ProviderSettings(name="offline", model="local-fallback"),
        retrieval_max_chunks=6,
    )
    builder = CampaignBuilderService(Path.cwd(), settings, repository)

    with pytest.raises(RuntimeError):
        builder.start_interactive_worldbuild(campaign.slug, seed_input="Dark fantasy city with storm cults.")


def test_interactive_worldbuild_round_trip_and_finalize(tmp_path: Path, monkeypatch) -> None:
    class FakeProvider:
        def __init__(self) -> None:
            self.interactive_turn = 0

        def complete(self, prompt: str) -> str:
            if "interactive campaign/world build interview" in prompt:
                if self.interactive_turn == 0:
                    self.interactive_turn += 1
                    return """{
  "assistant_message": "What tone and power level do you want for the opening arc?",
  "ready_to_build": false,
  "consolidated_brief": ""
}"""
                return """{
  "assistant_message": "Great, I have enough to build the world.",
  "ready_to_build": true,
  "consolidated_brief": "Neon-noir flood city campaign with mid-power heroes, rival guilds, and political sabotage."
}"""
            return """{
  "world_overview_md": "# Neon Delta\\n\\nA flood city where guild politics shape survival.",
  "campaign_notes_md": "# Notes\\n\\n- Open at the flood market.",
  "lore": [{"title": "Floodwall Protocol", "body": "Emergency gates fail once per season.", "tags": ["infrastructure"], "hidden": false}],
  "locations": [{"title": "Flood Market", "body": "Night bazaar on raised platforms.", "tags": ["hub"], "hidden": false}],
  "factions": [{"title": "Silt Syndicate", "body": "Controls salvage licenses.", "tags": ["power"], "hidden": false}],
  "npcs": [{"title": "Marshal Iven", "body": "Broker between watch and smugglers.", "tags": ["npc"], "hidden": false}],
  "campaign_blueprint": {
    "premise": "A city of floodwalls and sabotage.",
    "stable_facts": ["Floodwalls need seasonal maintenance."],
    "fronts": ["Guild corruption vs city oversight."],
    "secret_truths": ["A magistrate funds sabotage through cutouts."],
    "long_threads": ["Expose the sponsor network."]
  },
  "unresolved_threads": ["Who sabotaged the north gate alarms?"]
}"""

    monkeypatch.setattr("app.gm.world_builder.create_provider", lambda _: FakeProvider())
    repository = Repository(tmp_path)
    campaign = repository.create_campaign("Neon Delta")
    _attach_minimal_rulebook(repository, campaign.slug)
    settings = AppSettings(
        data_dir=tmp_path,
        provider=ProviderSettings(name="codex", model="gpt-5"),
        retrieval_max_chunks=6,
    )
    builder = CampaignBuilderService(Path.cwd(), settings, repository)

    start = builder.start_interactive_worldbuild(campaign.slug, seed_input="Vertical city after catastrophic floods.")
    assert start["ready_to_build"] is False
    assert "tone and power level" in start["assistant_message"]

    followup = builder.continue_interactive_worldbuild(campaign.slug, "Grounded noir tone, medium heroics, political stakes.")
    assert followup["ready_to_build"] is True
    assert followup["consolidated_brief"]

    finalized = builder.finalize_interactive_worldbuild(campaign.slug)
    assert finalized["mode"] == "ai"
    assert "Neon-noir flood city campaign" in finalized["consolidated_brief"]
    assert repository.list_records(campaign.slug, "locations")
    state = repository.load_campaign_state(campaign.slug)
    session = state.get("worldbuild_session", {})
    assert session.get("active") is False


def test_apply_campaign_directive_fallback_adds_hidden_surprises_and_redacts_info(tmp_path: Path) -> None:
    repository = Repository(tmp_path)
    campaign = repository.create_campaign("Directive Bay")
    _attach_minimal_rulebook(repository, campaign.slug)
    settings = AppSettings(
        data_dir=tmp_path,
        provider=ProviderSettings(name="offline", model="local-fallback"),
        retrieval_max_chunks=6,
    )
    builder = CampaignBuilderService(Path.cwd(), settings, repository)

    result = builder.apply_campaign_directive(
        campaign.slug,
        directive="Add a covert patron network and a rebel faction with conflicting agendas.",
        require_ai=False,
    )

    assert result["mode"] == "fallback"
    state = repository.load_campaign_state(campaign.slug)
    assert len(state.get("hidden_gm_facts", [])) >= builder.MINIMUM_HIDDEN_SURPRISES
    campaign_info = repository.read_campaign_info(campaign.slug).lower()
    assert "secret truths:" not in campaign_info
    assert "gm hidden layer" in campaign_info


def test_generate_character_kit_require_ai_fails_when_ai_payload_is_invalid(tmp_path: Path, monkeypatch) -> None:
    class FakeProvider:
        def complete(self, prompt: str) -> str:
            if "Extract canonical character options" in prompt:
                return '{"roles":[],"ancestries":[]}'
            return "not-json"

    monkeypatch.setattr("app.gm.world_builder.create_provider", lambda _: FakeProvider())
    repository = Repository(tmp_path)
    campaign = repository.create_campaign("Fallback Kit")
    _attach_minimal_rulebook(repository, campaign.slug)
    settings = AppSettings(
        data_dir=tmp_path,
        provider=ProviderSettings(name="codex", model="gpt-5"),
        retrieval_max_chunks=6,
    )
    builder = CampaignBuilderService(Path.cwd(), settings, repository)

    with pytest.raises(RuntimeError):
        builder.generate_character_kit(campaign.slug, brief="Rules-first class kit.", require_ai=True)
