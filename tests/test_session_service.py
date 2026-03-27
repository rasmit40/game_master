from pathlib import Path

from app.core.config import AppSettings, ProviderSettings
from app.core.models import HouseRule
from app.gm.session import SessionService
from app.ingest.service import IngestService
from app.storage.repository import Repository


def test_session_service_auto_reveals_hidden_module_fact(tmp_path: Path) -> None:
    repository = Repository(tmp_path)
    campaign = repository.create_campaign("Observatory")
    ingest = IngestService(repository)
    ingest.ingest_module(Path("data/modules/sample_module.txt"), campaign.slug)
    settings = AppSettings(data_dir=tmp_path, provider=ProviderSettings(name="offline", model="local-fallback"), retrieval_max_chunks=4)
    service = SessionService(Path.cwd(), settings, repository)

    service.run_turn(campaign.slug, "I inspect the relic and study the lantern light closely.", module_slug="sample-module")

    facts = repository.get_revealed_module_facts(campaign.slug, "sample-module")
    assert facts


def test_session_service_updates_quest_and_treasure_state(tmp_path: Path) -> None:
    repository = Repository(tmp_path)
    campaign = repository.create_campaign("Observatory")
    ingest = IngestService(repository)
    ingest.ingest_module(Path("data/modules/sample_module.txt"), campaign.slug)
    settings = AppSettings(data_dir=tmp_path, provider=ProviderSettings(name="offline", model="local-fallback"), retrieval_max_chunks=4)
    service = SessionService(Path.cwd(), settings, repository)

    service.run_turn(campaign.slug, "I search the star chamber for the relic and any hidden journal.", module_slug="sample-module")

    state = repository.load_campaign_state(campaign.slug)
    assert state["quest_threads"]
    assert state["treasure_log"]


def test_session_service_tracks_inferred_facts_and_house_labels(tmp_path: Path) -> None:
    repository = Repository(tmp_path)
    campaign = repository.create_campaign("Interpretation Bay")
    repository.save_house_rule(
        campaign.slug,
        HouseRule(title="Torch Timing", text="Torches burn for 2 watches in this campaign.", precedence="interpretation"),
    )
    repository.rebuild_active_rules(campaign.slug)
    settings = AppSettings(data_dir=tmp_path, provider=ProviderSettings(name="offline", model="local-fallback"), retrieval_max_chunks=4)
    service = SessionService(Path.cwd(), settings, repository)

    response, _ = service.run_turn(campaign.slug, "We travel to the flooded gallery and investigate the area.")

    state = repository.load_campaign_state(campaign.slug)
    assert "HOUSE INTERPRETATION" in response
    assert state["inferred_facts"]


def test_session_service_redacts_hidden_gm_facts_from_player_output(tmp_path: Path) -> None:
    repository = Repository(tmp_path)
    campaign = repository.create_campaign("Hidden Ledger")
    state = repository.load_campaign_state(campaign.slug)
    state["hidden_gm_facts"] = ["The magistrate secretly funds the river raiders."]
    repository.save_campaign_state(campaign.slug, state)
    settings = AppSettings(data_dir=tmp_path, provider=ProviderSettings(name="offline", model="local-fallback"), retrieval_max_chunks=4)
    service = SessionService(Path.cwd(), settings, repository)

    filtered = service._enforce_module_secrecy(
        campaign.slug,
        module_slug=None,
        response="Rumor: The magistrate secretly funds the river raiders.",
    )

    assert "[hidden detail withheld]" in filtered


def test_session_service_ai_planner_updates_reactive_and_hidden_state(tmp_path: Path, monkeypatch) -> None:
    class FakeProvider:
        def complete(self, prompt: str) -> str:
            if "hidden GM state planner" in prompt:
                return """{
  "public_summary": "The city guard escalates checkpoints after suspicious movement.",
  "session_summary": "The party gathered intel but triggered a visible response from authorities.",
  "major_world_change": true,
  "world_reactions": ["Harbor inspections increase through the next watch."],
  "unresolved_threads": ["Who tipped off the guard captain?"],
  "quest_threads": ["Find the leak in the smuggler route."],
  "npc_state_updates": [{"name":"Captain Voss","status":"Alert and suspicious"}],
  "discovered_facts": ["Checkpoint patrols now include hounds."],
  "inferred_facts": ["The harbor network is compromised."],
  "hidden_gm_facts": ["The magistrate ordered covert surveillance."],
  "secret_plans": ["A decoy shipment will be staged to draw out the party."],
  "time_advance": {"watch_steps": 1, "days": 0},
  "current_location": "Harbor District",
  "current_scene": "Checkpoints tighten around the wharf."
}"""
            return "You move through the harbor and gather partial intelligence."

    monkeypatch.setattr("app.gm.session.create_provider", lambda _: FakeProvider())
    repository = Repository(tmp_path)
    campaign = repository.create_campaign("Reactive Harbor")
    settings = AppSettings(
        data_dir=tmp_path,
        provider=ProviderSettings(name="codex", model="gpt-5"),
        retrieval_max_chunks=4,
        story_update_interval_turns=1,
    )
    service = SessionService(Path.cwd(), settings, repository)

    service.run_turn(campaign.slug, "I scout the harbor checkpoints and listen for rumors.")

    state = repository.load_campaign_state(campaign.slug)
    assert state["event_summaries"]
    assert state["current_location"] == "Harbor District"
    assert any("Secret plan:" in item for item in state["hidden_gm_facts"])
    assert "Captain Voss" in state.get("npc_states", {})
    summaries = repository.read_session_summaries(campaign.slug)
    assert "Planner summary:" in summaries


def test_session_service_major_changes_are_gated_by_interval(tmp_path: Path, monkeypatch) -> None:
    class FakeProvider:
        def complete(self, prompt: str) -> str:
            if "hidden GM state planner" in prompt:
                return """{
  "public_summary": "A district-level alarm response begins.",
  "major_world_change": true,
  "world_reactions": ["District curfew is announced."],
  "hidden_gm_facts": ["The curfew is staged to flush out informants."],
  "secret_plans": ["Authorities seed false rumors to trap couriers."]
}"""
            return "You gather intel without open confrontation."

    monkeypatch.setattr("app.gm.session.create_provider", lambda _: FakeProvider())
    repository = Repository(tmp_path)
    campaign = repository.create_campaign("Cadence Harbor")
    settings = AppSettings(
        data_dir=tmp_path,
        provider=ProviderSettings(name="codex", model="gpt-5"),
        retrieval_max_chunks=4,
        story_update_interval_turns=5,
    )
    service = SessionService(Path.cwd(), settings, repository)

    service.run_turn(campaign.slug, "I observe the checkpoint changes quietly.")

    state = repository.load_campaign_state(campaign.slug)
    assert state["event_summaries"]
    assert not any("World reaction:" in item for item in state["hidden_gm_facts"])
    assert state.get("last_major_update_turn", 0) == 0
