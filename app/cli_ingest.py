from __future__ import annotations

import argparse
from pathlib import Path

from app.core.app_logging import get_logger, setup_app_logging
from app.core.config import AppSettings, ProviderSettings, load_settings
from app.core.paths import project_root
from app.ingest.service import IngestService
from app.storage.repository import Repository


def main() -> None:
    setup_app_logging()
    logger = get_logger("cli.ingest")
    parser = argparse.ArgumentParser(description="Batch ingest one unified ruleset from a directory of source books.")
    parser.add_argument("--folder", required=True, help="Folder path containing ruleset source files (.txt, .md, .docx, .pdf).")
    parser.add_argument("--campaign", default="", help="Campaign slug to attach the ingested ruleset to.")
    parser.add_argument("--create-campaign", default="", help="Create this campaign name if it does not exist.")
    parser.add_argument("--data-dir", default="", help="Override data directory for repository storage.")
    args = parser.parse_args()
    logger.info("CLI ingest start: folder=%s campaign=%s data_dir=%s", args.folder, args.campaign, args.data_dir)

    root = project_root()
    settings: AppSettings
    try:
        settings = load_settings(root)
    except PermissionError:
        settings = AppSettings(
            data_dir=root / "data",
            provider=ProviderSettings(name="offline", model="local-fallback"),
            retrieval_max_chunks=6,
            story_update_interval_turns=4,
        )
    if args.data_dir.strip():
        repository = Repository(Path(args.data_dir).expanduser())
        settings = AppSettings(
            data_dir=repository.root,
            provider=settings.provider,
            retrieval_max_chunks=settings.retrieval_max_chunks,
            story_update_interval_turns=settings.story_update_interval_turns,
        )
    else:
        try:
            repository = Repository(settings.data_dir)
        except PermissionError:
            fallback = root / "data"
            repository = Repository(fallback)
            settings = AppSettings(
                data_dir=fallback,
                provider=settings.provider,
                retrieval_max_chunks=settings.retrieval_max_chunks,
                story_update_interval_turns=settings.story_update_interval_turns,
            )
            print(f"Warning: user app-data directory was not writable; using fallback data dir: {fallback}")
            logger.warning("Using fallback data directory due permission issue: %s", fallback)
    service = IngestService(repository, root=root, settings=settings)

    campaign_slug = args.campaign.strip()
    if args.create_campaign.strip():
        raise SystemExit(
            "AI-only campaign creation is enforced. "
            "Create the campaign in the GUI with an AI brief, then rerun ingestion with --campaign <slug>."
        )

    folder = Path(args.folder).expanduser()
    results = service.ingest_rulebook_directory(folder, campaign_slug=campaign_slug or None)
    ingested = [item for item in results if item.get("status") == "ingested"]
    skipped = [item for item in results if item.get("status") == "skipped"]
    failed = [item for item in results if item.get("status") == "failed"]

    print(f"Processed {len(results)} source files.")
    print(f"Ingested: {len(ingested)}")
    print(f"Skipped: {len(skipped)}")
    print(f"Failed: {len(failed)}")
    ai_count = len([item for item in ingested if item.get("mode") == "ai"])
    if ingested:
        print(f"AI summaries used: {ai_count}/{len(ingested)}")
    for item in failed:
        print(f"- FAIL {item.get('file')}: {item.get('reason')}")
    logger.info(
        "CLI ingest completed: processed=%s ingested=%s skipped=%s failed=%s",
        len(results),
        len(ingested),
        len(skipped),
        len(failed),
    )


if __name__ == "__main__":
    main()
