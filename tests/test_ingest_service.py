import json
from pathlib import Path

from app.core.config import AppSettings, ProviderSettings
from app.ingest.service import IngestService
from app.storage.repository import Repository


def test_ingest_rulebook_directory_ingests_supported_files(tmp_path: Path, monkeypatch) -> None:
    class FakeProvider:
        def complete(self, prompt: str) -> str:
            if '"classes_or_jobs"' in prompt and "Return JSON only" in prompt:
                return json.dumps(
                    {
                        "classes_or_jobs": ["Sentinel", "Warden"],
                        "species_or_ancestries": ["Human", "Orc"],
                        "backgrounds": ["Scout"],
                        "key_stats": ["Might", "Wit"],
                    }
                )
            return (
                "# Structured Rules Summary: AI Rules\n\n"
                "## Key Points\n"
                "- AI-derived rule summary point.\n"
            )

    monkeypatch.setattr("app.ingest.service.create_provider", lambda _: FakeProvider())
    repository = Repository(tmp_path / "data")
    settings = AppSettings(
        data_dir=tmp_path / "data",
        provider=ProviderSettings(name="codex", model="gpt-5"),
        retrieval_max_chunks=6,
    )
    service = IngestService(repository, root=tmp_path, settings=settings)
    campaign = repository.create_campaign("Iron Road")
    source_dir = tmp_path / "rulebooks"
    source_dir.mkdir(parents=True, exist_ok=True)
    (source_dir / "alpha.txt").write_text("Combat uses 2d6.", encoding="utf-8")
    (source_dir / "beta.md").write_text("Travel consumes rations.", encoding="utf-8")
    (source_dir / "ignore.bin").write_text("binary", encoding="utf-8")

    results = service.ingest_rulebook_directory(source_dir, campaign_slug=campaign.slug)

    ingested = [item for item in results if item["status"] == "ingested"]
    skipped = [item for item in results if item["status"] == "skipped"]
    assert len(ingested) == 2
    assert len(skipped) == 1
    assert repository.list_rulebooks()


def test_ingest_rulebook_uses_ai_provider_when_configured(tmp_path: Path, monkeypatch) -> None:
    class FakeProvider:
        def complete(self, prompt: str) -> str:
            if '"classes_or_jobs"' in prompt and "Return JSON only" in prompt:
                return json.dumps(
                    {
                        "classes_or_jobs": ["Weaponmaster"],
                        "species_or_ancestries": ["Human"],
                        "backgrounds": ["Outrider"],
                        "key_stats": ["Might", "Insight"],
                    }
                )
            return (
                "# Structured Rules Summary: AI Rules\n\n"
                "## Key Points\n"
                "- AI-derived rule summary point.\n"
            )

    monkeypatch.setattr("app.ingest.service.create_provider", lambda _: FakeProvider())
    repository = Repository(tmp_path / "data")
    settings = AppSettings(
        data_dir=tmp_path / "data",
        provider=ProviderSettings(name="codex", model="gpt-5"),
        retrieval_max_chunks=6,
    )
    service = IngestService(repository, root=tmp_path, settings=settings)
    source = tmp_path / "ai_rules.txt"
    source.write_text("Resolve uncertainty with contested checks.", encoding="utf-8")

    service.ingest_rulebook(source)

    assert service.last_mode == "ai"
    summary = (repository.ruleset_path(service.last_rulebook_slug) / "ruleset.summary.md").read_text(encoding="utf-8")
    assert "AI-derived rule summary point" in summary
