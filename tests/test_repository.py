from pathlib import Path

from app.core.models import CampaignRecord, Character, HouseRule
from app.storage.repository import Repository


def test_campaign_and_character_persistence(tmp_path: Path) -> None:
    repository = Repository(tmp_path)
    campaign = repository.create_campaign("Iron Road")
    repository.save_character(campaign.slug, Character(name="Test", role="Scout"))

    campaigns = repository.list_campaigns()
    characters = repository.list_characters(campaign.slug)

    assert campaigns[0].slug == "iron-road"
    assert characters[0]["name"] == "Test"


def test_house_rules_and_records_persist(tmp_path: Path) -> None:
    repository = Repository(tmp_path)
    campaign = repository.create_campaign("Ash Coast")
    repository.save_house_rule(campaign.slug, HouseRule(title="Grit", text="Failed travel rolls cost 1 grit."))
    repository.save_record(
        campaign.slug,
        CampaignRecord(
            title="Black Ferry",
            body="A smuggler dock hidden by reed screens.",
            record_type="locations",
            tags=["dock", "smugglers"],
        ),
    )
    merged = repository.rebuild_active_rules(campaign.slug)

    assert "Failed travel rolls cost 1 grit." in merged
    assert repository.list_house_rules(campaign.slug)[0]["title"] == "Grit"
    assert repository.list_records(campaign.slug, "locations")[0]["title"] == "Black Ferry"


def test_world_notes_and_session_summaries_persist(tmp_path: Path) -> None:
    repository = Repository(tmp_path)
    campaign = repository.create_campaign("Ivory Reach")
    repository.save_world_overview(campaign.slug, "# Ivory Reach\n\nStormbreak cliffs and ruined signal towers.")
    repository.save_campaign_notes(campaign.slug, "# Notes\n\nThe lantern guild is compromised.")
    repository.append_session_summary(campaign.slug, "The party reached the tower and marked a new approach.")

    assert "Stormbreak cliffs" in repository.read_world_overview(campaign.slug)
    assert "lantern guild" in repository.read_campaign_notes(campaign.slug).lower()
    assert "marked a new approach" in repository.read_session_summaries(campaign.slug)


def test_module_reveals_persist(tmp_path: Path) -> None:
    repository = Repository(tmp_path)
    campaign = repository.create_campaign("Marsh Bell")
    repository.reveal_module_fact(campaign.slug, "sample-module", "The brass orrery reacts to moonlight.")

    assert "The brass orrery reacts to moonlight." in repository.get_revealed_module_facts(campaign.slug, "sample-module")


def test_house_rule_updates_persist(tmp_path: Path) -> None:
    repository = Repository(tmp_path)
    campaign = repository.create_campaign("Harbor Night")
    repository.save_house_rule(campaign.slug, HouseRule(title="Lanterns", text="Lanterns burn for 3 watches."))
    house_rule = repository.list_house_rules(campaign.slug)[0]
    repository.update_house_rule(
        campaign.slug,
        HouseRule(
            id=house_rule["id"],
            title="Lanterns",
            text="Lanterns burn for 2 watches in storms.",
            rationale="Wet wind shortens the burn.",
            created_at=house_rule["created_at"],
        ),
    )

    updated = repository.get_house_rule(campaign.slug, house_rule["id"])
    assert updated is not None
    assert updated["text"] == "Lanterns burn for 2 watches in storms."


def test_house_rule_conflicts_and_delete(tmp_path: Path) -> None:
    repository = Repository(tmp_path)
    campaign = repository.create_campaign("Conflict Coast")
    repository.save_house_rule(campaign.slug, HouseRule(title="Light", text="Torches burn for 3 turns."))
    repository.save_house_rule(campaign.slug, HouseRule(title="Light", text="Instead, torches burn for 1 turn."))
    repository.rebuild_active_rules(campaign.slug)

    conflicts = repository.load_house_rule_conflicts(campaign.slug)
    assert conflicts

    house_rule_id = repository.list_house_rules(campaign.slug)[0]["id"]
    repository.delete_house_rule(campaign.slug, house_rule_id)
    assert repository.get_house_rule(campaign.slug, house_rule_id) is None


def test_rulebook_and_module_selection_state_persist(tmp_path: Path) -> None:
    repository = Repository(tmp_path)
    campaign = repository.create_campaign("Selector Bay")
    repository.save_rulebook_artifacts("alpha", "raw", "summary", [])
    repository.attach_rulebook(campaign.slug, "alpha")

    assert repository.get_active_rulebooks(campaign.slug) == ["alpha"]

    repository.detach_rulebook(campaign.slug, "alpha")
    assert repository.get_active_rulebooks(campaign.slug) == []

    repository.set_active_module(campaign.slug, "watchtower-depths")
    assert repository.load_campaign_state(campaign.slug)["active_module"] == "watchtower-depths"

    repository.clear_active_module(campaign.slug)
    assert repository.load_campaign_state(campaign.slug)["active_module"] == ""


def test_active_rules_include_rulebook_index_sections(tmp_path: Path) -> None:
    repository = Repository(tmp_path)
    campaign = repository.create_campaign("Index Coast")
    repository.save_rulebook_artifacts(
        "alpha",
        "raw",
        "# Structured Rules Summary: alpha\n\n## Key Points\n- sample\n",
        [],
        rules_index={
            "classes_or_jobs": ["Arcanist", "Weaponmaster"],
            "species_or_ancestries": ["Human", "Quither"],
        },
    )
    repository.attach_rulebook(campaign.slug, "alpha")

    merged = repository.rebuild_active_rules(campaign.slug)

    assert "## Canonical Classes Or Jobs" in merged
    assert "- Arcanist" in merged
    assert "## Canonical Species Or Ancestries" in merged
