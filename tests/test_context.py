from pathlib import Path

from app.gm.context import assemble_context
from app.ingest.service import IngestService
from app.storage.repository import Repository


def test_context_hides_module_knowledge_by_default(tmp_path: Path) -> None:
    repository = Repository(tmp_path)
    campaign = repository.create_campaign("Hidden Marsh")
    ingest = IngestService(repository)
    ingest.ingest_module(Path("data/modules/sample_module.txt"), campaign.slug)

    prompt, labels = assemble_context(
        Path.cwd(),
        repository,
        campaign.slug,
        "I inspect the relic for clues.",
        max_chunks=6,
        module_slug="sample-module",
        include_hidden_module_knowledge=False,
    )

    assert "# Hidden GM Module Knowledge" not in prompt
    assert all(not label.startswith("module_hidden:") for label in labels)


def test_context_can_include_hidden_module_knowledge_when_requested(tmp_path: Path) -> None:
    repository = Repository(tmp_path)
    campaign = repository.create_campaign("Hidden Marsh")
    ingest = IngestService(repository)
    ingest.ingest_module(Path("data/modules/sample_module.txt"), campaign.slug)

    prompt, labels = assemble_context(
        Path.cwd(),
        repository,
        campaign.slug,
        "I inspect the relic for clues.",
        max_chunks=6,
        module_slug="sample-module",
        include_hidden_module_knowledge=True,
    )

    assert "# Hidden GM Module Knowledge" in prompt
    assert any(label.startswith("module_hidden:") for label in labels)
