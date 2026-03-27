from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any, Callable

from app.core.app_logging import get_logger
from app.core.config import AppSettings, ingest_provider_settings
from app.core.paths import bundled_path, project_root
from app.ingest.pipeline import (
    build_chunks,
    enrich_rules_summary,
    extract_module_manifest,
    read_source,
    split_module_visibility,
    summarize_module,
    summarize_rules,
)
from app.llm.providers import OfflineProvider, create_provider
from app.storage.repository import Repository, slugify


ProgressCallback = Callable[[int, str], None] | None


class IngestService:
    SUPPORTED_RULEBOOK_EXTENSIONS = {".txt", ".md", ".docx", ".pdf"}

    def __init__(self, repository: Repository, root: Path | None = None, settings: AppSettings | None = None) -> None:
        self.logger = get_logger("ingest.service")
        self.repository = repository
        self.root = root or project_root()
        self.settings = settings
        self.provider_settings = ingest_provider_settings(settings) if settings else None
        self.provider = None
        self.provider_error: str | None = None
        self.last_mode = "heuristic"
        self.last_rules_index_payload: dict[str, list[str]] = {}
        self.last_rulebook_slug: str = ""
        self.last_rulebook_display_name: str = ""
        self.last_ai_json_diagnostics: str = ""
        self.rules_prompt = self._load_prompt("rules_summarizer.md")
        self.logger.info(
            "IngestService init: root=%s provider_name=%s model=%s",
            self.root,
            self.provider_settings.name if self.provider_settings else "none",
            self.provider_settings.model if self.provider_settings else "none",
        )
        if self.provider_settings and self.provider_settings.name.strip().lower() != "offline":
            try:
                candidate = create_provider(self.provider_settings)
                if isinstance(candidate, OfflineProvider):
                    self.provider_error = "Provider resolved to offline mode."
                    self.logger.warning("Provider resolved to offline mode during ingest service initialization.")
                else:
                    self.provider = candidate
                    self.logger.info("AI provider configured for ingest service.")
            except Exception as exc:  # pragma: no cover - defensive fallback
                self.provider_error = str(exc)
                self.logger.exception("Failed to configure provider for ingest service: %s", exc)

    def _report_progress(self, progress_callback: ProgressCallback, percent: int, message: str) -> None:
        if progress_callback is None:
            return
        try:
            progress_callback(max(0, min(100, int(percent))), str(message))
        except Exception:  # pragma: no cover - progress should never break ingestion
            self.logger.exception("Progress callback failed")

    def ingest_rulebook(
        self,
        path: Path,
        campaign_slug: str | None = None,
        require_ai: bool = True,
        refresh_campaign_artifacts: bool = True,
        progress_callback: ProgressCallback = None,
    ) -> str:
        self.logger.info(
            "ingest_rulebook start: path=%s campaign_slug=%s require_ai=%s refresh_campaign_artifacts=%s",
            path,
            campaign_slug or "",
            require_ai,
            refresh_campaign_artifacts,
        )
        self._report_progress(progress_callback, 0, f"Reading {path.name}")
        source_payload = self._ingest_rulebook_source(path, require_ai=require_ai, progress_callback=progress_callback)
        self._dedupe_source_slugs([source_payload])
        self._report_progress(progress_callback, 55, f"Resolving ruleset identity for {path.name}")
        identity = self._resolve_ruleset_identity(path.stem, [source_payload])
        display_name = identity["display_name"]
        artifact_slug = self._reserve_rulebook_slug(identity["slug"])
        merged_index = self._merge_rules_indices([source_payload["index"]])
        self._report_progress(progress_callback, 70, f"Summarizing ruleset {display_name}")
        merged_summary, mode = self._build_ruleset_summary(
            ruleset_name=display_name,
            ruleset_slug=artifact_slug,
            sources=[source_payload],
            merged_index=merged_index,
            require_ai=require_ai,
            progress_callback=progress_callback,
        )
        self._report_progress(progress_callback, 80, f"Synthesizing character creation for {display_name}")
        character_creation_section = self._build_character_creation_section(
            ruleset_name=display_name,
            ruleset_slug=artifact_slug,
            sources=[source_payload],
            merged_index=merged_index,
            merged_summary=merged_summary,
            require_ai=require_ai,
            progress_callback=progress_callback,
        )
        merged_summary = self._replace_markdown_section(
            merged_summary,
            "## Character Creation And Advancement",
            character_creation_section,
        )
        self._report_progress(progress_callback, 85, f"Building retrieval chunks for {display_name}")
        merged_chunks = self._build_ruleset_chunks(display_name, merged_summary, [source_payload])
        merged_chunks.extend(build_chunks(character_creation_section, "ruleset_character_creation", display_name))

        self._report_progress(progress_callback, 95, f"Saving ruleset {display_name}")
        self.repository.save_ruleset_artifacts(
            ruleset_slug=artifact_slug,
            display_name=display_name,
            merged_summary=merged_summary,
            merged_chunks=merged_chunks,
            merged_index=merged_index,
            sources=[source_payload],
            metadata={
                "display_name": display_name,
                "generated_name_by_ai": bool(self.provider),
                "source_count": 1,
                "source_dir_name": path.parent.name,
            },
            extra_text_files={"ruleset.character_creation.md": character_creation_section},
        )
        self._maybe_refine_ruleset_workspace(
            ruleset_slug=artifact_slug,
            display_name=display_name,
            progress_callback=progress_callback,
        )
        self.last_mode = mode
        self.last_rules_index_payload = merged_index
        self.last_rulebook_slug = artifact_slug
        self.last_rulebook_display_name = display_name
        self.logger.info(
            "ingest_rulebook assembled: ruleset_slug=%s display_name=%s mode=%s classes=%s species=%s backgrounds=%s stats=%s",
            artifact_slug,
            display_name,
            mode,
            len(merged_index.get("classes_or_jobs", [])),
            len(merged_index.get("species_or_ancestries", [])),
            len(merged_index.get("backgrounds", [])),
            len(merged_index.get("key_stats", [])),
        )
        if campaign_slug:
            self.repository.attach_rulebook(campaign_slug, artifact_slug)
            self.repository.rebuild_active_rules(campaign_slug)
            if refresh_campaign_artifacts:
                self.refresh_campaign_ruleset_compendium(
                    campaign_slug,
                    require_ai=require_ai,
                    progress_callback=progress_callback,
                )
        self.logger.info("ingest_rulebook completed: ruleset_slug=%s", artifact_slug)
        self._report_progress(progress_callback, 100, f"Completed {display_name}")
        return display_name

    def ingest_module(
        self,
        path: Path,
        campaign_slug: str | None = None,
        require_ai: bool = True,
        progress_callback: ProgressCallback = None,
    ) -> str:
        self.logger.info(
            "ingest_module start: path=%s campaign_slug=%s require_ai=%s",
            path,
            campaign_slug or "",
            require_ai,
        )
        self._report_progress(progress_callback, 0, f"Reading module {path.name}")
        text = read_source(path)
        public_text, gm_only_text = split_module_visibility(text)
        self._report_progress(progress_callback, 25, f"Summarizing public module content for {path.name}")
        summary = self._summarize_module_with_ai(
            path.stem,
            public_text,
            require_ai=require_ai,
            progress_callback=progress_callback,
        )
        self._report_progress(progress_callback, 45, f"Summarizing GM module content for {path.name}")
        gm_summary = self._summarize_module_with_ai(
            f"{path.stem}-gm",
            text,
            require_ai=require_ai,
            progress_callback=progress_callback,
        )
        self._report_progress(progress_callback, 60, f"Extracting module manifest for {path.name}")
        manifest = self._merge_manifest(
            extract_module_manifest(text, path.stem),
            self._generate_manifest_with_ai(
                path.stem,
                text,
                require_ai=require_ai,
                progress_callback=progress_callback,
            ),
        )
        self._report_progress(progress_callback, 75, f"Building module chunks for {path.name}")
        chunks = build_chunks(summary + "\n\n" + public_text, "module", path.stem)
        if gm_only_text.strip():
            gm_chunks = build_chunks(gm_summary + "\n\n" + gm_only_text, "module_hidden", path.stem)
            chunks.extend(gm_chunks)
        self._report_progress(progress_callback, 90, f"Saving module {path.name}")
        self.repository.save_module_artifacts(path.stem, text, gm_summary, chunks, manifest)
        if campaign_slug:
            self.repository.set_active_module(campaign_slug, path.stem)
        self.logger.info(
            "ingest_module completed: module=%s chunks=%s hidden_chunks=%s",
            path.stem,
            len(chunks),
            len([chunk for chunk in chunks if chunk.get("visibility") == "hidden"]),
        )
        self._report_progress(progress_callback, 100, f"Completed module {path.name}")
        return path.stem

    def ingest_rulebook_directory(
        self,
        directory: Path,
        campaign_slug: str | None = None,
        require_ai: bool = True,
        progress_callback: ProgressCallback = None,
    ) -> list[dict[str, Any]]:
        self.logger.info(
            "ingest_rulebook_directory start: directory=%s campaign_slug=%s require_ai=%s",
            directory,
            campaign_slug or "",
            require_ai,
        )
        if not directory.exists() or not directory.is_dir():
            raise ValueError(f"Rulebook directory not found: {directory}")
        results: list[dict[str, Any]] = []
        source_payloads: list[dict[str, Any]] = []
        files = sorted(path for path in directory.iterdir() if path.is_file())
        self.logger.info("ingest_rulebook_directory discovered files=%s", len(files))
        self._report_progress(progress_callback, 0, f"Discovered {len(files)} files")
        for path in files:
            if path.suffix.lower() not in self.SUPPORTED_RULEBOOK_EXTENSIONS:
                self.logger.info("ingest_rulebook_directory skip unsupported file: %s", path.name)
                results.append({"file": str(path), "status": "skipped", "reason": "unsupported extension"})
                continue
            try:
                self.logger.info("ingest_rulebook_directory source start: %s", path.name)
                self._report_progress(progress_callback, 5, f"Processing {path.name}")
                payload = self._ingest_rulebook_source(path, require_ai=require_ai, progress_callback=progress_callback)
                source_payloads.append(payload)
                results.append(
                    {
                        "file": str(path),
                        "status": "ingested",
                        "name": payload["display_name"],
                        "slug": payload["source_slug"],
                        "mode": payload["mode"],
                    }
                )
                self.logger.info(
                    "ingest_rulebook_directory source done: file=%s source_slug=%s mode=%s",
                    path.name,
                    payload.get("source_slug", ""),
                    payload.get("mode", ""),
                )
            except Exception as exc:
                self.logger.exception("ingest_rulebook_directory source failed: file=%s error=%s", path.name, exc)
                results.append({"file": str(path), "status": "failed", "reason": str(exc)})
        if not source_payloads:
            self.logger.warning("ingest_rulebook_directory aborted: no successful source payloads")
            self._report_progress(progress_callback, 100, "No rulebook sources were ingested")
            return results

        try:
            self._dedupe_source_slugs(source_payloads)
            ruleset_identity = self._resolve_ruleset_identity(directory.name, source_payloads)
            ruleset_slug = self._reserve_rulebook_slug(ruleset_identity["slug"])
            merged_index = self._merge_rules_indices([payload.get("index", {}) for payload in source_payloads])
            self._report_progress(progress_callback, 70, f"Summarizing ruleset {ruleset_identity['display_name']}")
            merged_summary, mode = self._build_ruleset_summary(
                ruleset_name=ruleset_identity["display_name"],
                ruleset_slug=ruleset_slug,
                sources=source_payloads,
                merged_index=merged_index,
                require_ai=require_ai,
                progress_callback=progress_callback,
            )
            self._report_progress(progress_callback, 80, f"Synthesizing character creation for {ruleset_identity['display_name']}")
            character_creation_section = self._build_character_creation_section(
                ruleset_name=ruleset_identity["display_name"],
                ruleset_slug=ruleset_slug,
                sources=source_payloads,
                merged_index=merged_index,
                merged_summary=merged_summary,
                require_ai=require_ai,
                progress_callback=progress_callback,
            )
            merged_summary = self._replace_markdown_section(
                merged_summary,
                "## Character Creation And Advancement",
                character_creation_section,
            )
            self._report_progress(progress_callback, 85, f"Building retrieval chunks for {ruleset_identity['display_name']}")
            merged_chunks = self._build_ruleset_chunks(
                ruleset_identity["display_name"],
                merged_summary,
                source_payloads,
            )
            merged_chunks.extend(
                build_chunks(character_creation_section, "ruleset_character_creation", ruleset_identity["display_name"])
            )
            self._report_progress(progress_callback, 95, f"Saving ruleset {ruleset_identity['display_name']}")
            self.repository.save_ruleset_artifacts(
                ruleset_slug=ruleset_slug,
                display_name=ruleset_identity["display_name"],
                merged_summary=merged_summary,
                merged_chunks=merged_chunks,
                merged_index=merged_index,
                sources=source_payloads,
                metadata={
                    "display_name": ruleset_identity["display_name"],
                    "generated_name_by_ai": bool(self.provider),
                    "source_count": len(source_payloads),
                    "source_dir_name": directory.name,
                },
                extra_text_files={"ruleset.character_creation.md": character_creation_section},
            )
            self._maybe_refine_ruleset_workspace(
                ruleset_slug=ruleset_slug,
                display_name=ruleset_identity["display_name"],
                progress_callback=progress_callback,
            )
            self.logger.info(
                "ingest_rulebook_directory assembled ruleset: slug=%s display_name=%s mode=%s source_count=%s",
                ruleset_slug,
                ruleset_identity["display_name"],
                mode,
                len(source_payloads),
            )
        except Exception as exc:
            self.logger.exception("ingest_rulebook_directory assembly failed: directory=%s error=%s", directory, exc)
            for item in results:
                if item.get("status") == "ingested":
                    item["status"] = "failed"
                    item["reason"] = f"ruleset assembly failed: {exc}"
            return results

        self.last_mode = mode
        self.last_rules_index_payload = merged_index
        self.last_rulebook_slug = ruleset_slug
        self.last_rulebook_display_name = ruleset_identity["display_name"]
        for item in results:
            if item.get("status") == "ingested":
                item["slug"] = ruleset_slug
                item["ruleset"] = ruleset_identity["display_name"]
                item["mode"] = mode

        if campaign_slug:
            self.repository.attach_rulebook(campaign_slug, ruleset_slug)
            self.repository.rebuild_active_rules(campaign_slug)
            self.refresh_campaign_ruleset_compendium(
                campaign_slug,
                require_ai=require_ai,
                progress_callback=progress_callback,
            )
        self.logger.info(
            "ingest_rulebook_directory completed: ruleset_slug=%s ingested=%s skipped=%s failed=%s",
            ruleset_slug,
            len([item for item in results if item.get("status") == "ingested"]),
            len([item for item in results if item.get("status") == "skipped"]),
            len([item for item in results if item.get("status") == "failed"]),
        )
        self._report_progress(progress_callback, 100, f"Completed {ruleset_identity['display_name']}")
        return results

    def _maybe_refine_ruleset_workspace(
        self,
        *,
        ruleset_slug: str,
        display_name: str,
        progress_callback: ProgressCallback = None,
    ) -> None:
        if not self.provider or not self.provider_settings:
            return
        if not self.provider_settings.workspace_agentic:
            return
        if self.provider_settings.name.strip().lower() != "codex":
            return
        if not hasattr(self.provider, "run_scoped_workspace_task"):
            return

        ruleset_dir = self.repository.ruleset_path(ruleset_slug)
        if not ruleset_dir.exists():
            return
        prompt = (
            "Refine the files in this ruleset workspace.\n"
            "Keep all edits inside this folder only.\n"
            "Do not change the raw source files unless a correction is needed to preserve the extracted evidence.\n"
            "Focus on the generated markdown and JSON artifacts:\n"
            "- ruleset.summary.md\n"
            "- ruleset.character_creation.md\n"
            "- ruleset.options.md\n"
            "- ruleset.chunks.json\n"
            "- ruleset.index.json\n"
            "- ruleset.meta.json\n\n"
            "Goals:\n"
            "- Keep the ruleset usable as a GM reference.\n"
            "- Preserve concrete formulas, procedures, and player-facing options.\n"
            "- Tighten any hedging around values that are explicitly present in the sources.\n"
            "- Do not invent rules that are not present in the source files.\n"
            "- Preserve the current folder structure and only edit files in this workspace.\n"
        )
        self._report_progress(progress_callback, 98, f"Refining ruleset workspace for {display_name}")
        try:
            result = self.provider.run_scoped_workspace_task(prompt, ruleset_dir)
            self.logger.info(
                "Scoped Codex ruleset refinement completed: ruleset_slug=%s synced_files=%s deleted_files=%s response_chars=%s",
                ruleset_slug,
                len(result.synced_files),
                len(result.deleted_files),
                len(result.output_text),
            )
        except Exception as exc:  # pragma: no cover - optional refinement
            self.logger.warning("Scoped Codex ruleset refinement failed: ruleset_slug=%s error=%s", ruleset_slug, exc)

    def refresh_campaign_ruleset_compendium(
        self,
        campaign_slug: str,
        require_ai: bool = True,
        progress_callback: ProgressCallback = None,
    ) -> dict[str, Any]:
        self.logger.info(
            "refresh_campaign_ruleset_compendium start: campaign_slug=%s require_ai=%s",
            campaign_slug,
            require_ai,
        )
        selected_rulebooks = self.repository.get_active_rulebooks(campaign_slug)
        if not selected_rulebooks:
            raise RuntimeError("Cannot build campaign ruleset compendium: no attached rulesets.")

        sources: list[dict[str, Any]] = []
        self._report_progress(progress_callback, 0, "Gathering selected rulesets for compendium")
        merged_index = self._merge_rules_indices(
            [self.repository.get_ruleset_index(rulebook_slug) for rulebook_slug in selected_rulebooks]
        )
        for rulebook_slug in selected_rulebooks:
            summary_text = self.repository.read_ruleset_summary(rulebook_slug).strip()
            if not summary_text:
                continue
            ruleset_meta = self.repository.get_ruleset_metadata(rulebook_slug)
            sources.append(
                {
                    "rulebook_slug": rulebook_slug,
                    "display_name": str(ruleset_meta.get("display_name") or rulebook_slug),
                    "summary_excerpt": summary_text[:9000],
                    "index": self.repository.get_ruleset_index(rulebook_slug),
                }
            )

        if require_ai and not self.provider:
            reason = self.provider_error or "AI provider is required to build campaign ruleset compendium."
            raise RuntimeError(reason)

        compendium_md = self._build_compendium_fallback_markdown(campaign_slug, merged_index, sources)
        compendium_index = merged_index
        mode = "fallback"

        if self.provider:
            self._report_progress(progress_callback, 40, "Summarizing merged campaign ruleset")
            summary_prompt = self._build_ruleset_compendium_prompt(campaign_slug, sources)
            summary_raw = self._complete(summary_prompt).strip()
            if not summary_raw:
                if require_ai:
                    reason = self.provider_error or "AI ruleset compendium summarizer returned empty output."
                    raise RuntimeError(reason)
            else:
                candidate_md = self._strip_code_fence(summary_raw)
                if "# Campaign Ruleset Compendium" not in candidate_md:
                    candidate_md = "# Campaign Ruleset Compendium\n\n" + candidate_md
                compendium_md = candidate_md.strip() + "\n"
                mode = "ai"

            self._report_progress(progress_callback, 70, "Normalizing merged character options")
            index_prompt = (
                "Merge and normalize canonical character options from these rulebook indexes. Return JSON only.\n"
                "Schema:\n"
                "{\n"
                '  "classes_or_jobs": [string],\n'
                '  "species_or_ancestries": [string],\n'
                '  "backgrounds": [string],\n'
                '  "key_stats": [string]\n'
                "}\n"
                "Rules:\n"
                "- Keep canonical names as-is; do not reskin.\n"
                "- Deduplicate case-insensitively.\n"
                "- Return JSON only.\n\n"
                f"# Rulebook Indexes\n{json.dumps([item['index'] for item in sources], ensure_ascii=True)}"
            )
            index_raw = self._complete(index_prompt).strip()
            parsed_index = self._extract_json(index_raw)
            if parsed_index:
                compendium_index = self._normalize_rules_index_payload(parsed_index)
                mode = "ai"
            elif require_ai:
                reason = self.provider_error or "AI ruleset compendium index generator returned invalid JSON."
                raise RuntimeError(reason)

        self._report_progress(progress_callback, 90, "Saving campaign ruleset compendium")
        self.repository.save_campaign_ruleset_compendium(
            campaign_slug,
            compendium_md,
            compendium_index,
            sources=sources,
        )
        # Rebuild active rules so downstream retrieval always sees updated merged ruleset.
        self.repository.rebuild_active_rules(campaign_slug)
        self.logger.info(
            "refresh_campaign_ruleset_compendium completed: campaign_slug=%s mode=%s sources=%s classes=%s species=%s backgrounds=%s stats=%s",
            campaign_slug,
            mode,
            len(sources),
            len(compendium_index.get("classes_or_jobs", [])),
            len(compendium_index.get("species_or_ancestries", [])),
            len(compendium_index.get("backgrounds", [])),
            len(compendium_index.get("key_stats", [])),
        )
        self._report_progress(progress_callback, 100, "Completed campaign ruleset compendium refresh")
        return {"mode": mode, "sources": len(sources), "index_counts": {k: len(v) for k, v in compendium_index.items()}}

    def _ingest_rulebook_source(
        self,
        path: Path,
        require_ai: bool = True,
        progress_callback: ProgressCallback = None,
    ) -> dict[str, Any]:
        self.logger.info("ingest source start: file=%s require_ai=%s", path, require_ai)
        self._report_progress(progress_callback, 10, f"Reading {path.name}")
        text = read_source(path)
        self.logger.info("ingest source read complete: file=%s chars=%s", path.name, len(text))
        self._report_progress(progress_callback, 20, f"Resolving {path.name} identity")
        identity = self._resolve_rulebook_identity(path.stem, text)
        source_display_name = identity["display_name"]
        source_slug = self._sanitize_artifact_slug(identity["slug"]) or slugify(path.stem)
        self._report_progress(progress_callback, 35, f"Summarizing {source_display_name}")
        summary = self._summarize_rules_with_ai(
            source_display_name,
            text,
            require_ai=require_ai,
            progress_callback=progress_callback,
        )
        self._report_progress(progress_callback, 75, f"Building retrieval chunks for {source_display_name}")
        source_index = self._normalize_rules_index_payload(self.last_rules_index_payload or {})
        mode = self.last_mode
        chunks = build_chunks(summary + "\n\n" + text, "rules_source", source_display_name)
        self.logger.info(
            "ingest source complete: file=%s display_name=%s source_slug=%s mode=%s chunks=%s classes=%s species=%s backgrounds=%s stats=%s",
            path.name,
            source_display_name,
            source_slug,
            mode,
            len(chunks),
            len(source_index.get("classes_or_jobs", [])),
            len(source_index.get("species_or_ancestries", [])),
            len(source_index.get("backgrounds", [])),
            len(source_index.get("key_stats", [])),
        )
        return {
            "source_slug": source_slug,
            "display_name": source_display_name,
            "raw_text": text,
            "summary": summary,
            "chunks": chunks,
            "index": source_index,
            "mode": mode,
            "metadata": {
                "source_slug": source_slug,
                "source_stem": path.stem,
                "source_file_name": path.name,
                "source_suffix": path.suffix.lower(),
                "generated_name_by_ai": bool(self.provider),
            },
        }

    def _dedupe_source_slugs(self, sources: list[dict[str, Any]]) -> None:
        seen: dict[str, int] = {}
        for source in sources:
            base_slug = self._sanitize_artifact_slug(str(source.get("source_slug") or "")) or slugify(
                str(source.get("display_name") or "source")
            )
            count = seen.get(base_slug, 0) + 1
            seen[base_slug] = count
            deduped = base_slug if count == 1 else f"{base_slug}-{count}"
            source["source_slug"] = deduped
            metadata = source.get("metadata")
            if isinstance(metadata, dict):
                metadata["source_slug"] = deduped

    def _build_ruleset_chunks(
        self,
        ruleset_name: str,
        merged_summary: str,
        sources: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        source_blocks: list[str] = []
        for source in sources[:20]:
            source_slug = str(source.get("source_slug") or "source")
            source_name = str(source.get("display_name") or source_slug)
            summary_excerpt = str(source.get("summary") or "")[:9000]
            raw_excerpt = str(source.get("raw_text") or "")[:7000]
            source_blocks.append(
                f"## Source: {source_name} ({source_slug})\n\n"
                f"{summary_excerpt}\n\n"
                f"### Raw Excerpt\n{raw_excerpt}\n"
            )
        merged_source_text = "\n\n".join(source_blocks).strip()
        chunk_seed = merged_summary.strip()
        if merged_source_text:
            chunk_seed += "\n\n" + merged_source_text
        return build_chunks(chunk_seed, "ruleset", ruleset_name)

    def _build_ruleset_summary(
        self,
        ruleset_name: str,
        ruleset_slug: str,
        sources: list[dict[str, Any]],
        merged_index: dict[str, list[str]],
        require_ai: bool = True,
        progress_callback: ProgressCallback = None,
    ) -> tuple[str, str]:
        fallback_summary = self._build_ruleset_summary_fallback(ruleset_name, ruleset_slug, sources, merged_index)
        if require_ai and not self.provider:
            reason = self.provider_error or "AI provider is required for ruleset ingestion."
            raise RuntimeError(reason)
        if not self.provider:
            return fallback_summary, "heuristic"

        self._report_progress(progress_callback, 15, f"Summarizing ruleset {ruleset_name}")
        prompt = self._build_ruleset_summary_prompt(ruleset_name, ruleset_slug, sources, merged_index)
        raw = self._complete(prompt).strip()
        if not raw:
            if require_ai:
                reason = self.provider_error or "AI ruleset merger returned empty output."
                raise RuntimeError(reason)
            return fallback_summary, "heuristic"

        candidate = self._strip_code_fence(raw)
        if "# Structured Rules Summary:" not in candidate:
            candidate = f"# Structured Rules Summary: {ruleset_name}\n\n{candidate}"
        candidate = self._append_rules_index_sections(candidate, merged_index)
        return candidate.strip() + "\n", "ai"

    def _build_ruleset_summary_fallback(
        self,
        ruleset_name: str,
        ruleset_slug: str,
        sources: list[dict[str, Any]],
        merged_index: dict[str, list[str]],
    ) -> str:
        lines = [f"# Structured Rules Summary: {ruleset_name}", ""]
        lines.extend(
            [
                "## Rule Scope And Source Notes",
                f"- Ruleset slug: {ruleset_slug}",
                f"- Source books: {len(sources)}",
            ]
        )
        for source in sources[:20]:
            lines.append(
                f"- {source.get('display_name', source.get('source_slug', 'source'))} "
                f"[source:{source.get('source_slug', 'unknown')}]"
            )
        lines.append("")
        lines.append("## Unified Source Highlights")
        for source in sources[:12]:
            source_name = str(source.get("display_name") or source.get("source_slug") or "source")
            summary_excerpt = str(source.get("summary") or "").strip()
            if not summary_excerpt:
                continue
            lines.append(f"### {source_name}")
            lines.append(summary_excerpt[:2600])
            lines.append("")
        if len(lines) <= 6:
            lines.extend(["No source summaries were available.", ""])
        merged = "\n".join(lines).strip()
        merged = self._append_rules_index_sections(merged, merged_index)
        return merged.strip() + "\n"

    def _build_ruleset_summary_prompt(
        self,
        ruleset_name: str,
        ruleset_slug: str,
        sources: list[dict[str, Any]],
        merged_index: dict[str, list[str]],
    ) -> str:
        source_payload = [
            {
                "source_slug": source.get("source_slug"),
                "display_name": source.get("display_name"),
                "summary_excerpt": str(source.get("summary") or "")[:7000],
                "index": source.get("index", {}),
            }
            for source in sources
        ]
        return (
            "You are merging multiple rulebooks into one unified, operational ruleset reference for live play.\n"
            "Return markdown only.\n"
            "Required structure (all sections required, use 'Unknown from provided text' when absent):\n"
            f"# Structured Rules Summary: {ruleset_name}\n"
            "## Rule Scope And Source Notes\n"
            "## Source Merge And Precedence Policy\n"
            "## Core Resolution Procedure (Step-By-Step)\n"
            "## Character Creation And Advancement\n"
            "### Classes Or Jobs\n"
            "### Species Or Ancestries\n"
            "### Backgrounds Or Origins\n"
            "### Stats And Derived Values\n"
            "## Action Economy And Turn Structure\n"
            "## Combat Resolution\n"
            "## Magic, Powers, And Special Abilities\n"
            "## Equipment, Inventory, And Resources\n"
            "## Conditions, Statuses, And Damage/Healing\n"
            "## Travel, Downtime, Social, And Exploration Procedures\n"
            "## GM Adjudication Guardrails\n"
            "## Conflicts And Ambiguities Across Sources\n"
            "## Quick Reference Checklists\n"
            "### On A Player Action\n"
            "### On A Failed Check\n"
            "### Between Scenes\n"
            "## Open Questions / Missing Rule Text\n"
            "Rules:\n"
            "- Build a single unified ruleset, not separate per-book sections.\n"
            "- Preserve source traceability with [source:<source_slug>] where needed.\n"
            "- Do not invent mechanics not found in source summaries/indexes.\n"
            "- Preserve exact numerical mechanics (costs, thresholds, damage, ranges, durations) when present.\n"
            "- Keep canonical option names stable for downstream character generation.\n"
            "- Prefer concrete procedure bullets over prose.\n"
            "- Keep output detailed enough to run sessions directly.\n\n"
            f"# Ruleset\nName: {ruleset_name}\nSlug: {ruleset_slug}\n\n"
            f"# Canonical Option Candidates\n{json.dumps(merged_index, ensure_ascii=True)}\n\n"
            f"# Source Summaries And Indexes\n{json.dumps(source_payload, ensure_ascii=True)}"
        )

    def _resolve_ruleset_identity(self, source_group_name: str, sources: list[dict[str, Any]]) -> dict[str, str]:
        default_display = self._default_ruleset_display_name(source_group_name, sources)
        default_slug = slugify(default_display)
        if not self.provider:
            return {"display_name": default_display, "slug": default_slug}

        identity_payload = [
            {
                "source_slug": source.get("source_slug"),
                "display_name": source.get("display_name"),
                "summary_excerpt": str(source.get("summary") or "")[:2000],
            }
            for source in sources[:20]
        ]
        prompt = (
            "Create a concise unified ruleset identity from these source books. Return JSON only.\n"
            "Schema:\n"
            "{\n"
            '  "display_name": string,\n'
            '  "artifact_slug": string\n'
            "}\n"
            "Rules:\n"
            "- Treat all provided books as one ruleset package.\n"
            "- display_name should be 2-8 words and practical for a ruleset picker.\n"
            "- artifact_slug should be lowercase, hyphenated, <= 80 chars.\n"
            "- Avoid scanner/archive noise.\n"
            "- Return JSON only.\n\n"
            f"# Source Group Name\n{source_group_name}\n\n"
            f"# Source Hints\n{json.dumps(identity_payload, ensure_ascii=True)}"
        )
        raw = self._complete(prompt).strip()
        parsed = self._extract_json(raw)
        if not parsed:
            return {"display_name": default_display, "slug": default_slug}

        display_name = str(parsed.get("display_name", "")).strip() or default_display
        if len(display_name) > 96:
            display_name = display_name[:96].strip()
        artifact_slug = self._sanitize_artifact_slug(str(parsed.get("artifact_slug", "")).strip())
        if not artifact_slug:
            artifact_slug = slugify(display_name or default_display)
        return {"display_name": display_name, "slug": artifact_slug}

    def _default_ruleset_display_name(self, source_group_name: str, sources: list[dict[str, Any]]) -> str:
        cleaned_group = self._default_rulebook_display_name(source_group_name)
        generic_group_tokens = {"rulebooks", "rulebook", "rules", "books", "documents"}
        group_slug = slugify(cleaned_group)
        if group_slug not in generic_group_tokens and cleaned_group:
            base = cleaned_group
        elif sources:
            first_name = str(sources[0].get("display_name") or "").strip()
            base = first_name or cleaned_group or "Ruleset"
        else:
            base = cleaned_group or "Ruleset"
        if len(sources) > 1 and "ruleset" not in base.lower():
            base = f"{base} Ruleset"
        if len(base) > 96:
            base = base[:96].strip()
        return base

    def _summarize_rules_with_ai(
        self,
        title: str,
        text: str,
        require_ai: bool = True,
        progress_callback: ProgressCallback = None,
    ) -> str:
        fallback = summarize_rules(text, title)
        self.last_rules_index_payload = {}
        self.logger.info(
            "rules summary start: title=%s require_ai=%s provider_configured=%s source_chars=%s",
            title,
            require_ai,
            bool(self.provider),
            len(text),
        )
        if require_ai and not self.provider:
            reason = self.provider_error or "AI provider is required for ruleset ingestion."
            raise RuntimeError(reason)
        if not self.provider:
            self.last_mode = "heuristic"
            self.logger.info("rules summary fallback heuristic: title=%s", title)
            return fallback
        self._report_progress(progress_callback, 20, f"Extracting rules index from {title}")
        rules_index = self._extract_rules_index_with_ai(
            title,
            text,
            require_ai=require_ai,
            progress_callback=progress_callback,
        )
        self.last_rules_index_payload = rules_index
        self._report_progress(progress_callback, 55, f"Building rules summary packet for {title}")
        source_packet = self._build_rules_summary_source_packet(title, text, rules_index)
        self.logger.info(
            "rules summary source packet built: title=%s packet_chars=%s classes=%s species=%s backgrounds=%s stats=%s",
            title,
            len(source_packet),
            len(rules_index.get("classes_or_jobs", [])),
            len(rules_index.get("species_or_ancestries", [])),
            len(rules_index.get("backgrounds", [])),
            len(rules_index.get("key_stats", [])),
        )
        self._report_progress(progress_callback, 75, f"Writing structured rules summary for {title}")
        prompt = self._build_rules_summary_prompt(title, source_packet, rules_index)
        raw = self._complete(prompt).strip()
        if not raw:
            if require_ai:
                reason = self.provider_error or "AI rules summarizer returned empty output."
                raise RuntimeError(reason)
            self.last_mode = "heuristic"
            self.logger.warning("rules summary empty AI output, fallback heuristic: title=%s", title)
            return fallback
        candidate = self._strip_code_fence(raw)
        if "# Structured Rules Summary" not in candidate:
            candidate = f"# Structured Rules Summary: {title}\n\n{candidate}"
        candidate = self._ensure_rules_summary_structure(title, candidate, source_packet)
        candidate = enrich_rules_summary(candidate, text, title)
        candidate = self._append_rules_index_sections(candidate, rules_index)
        self.last_mode = "ai"
        self.logger.info(
            "rules summary complete: title=%s mode=ai classes=%s species=%s backgrounds=%s stats=%s",
            title,
            len(rules_index.get("classes_or_jobs", [])),
            len(rules_index.get("species_or_ancestries", [])),
            len(rules_index.get("backgrounds", [])),
            len(rules_index.get("key_stats", [])),
        )
        return candidate.strip() + "\n"

    def _summarize_module_with_ai(
        self,
        title: str,
        text: str,
        require_ai: bool = True,
        progress_callback: ProgressCallback = None,
    ) -> str:
        fallback = summarize_module(text, title)
        if require_ai and not self.provider:
            reason = self.provider_error or "AI provider is required for module ingestion."
            raise RuntimeError(reason)
        if not self.provider:
            self.last_mode = "heuristic"
            return fallback
        self._report_progress(progress_callback, 35, f"Summarizing module {title}")
        prompt = (
            "You summarize adventure modules for a GM retrieval system.\n"
            "Return Markdown with this shape:\n"
            f"# Module Summary: {title}\n"
            "## Hooks And Excerpts\n"
            "- ...\n"
            "## Locations\n"
            "- ...\n"
            "## NPCs\n"
            "- ...\n"
            "## Encounters And Treasures\n"
            "- ...\n\n"
            f"# Module Source\n{text[:18000]}"
        )
        raw = self._complete(prompt).strip()
        if not raw:
            if require_ai:
                reason = self.provider_error or "AI module summarizer returned empty output."
                raise RuntimeError(reason)
            self.last_mode = "heuristic"
            return fallback
        candidate = self._strip_code_fence(raw)
        if "# Module Summary:" not in candidate:
            candidate = f"# Module Summary: {title}\n\n{candidate}"
        self.last_mode = "ai"
        return candidate.strip() + "\n"

    def _generate_manifest_with_ai(
        self,
        title: str,
        text: str,
        require_ai: bool = True,
        progress_callback: ProgressCallback = None,
    ) -> dict[str, Any]:
        if require_ai and not self.provider:
            reason = self.provider_error or "AI provider is required for module manifest extraction."
            raise RuntimeError(reason)
        if not self.provider:
            return {}
        self._report_progress(progress_callback, 65, f"Extracting module manifest for {title}")
        prompt = (
            "Extract module structure and return JSON only.\n"
            "Schema:\n"
            "{\n"
            '  "title": string,\n'
            '  "hooks": [string],\n'
            '  "locations": [string],\n'
            '  "room_keys": [string],\n'
            '  "npcs": [string],\n'
            '  "encounters": [string],\n'
            '  "treasures": [string],\n'
            '  "secrets": [string]\n'
            "}\n"
            "Use concise entries, keep list lengths <= 10.\n\n"
            f"# Module Title\n{title}\n\n"
            f"# Module Source\n{text[:18000]}"
        )
        raw = self._complete(prompt).strip()
        parsed = self._extract_json(raw)
        if parsed:
            return parsed
        if require_ai:
            reason = self.provider_error or "AI module manifest extractor returned invalid JSON."
            raise RuntimeError(reason)
        return {}

    def _merge_manifest(self, base: dict[str, Any], extra: dict[str, Any]) -> dict[str, Any]:
        merged = dict(base)
        for key in ["hooks", "locations", "room_keys", "npcs", "encounters", "treasures", "secrets"]:
            base_list = [str(item).strip() for item in base.get(key, []) if str(item).strip()]
            extra_list = [str(item).strip() for item in extra.get(key, []) if str(item).strip()]
            combined: list[str] = []
            seen: set[str] = set()
            for item in base_list + extra_list:
                token = item.lower()
                if token not in seen:
                    combined.append(item)
                    seen.add(token)
            merged[key] = combined[:12]
        merged["title"] = extra.get("title") or base.get("title")
        return merged

    def _extract_rules_index_with_ai(
        self,
        title: str,
        text: str,
        require_ai: bool = True,
        progress_callback: ProgressCallback = None,
    ) -> dict[str, list[str]]:
        self.logger.info(
            "rules index extraction start: title=%s require_ai=%s provider_configured=%s",
            title,
            require_ai,
            bool(self.provider),
        )
        if require_ai and not self.provider:
            reason = self.provider_error or "AI provider is required for ruleset option extraction."
            raise RuntimeError(reason)
        if not self.provider:
            return {}
        merged: dict[str, list[str]] = {
            "classes_or_jobs": [],
            "species_or_ancestries": [],
            "backgrounds": [],
            "key_stats": [],
        }
        valid_payloads = 0
        diagnostics: list[str] = []
        passages = self._build_rules_text_passages(text)
        self.logger.info("rules index extraction passages built: title=%s passages=%s", title, len(passages))

        for index, source_passage in enumerate(passages, start=1):
            self._report_progress(
                progress_callback,
                20 + int((index - 1) / max(len(passages), 1) * 45),
                f"Extracting rules index from {title} passage {index}/{len(passages)}",
            )
            prompt = self._build_rules_index_prompt(title, source_passage)
            raw = self._complete(prompt).strip()
            parsed, parse_error = self._parse_rules_index_response(
                title=title,
                stage=f"excerpt-{index}",
                raw_response=raw,
                source_excerpt=source_passage,
            )
            if not parsed:
                if raw:
                    diagnostics.append(
                        f"excerpt-{index}: {parse_error or 'invalid JSON'} | response={self._short_provider_excerpt(raw)}"
                    )
                else:
                    diagnostics.append(f"excerpt-{index}: empty response")
                continue
            valid_payloads += 1
            self._merge_rules_index_result(merged, parsed)

        consolidation_prompt = self._build_rules_index_consolidation_prompt(
            title=title,
            text=text,
            merged=merged,
            source_excerpts=passages[:3],
        )
        self._report_progress(progress_callback, 72, f"Consolidating rules index for {title}")
        consolidation_raw = self._complete(consolidation_prompt).strip()
        consolidated, consolidate_error = self._parse_rules_index_response(
            title=title,
            stage="consolidation",
            raw_response=consolidation_raw,
            source_excerpt="\n\n".join(passages[:2])[:12000],
        )
        if consolidated:
            valid_payloads += 1
            self._merge_rules_index_result(merged, consolidated)
        elif consolidation_raw:
            diagnostics.append(
                f"consolidation: {consolidate_error or 'invalid JSON'} | "
                f"response={self._short_provider_excerpt(consolidation_raw)}"
            )
        else:
            diagnostics.append("consolidation: empty response")

        result = self._normalize_rules_index_payload(merged)
        self.last_ai_json_diagnostics = " | ".join(diagnostics[:8]).strip()
        self.logger.info(
            "rules index extraction result: title=%s valid_payloads=%s classes=%s species=%s backgrounds=%s stats=%s",
            title,
            valid_payloads,
            len(result.get("classes_or_jobs", [])),
            len(result.get("species_or_ancestries", [])),
            len(result.get("backgrounds", [])),
            len(result.get("key_stats", [])),
        )
        if valid_payloads == 0:
            if require_ai:
                base_reason = (
                    self.provider_error
                    or "AI ruleset option extractor returned invalid JSON across all extraction stages."
                )
                if self.last_ai_json_diagnostics:
                    base_reason = f"{base_reason} Diagnostics: {self.last_ai_json_diagnostics}"
                self.logger.error("rules index extraction failed: title=%s reason=%s", title, base_reason)
                raise RuntimeError(base_reason)
            return {}
        return result

    def _parse_rules_index_response(
        self,
        *,
        title: str,
        stage: str,
        raw_response: str,
        source_excerpt: str,
    ) -> tuple[dict[str, list[str]], str]:
        parsed, parse_error = self._extract_json_with_reason(raw_response)
        if parsed:
            normalized = self._normalize_rules_index_payload(parsed)
            if normalized:
                self.logger.info(
                    "rules index parse ok: title=%s stage=%s classes=%s species=%s backgrounds=%s stats=%s",
                    title,
                    stage,
                    len(normalized.get("classes_or_jobs", [])),
                    len(normalized.get("species_or_ancestries", [])),
                    len(normalized.get("backgrounds", [])),
                    len(normalized.get("key_stats", [])),
                )
                return normalized, ""
            return {}, "JSON parsed but contained no usable option entries"
        if not raw_response.strip():
            self.logger.warning("rules index parse empty response: title=%s stage=%s", title, stage)
            return {}, "empty response"
        if not self.provider:
            return {}, parse_error or "invalid JSON"

        repair_prompt = self._build_rules_index_repair_prompt(
            title=title,
            stage=stage,
            raw_response=raw_response,
            parse_error=parse_error or "invalid JSON",
            source_excerpt=source_excerpt,
        )
        repaired_raw = self._complete(repair_prompt).strip()
        repaired, repair_error = self._extract_json_with_reason(repaired_raw)
        if repaired:
            normalized = self._normalize_rules_index_payload(repaired)
            if normalized:
                self.logger.info(
                    "rules index repair parse ok: title=%s stage=%s classes=%s species=%s backgrounds=%s stats=%s",
                    title,
                    stage,
                    len(normalized.get("classes_or_jobs", [])),
                    len(normalized.get("species_or_ancestries", [])),
                    len(normalized.get("backgrounds", [])),
                    len(normalized.get("key_stats", [])),
                )
                return normalized, ""
            return {}, "repair JSON parsed but contained no usable option entries"
        combined_error = parse_error or "invalid JSON"
        if repaired_raw:
            combined_error = (
                f"{combined_error}; repair: {repair_error or 'invalid JSON'}; "
                f"repair_response={self._short_provider_excerpt(repaired_raw)}"
            )
        self.logger.warning("rules index parse failed: title=%s stage=%s reason=%s", title, stage, combined_error)
        return {}, combined_error

    def _build_rules_index_repair_prompt(
        self,
        *,
        title: str,
        stage: str,
        raw_response: str,
        parse_error: str,
        source_excerpt: str,
    ) -> str:
        return (
            "You are fixing malformed model output into strict JSON for a human-synthesized rules-index pipeline.\n"
            "Return JSON only with exactly this schema and no extra keys:\n"
            "{\n"
            '  "classes_or_jobs": [string],\n'
            '  "species_or_ancestries": [string],\n'
            '  "backgrounds": [string],\n'
            '  "key_stats": [string]\n'
            "}\n"
            f"{self._human_synthesis_guidance()}"
            "Rules:\n"
            "- Use the source excerpt as evidence, but let semantic context decide the canonical label when the book uses nonstandard naming.\n"
            "- classes_or_jobs must contain selectable player-facing classes/jobs/archetypes only; include implied build tracks when the text clearly frames them as such.\n"
            "- species_or_ancestries must contain playable character options only; include explicitly playable heritage/species examples and exclude broad enemy taxonomies.\n"
            "- backgrounds must contain reusable character-creation options only; exclude one-off examples and sample-character flavor.\n"
            "- key_stats must contain only mechanical attributes, resources, currencies, defenses, initiative, or conditions.\n"
            "- If a category is truly unknown, return an empty array for that category.\n"
            "- Do not add prose or markdown.\n\n"
            f"# Rulebook\n{title}\n\n"
            f"# Stage\n{stage}\n\n"
            f"# Parse Error\n{parse_error}\n\n"
            f"# Raw Model Output\n{raw_response[:12000]}\n\n"
            f"# Source Excerpt\n{source_excerpt[:9000]}"
        )

    def _build_rules_index_candidate_classification_prompt(self, title: str, candidate_lines: list[str]) -> str:
        return (
            "Classify these extracted candidate lines into canonical character-option buckets using human-style synthesis. Return JSON only.\n"
            "Schema:\n"
            "{\n"
            '  "classes_or_jobs": [string],\n'
            '  "species_or_ancestries": [string],\n'
            '  "backgrounds": [string],\n'
            '  "key_stats": [string]\n'
            "}\n"
            f"{self._human_synthesis_guidance()}"
            "Rules:\n"
            "- Keep the source language in mind, but synthesize the playable option label a human GM would write on a character sheet or campaign reference.\n"
            "- Exclude chapter headers and procedural phrases.\n"
            "- Keep only player-facing selectable options in classes_or_jobs, species_or_ancestries, and backgrounds.\n"
            "- Infer the relevant category by mechanical role even if the source uses alternate naming like schools, paths, callings, roles, specializations, paradigms, or similar.\n"
            "- Exclude monster taxonomies, lore-only labels, one-off example origins, and sample-character flavor unless the text explicitly presents them as playable options.\n"
            "- key_stats should include only concrete stats/resources/defenses/conditions, not umbrella headings when more specific terms are present.\n"
            "- Use canonical option labels when they are explicit; otherwise use the most natural canonical label supported by the source context.\n"
            "- If the source clearly implies a playable choice, prefer inclusion over omission.\n"
            "- Return JSON only.\n\n"
            f"# Rulebook\n{title}\n\n"
            "# Candidate Lines\n"
            + "\n".join(f"- {line}" for line in candidate_lines[:280])
        )

    def _build_rules_index_consolidation_prompt(
        self,
        *,
        title: str,
        text: str,
        merged: dict[str, list[str]],
        source_excerpts: list[str],
    ) -> str:
        payload = self._normalize_rules_index_payload(merged)
        excerpt_bundle = "\n\n---\n\n".join(source_excerpts[:3])
        return (
            "Consolidate the extracted rules index into one high-quality canonical JSON payload using human-style synthesis.\n"
            "Return JSON only using this exact schema:\n"
            "{\n"
            '  "classes_or_jobs": [string],\n'
            '  "species_or_ancestries": [string],\n'
            '  "backgrounds": [string],\n'
            '  "key_stats": [string]\n'
            "}\n"
            f"{self._human_synthesis_guidance()}"
            "Rules:\n"
            "- Prefer explicit options from source excerpts and the current extraction state.\n"
            "- Deduplicate and keep concise option labels.\n"
            "- Do not invent names or mechanics, but do synthesize the most natural canonical label when the source clearly describes a playable option with nonstandard terminology.\n"
            "- Preserve canonical terminology from the source text.\n"
            "- Infer the correct category from the full source context even when the book uses alternate terminology instead of the literal words class, job, race, or background.\n"
            "- Keep only selectable player-facing classes/jobs/species/background options.\n"
            "- Exclude broad creature categories, lore-only labels, and one-off example origins unless the source clearly marks them as playable or reusable options.\n"
            "- key_stats must contain concrete mechanical stats/resources/defenses/conditions; drop umbrella headings when more specific entries are present.\n"
            "- Prefer body-text definitions over table-of-contents lines when they disagree in quality.\n"
            "- Use empty arrays when unknown.\n"
            "- Return JSON only.\n\n"
            f"# Rulebook\n{title}\n\n"
            f"# Current Extraction (may be partial)\n{json.dumps(payload, ensure_ascii=True)}\n\n"
            f"# Source Excerpts\n{excerpt_bundle[:18000]}\n\n"
            f"# Source Head (for terminology context)\n{text[:5000]}"
        )

    def _build_rules_text_passages(self, text: str, *, max_passages: int = 6, full_text_limit: int = 850_000) -> list[str]:
        normalized = text.replace("\r\n", "\n").replace("\r", "\n")
        if not normalized.strip():
            return []
        if len(normalized) <= full_text_limit:
            return [normalized]

        window_size = max(18_000, min(40_000, len(normalized) // max_passages))
        if len(normalized) <= window_size:
            return [normalized]

        step = max(1, (len(normalized) - window_size) // max(1, max_passages - 1))
        passages: list[str] = []
        for offset in range(0, len(normalized), step):
            passage = normalized[offset : offset + window_size].strip()
            if passage:
                passages.append(passage)
            if len(passages) >= max_passages:
                break
        if passages and passages[-1] != normalized[-window_size:].strip():
            tail = normalized[-window_size:].strip()
            if tail and tail not in passages:
                passages[-1] = tail
        deduped: list[str] = []
        seen: set[str] = set()
        for passage in passages:
            key = re.sub(r"\s+", " ", passage[:300]).strip().lower()
            if key in seen:
                continue
                seen.add(key)
                deduped.append(passage)
        return deduped[:max_passages]

    def _human_synthesis_guidance(self) -> str:
        return (
            "Synthesize like an experienced human GM editor, not a keyword parser.\n"
            "Read the passage for playable meaning, compare headings, tables, repeated examples, and surrounding context, and then choose the canonical player-facing label.\n"
            "When the source uses alternate terminology such as schools, paths, callings, roles, specializations, paradigms, disciplines, or orders, map that meaning to the closest character-creation category.\n"
            "When the source clearly frames a choice as a playable option or reusable character-creation template, include it even if the exact label is nonstandard.\n"
            "Prefer canonical player-facing labels over NPC taxonomies and flavor-only labels, but do not invent unsupported options.\n"
        )

    def _build_rules_index_prompt(self, title: str, source_excerpt: str) -> str:
        return (
            "Extract canonical character option labels from this rules text for downstream character creation.\n"
            "Return JSON only.\n"
            "Schema:\n"
            "{\n"
            '  "classes_or_jobs": [string],\n'
            '  "species_or_ancestries": [string],\n'
            '  "backgrounds": [string],\n'
            '  "key_stats": [string]\n'
            "}\n"
            "Rules:\n"
            "- Extract only explicit option names present in source text.\n"
            "- Do not invent or reskin names.\n"
            "- Make a semantic judgment about the player's build systems even if the book uses alternate labels such as schools, paths, callings, roles, paradigms, specializations, disciplines, orders, or similar.\n"
            "- Include table-of-contents entries only when they are explicit option labels (e.g., classes/jobs/species/backgrounds/stats).\n"
            "- Exclude chapter names that are not selectable options (examples: Press Start, World Creation, Prologues).\n"
            "- Prefer player-facing character option terms over NPC-only taxonomy when both appear.\n"
            "- classes_or_jobs must contain selectable player build options only.\n"
            "- species_or_ancestries must contain playable character options only; exclude generic creature categories unless the text explicitly marks them as playable.\n"
            "- backgrounds must contain reusable background/origin options or procedures only; exclude one-off sample origins and example hometown lines.\n"
            "- key_stats must contain only mechanical attributes, resources, currencies, defenses, initiative, or conditions; prefer specific names over umbrella headings.\n"
            "- Prefer body-text definitions and option lists over table-of-contents lines.\n"
            "- If a term appears only as lore, taxonomy, or setting flavor, omit it.\n"
            "- Preserve capitalization of canonical names when possible.\n"
            "- Keep each list concise and deduplicated.\n"
            "- If uncertain about an entry, omit it rather than guessing.\n"
            "- Return JSON only.\n\n"
            f"# Rulebook\n{title}\n\n"
            "# Source Passage\n"
            f"{source_excerpt[:36000]}"
        )

    def _build_rules_summary_prompt(
        self,
        title: str,
        source_packet: str,
        rules_index: dict[str, list[str]],
    ) -> str:
        anchors = self._normalize_rules_index_payload(rules_index)
        return (
            f"{self.rules_prompt}\n\n"
            "You are producing an operational GM rules reference that must be detailed enough to run real sessions.\n"
            "Write like a human GM/editor synthesizing a rulebook into a playable reference, not like a keyword extractor.\n"
            "This output is persisted to disk and used for retrieval during live play.\n"
            "Flavor, lore, examples, and setting prose are low priority unless they change legal character options or real adjudication.\n"
            "Return markdown only.\n"
            "Required structure (all sections required, use 'Unknown from provided text' when absent):\n"
            f"# Structured Rules Summary: {title}\n"
            "## Rule Scope And Source Notes\n"
            "## Core Resolution Procedure (Step-By-Step)\n"
            "## Character Creation And Advancement\n"
            "### Classes Or Jobs\n"
            "### Species Or Ancestries\n"
            "### Backgrounds Or Origins\n"
            "### Stats And Derived Values\n"
            "## Action Economy And Turn Structure\n"
            "## Combat Resolution\n"
            "## Magic, Powers, And Special Abilities\n"
            "## Equipment, Inventory, And Resources\n"
            "## Conditions, Statuses, And Damage/Healing\n"
            "## Travel, Downtime, Social, And Exploration Procedures\n"
            "## GM Adjudication Guardrails\n"
            "## Edge Cases And Rule Exceptions\n"
            "## Quick Reference Checklists\n"
            "### On A Player Action\n"
            "### On A Failed Check\n"
            "### Between Scenes\n"
            "## Open Questions / Missing Rule Text\n"
            "Priority order:\n"
            "1. Concrete body-text procedures, formulas, and rule definitions from the source packet.\n"
            "2. Exact numeric values, costs, durations, thresholds, and refresh rules.\n"
            "3. Legal character-creation constraints and canonical option names.\n"
            "4. Only then: page references, front matter, and table-of-contents context.\n"
            "Hard Rules:\n"
            "- Separate explicit rules vs inferred guidance using labels [Explicit] and [Inference].\n"
            "- Do not invent classes, species, skills, or mechanics not present in source, but do synthesize the most natural canonical playable label when the source clearly frames a character option with nonstandard terminology.\n"
            "- Preserve exact numeric values, thresholds, costs, and durations when present.\n"
            "- Prefer numbered procedures for conflict resolution, checks, turn flow, recovery, and advancement.\n"
            "- Prefer concrete procedure bullets over descriptive prose.\n"
            "- If a rule is missing, state what is missing and what data is needed.\n"
            "- Treat front matter and table-of-contents lines as locator/context aids, not as sufficient evidence when body text is available.\n"
            "- Do not mark a rule as unknown if the source packet contains body-text procedure or definitions for it.\n"
            "- In 'Classes Or Jobs', keep canonical class/job names and summarize explicit mechanical identity, class features, heroic skills, or optional powers only when the source packet states them. If the source uses alternate labels such as paths, schools, callings, or roles for a playable build track, translate that into the nearest canonical class/job framing.\n"
            "- In 'Species Or Ancestries', keep only playable character options or explicit ancestry mechanics; omit creature taxonomies unless the source explicitly marks them as playable. If the source frames heritage as an open-ended or example-based player choice, synthesize that clearly instead of dropping it.\n"
            "- In 'Backgrounds Or Origins', keep only reusable character-creation options or background procedures; omit one-off examples, sample characters, and lore-only flavor unless the text explicitly presents them as player-facing choices.\n"
            "- In 'Stats And Derived Values', list concrete mechanical stats, derived values, currencies, conditions, defenses, and abbreviations. Prefer specific names over umbrella headings.\n"
            "- Include conflict notes when multiple statements appear inconsistent.\n"
            "- Normalize obvious OCR/encoding artifacts and use plain ASCII punctuation where possible.\n"
            "- Keep language implementation-facing for live GM use.\n\n"
            f"# Extracted Canonical Option Anchors\n{json.dumps(anchors, ensure_ascii=True)}\n\n"
            f"# Mechanics-First Source Packet\n{source_packet[:36000]}"
        )

    def _build_character_creation_section(
        self,
        *,
        ruleset_name: str,
        ruleset_slug: str,
        sources: list[dict[str, Any]],
        merged_index: dict[str, list[str]],
        merged_summary: str,
        require_ai: bool = True,
        progress_callback: ProgressCallback = None,
    ) -> str:
        fallback = self._build_character_creation_section_fallback(
            ruleset_name=ruleset_name,
            ruleset_slug=ruleset_slug,
            sources=sources,
            merged_index=merged_index,
            merged_summary=merged_summary,
        )
        if require_ai and not self.provider:
            reason = self.provider_error or "AI provider is required for character-creation synthesis."
            raise RuntimeError(reason)
        if not self.provider:
            self.logger.info("character creation synthesis fallback used: ruleset=%s", ruleset_slug)
            return fallback

        source_packet = self._build_character_creation_source_packet(
            ruleset_name=ruleset_name,
            ruleset_slug=ruleset_slug,
            sources=sources,
            merged_index=merged_index,
            merged_summary=merged_summary,
        )
        prompt = self._build_character_creation_synthesis_prompt(
            ruleset_name=ruleset_name,
            source_packet=source_packet,
            merged_index=merged_index,
        )
        raw = self._complete(prompt).strip()
        if not raw:
            if require_ai:
                reason = self.provider_error or "AI character-creation synthesizer returned empty output."
                raise RuntimeError(reason)
            self.logger.warning("character creation synthesis empty output, using fallback: ruleset=%s", ruleset_slug)
            return fallback
        candidate = self._strip_code_fence(raw)
        if "## Character Creation And Advancement" not in candidate:
            candidate = f"## Character Creation And Advancement\n\n{candidate}"
        candidate = self._ensure_character_creation_structure(
            ruleset_name=ruleset_name,
            candidate=candidate,
            source_packet=source_packet,
        )
        self.logger.info(
            "character creation synthesis complete: ruleset=%s chars=%s",
            ruleset_slug,
            len(candidate),
        )
        return candidate.strip() + "\n"

    def _build_character_creation_section_fallback(
        self,
        *,
        ruleset_name: str,
        ruleset_slug: str,
        sources: list[dict[str, Any]],
        merged_index: dict[str, list[str]],
        merged_summary: str,
    ) -> str:
        anchors = self._normalize_rules_index_payload(merged_index)
        lines = [f"## Character Creation And Advancement", "", f"- Ruleset: {ruleset_name} [{ruleset_slug}]"]
        lines.append("")
        lines.append("### Character Creation Flow")
        lines.extend(["- Unknown from provided text."])
        lines.append("")
        lines.append("### Classes Or Jobs")
        lines.extend([f"- {item}" for item in anchors.get("classes_or_jobs", [])] or ["- Unknown from provided text."])
        lines.append("")
        lines.append("### Species Or Ancestries")
        lines.extend(
            [f"- {item}" for item in anchors.get("species_or_ancestries", [])] or ["- Unknown from provided text."]
        )
        lines.append("")
        lines.append("### Backgrounds Or Origins")
        lines.extend([f"- {item}" for item in anchors.get("backgrounds", [])] or ["- Unknown from provided text."])
        lines.append("")
        lines.append("### Stats And Derived Values")
        lines.extend([f"- {item}" for item in anchors.get("key_stats", [])] or ["- Unknown from provided text."])
        lines.append("")
        lines.append("### Advancement And Mastery")
        lines.extend(
            [
                "- Unknown from provided text.",
                "- Use the detailed source summary and per-book notes for exact leveling or mastery steps.",
            ]
        )
        lines.append("")
        lines.append("### Synthesis Notes")
        lines.extend(
            [
                "- Fallback synthesis used because no AI provider was available.",
                f"- Source books inspected: {len(sources)}.",
                f"- Summary context length: {len(merged_summary)} characters.",
            ]
        )
        return "\n".join(lines).strip() + "\n"

    def _build_character_creation_source_packet(
        self,
        *,
        ruleset_name: str,
        ruleset_slug: str,
        sources: list[dict[str, Any]],
        merged_index: dict[str, list[str]],
        merged_summary: str,
    ) -> str:
        anchors = self._normalize_rules_index_payload(merged_index)
        role_tokens = [item.lower() for item in anchors.get("classes_or_jobs", [])[:12]]
        ancestry_tokens = [item.lower() for item in anchors.get("species_or_ancestries", [])[:12]]
        background_tokens = [item.lower() for item in anchors.get("backgrounds", [])[:12]]
        section_specs = [
            (
                "Core Character Procedure",
                [
                    "characters are normally created",
                    "create your character",
                    "create your character's identity",
                    "choose or create your character's theme",
                    "choose or create your character's origin",
                    "choose two or three classes",
                    "choose two or three starting classes",
                    "calculate your starting hit points",
                    "starting budget of 500 zenit",
                    "describe your character and choose their name and pronouns",
                ],
            ),
            (
                "Advancement And Mastery",
                [
                    "experience and levels",
                    "optional advancement rules",
                    "putting levels in character classes",
                    "mastering a class",
                    "heroic skills",
                    "advancement",
                    "levels",
                    "level up",
                    "experience points",
                    "gain a new character level",
                    "you may only gain one level per session",
                    "more than ten levels in a class",
                    "more than three non-mastered classes",
                    "more than three non-masterized classes",
                    "increasing your attributes",
                    "increase your maximum hit points and mind points",
                ],
            ),
            (
                "Character Creation Flow",
                [
                    "character creation",
                    "choose your character",
                    "choose two or three starting classes",
                    "select a species",
                    "choose or create your origin",
                    "classic characters",
                    "group creation",
                    "world creation",
                    "starting characters",
                ],
            ),
            (
                "Classes Or Jobs",
                [
                    "classes and skills",
                    "class skills",
                    "character classes",
                    "starting classes",
                    "mastering a class",
                    "putting levels in character classes",
                    "heroic skills",
                    "free benefits",
                    "every class provides",
                    "level 5",
                ]
                + role_tokens,
            ),
            (
                "Species Or Ancestries",
                [
                    "species",
                    "ancestry",
                    "heritage",
                    "fantasy species",
                    "npc species",
                    "select a species",
                    "species and heritage",
                    "playable species",
                ]
                + ancestry_tokens,
            ),
            (
                "Backgrounds Or Origins",
                [
                    "origin",
                    "background",
                    "identity",
                    "theme",
                    "classic characters",
                    "choose or create your origin",
                    "choose your background",
                    "choose or create your identity",
                    "choose or create your theme",
                    "bonds",
                ]
                + background_tokens,
            ),
            (
                "Stats And Derived Values",
                [
                    "hit points",
                    "mind points",
                    "inventory points",
                    "defense",
                    "magic defense",
                    "initiative",
                    "attributes",
                    "calculate your starting hit points",
                    "calculate your defense",
                    "calculate your inventory points",
                    "calculate your initiative",
                    "hit points and mind points",
                    "increase your maximum hit points and mind points",
                    "initiative modifier",
                    "base die size",
                    "starting equipment",
                ],
            ),
        ]
        parts = [
            "## Character Creation And Advancement",
            f"- Ruleset: {ruleset_name} [{ruleset_slug}]",
            "- This section is a dedicated human-style synthesis of playable character creation and advancement rules.",
            "- Prefer the practical character-sheet wording a GM would hand to a player.",
            "- If the source uses nonstandard labels like schools, paths, callings, roles, specializations, or paradigms, map them to the nearest playable category instead of dropping them.",
            "- If the book presents examples that clearly behave like playable ancestry or class choices, synthesize them as such and note the evidence basis.",
            "- Reconstruct the step order directly from the packet when the source includes a numbered character-creation sequence.",
            "- When the packet includes explicit starting-resource or level-up guidance, write it as a concrete player-facing rule instead of leaving it as a vague placeholder.",
            "- Do not collapse explicit character-creation procedures into general summary prose; keep step-by-step instructions when they are present.",
        ]
        formula_anchor_specs = [
            (
                "Core Character Resources",
                [
                    "your maximum hit points are equal to your total character level + five times your",
                    "your maximum mind points are equal to your total character level + five times your",
                    "your character begins the game with full hit points and mind points",
                ],
            ),
            (
                "Inventory And Starting Wealth",
                [
                    "your maximum inventory points are equal to 6",
                    "your character begins the game with full inventory points",
                    "starting budget of 500 zenit",
                ],
            ),
            (
                "Defense And Initiative",
                [
                    "your defense is equal to your current dexterity die size",
                    "your magic defense is equal to your current insight die size",
                    "your initiative modifier is equal to 0",
                    "your defenses will be further influenced by the armor and shields you are wearing",
                    "your initiative modifier will also be influenced by your choice of armor",
                ],
            ),
            (
                "Level Advancement Benefits",
                [
                    "if you just reached level 20 or 40, choose one of your attributes and increase its base die size by one step",
                    "increase your maximum hit points and mind points by one point each",
                    "you may only gain one level per session",
                ],
            ),
            (
                "Level 20 And 40 Attribute Increase",
                [
                    "if you just reached level 20 or 40, choose one of your attributes and increase its base die size by one step",
                    "up to a maximum of d12",
                    "increasing your attributes",
                ],
            ),
        ]
        for source in sources[:20]:
            source_slug = str(source.get("source_slug") or "source")
            source_name = str(source.get("display_name") or source_slug).strip() or source_slug
            raw_text = str(source.get("raw_text") or "")
            lines = raw_text.replace("\r\n", "\n").replace("\r", "\n").splitlines()
            for label, triggers in formula_anchor_specs:
                excerpts = self._collect_excerpt_windows(lines, triggers, limit=1, before=8, after=32, max_chars=3000)
                if excerpts:
                    parts.append(f"## Direct Formula Anchor: {label} ({source_name})\n" + "\n\n---\n\n".join(excerpts))
        if merged_summary.strip():
            parts.append("## Summary Context\n" + merged_summary[:3500])
        if anchors:
            parts.append("## Canonical Option Anchors\n" + json.dumps(anchors, ensure_ascii=True, indent=2))
        for source in sources[:20]:
            source_slug = str(source.get("source_slug") or "source")
            source_name = str(source.get("display_name") or source_slug).strip() or source_slug
            raw_text = str(source.get("raw_text") or "")
            lines = raw_text.replace("\r\n", "\n").replace("\r", "\n").splitlines()
            direct_anchor_specs = [
                (
                    "Starting Character Procedure",
                    [
                        "characters are normally created at level 5",
                        "choose two or three classes and distribute your initial five levels among them",
                        "calculate your starting hit points, mind points, inventory points, defense, magic defense, and initiative modifier",
                        "use a starting budget of 500 zenit to purchase equipment",
                        "select a species such as dwarf, elf, saurian, half-dragon, or anything that would make sense in your world",
                        "your character's species and heritage has no mechanical impact unless you want it to",
                    ],
                ),
                (
                    "Experience And Levels",
                    [
                        "starting characters enter the game at level 5",
                        "if you have 10 or more experience points, you must spend ten of those points and increase your character level by one",
                        "you may only gain one level per session",
                        "you may never have more than ten levels in a class",
                        "you can never have more than three non-mastered classes",
                        "increase your maximum hit points and mind points by one point each",
                    ],
                ),
            ]
            for label, triggers in direct_anchor_specs:
                excerpts = self._collect_excerpt_windows(lines, triggers, limit=1, before=10, after=50, max_chars=2600)
                if excerpts:
                    parts.append(f"## Direct Anchor: {label} ({source_name})\n" + "\n\n---\n\n".join(excerpts))
            snippets: list[str] = []
            for label, triggers in section_specs:
                excerpts = self._collect_excerpt_windows(lines, triggers, limit=3, before=8, after=42, max_chars=4200)
                if excerpts:
                    snippets.append(f"### {label}\n" + "\n\n---\n\n".join(excerpts))
            if snippets:
                parts.append(f"## Source: {source_name} ({source_slug})\n" + "\n\n".join(snippets))
        packet = "\n\n".join(part for part in parts if part.strip())
        return packet[:52000]

    def _build_character_creation_synthesis_prompt(
        self,
        *,
        ruleset_name: str,
        source_packet: str,
        merged_index: dict[str, list[str]],
    ) -> str:
        anchors = self._normalize_rules_index_payload(merged_index)
        return (
            "Synthesize the character creation and advancement rules like an experienced human GM/editor.\n"
            "Return markdown only.\n"
            "Required structure:\n"
            "## Character Creation And Advancement\n"
            "### Character Creation Flow\n"
            "### Classes Or Jobs\n"
            "### Species Or Ancestries\n"
            "### Backgrounds Or Origins\n"
            "### Stats And Derived Values\n"
            "### Advancement And Mastery\n"
            "### Synthesis Notes\n"
            "Rules:\n"
            "- This is a dedicated synthesis pass, not a keyword extraction pass.\n"
            "- Use the source packet to infer the playable character-creation model a human GM would write on a table reference.\n"
            "- If the source uses alternate labels such as schools, paths, callings, roles, specializations, paradigms, disciplines, or orders, map that meaning to the nearest playable category instead of dropping it.\n"
            "- If the source presents obvious example species, heritages, or class tracks in the character-creation context, synthesize them as playable options and note the evidence basis.\n"
            "- Prefer concrete, player-facing rules over lore and chapter prose.\n"
            "- Preserve exact numbers, limits, and conditions when present.\n"
            "- Treat the Direct Formula Anchor sections in the source packet as authoritative evidence for starting resources, derived values, and advancement thresholds; do not downgrade those values to unknown when the anchors are present.\n"
            "- If the packet includes the Core Character Resources, Inventory And Starting Wealth, Defense And Initiative, Level Advancement Benefits, or Level 20 And 40 Attribute Increase anchors, restate the formula or rule directly in the output instead of summarizing around it.\n"
            "- When a direct formula anchor and a broader summary disagree, prefer the direct formula anchor and note the conflict in Synthesis Notes.\n"
            "- If the packet includes a numbered step list for starting characters, reconstruct that sequence in order and keep the rules tied to each step.\n"
            "- If the packet contains explicit starting-resource or level-up instructions, state them directly instead of downgrading them to a generic unknown.\n"
            "- Use the detailed source packet to fill derived values, starting resources, class limits, and advancement thresholds when the packet explicitly contains them.\n"
            "- Do not invent mechanics that are not supported by the source packet.\n"
            "- If a rule is uncertain, say so directly in Synthesis Notes.\n"
            "- Keep the section useful as a character-builder reference.\n\n"
            f"# Ruleset\n{ruleset_name}\n\n"
            f"# Canonical Option Anchors\n{json.dumps(anchors, ensure_ascii=True)}\n\n"
            f"# Source Packet\n{source_packet}"
        )

    def _ensure_character_creation_structure(
        self,
        *,
        ruleset_name: str,
        candidate: str,
        source_packet: str,
    ) -> str:
        body = candidate.strip()
        required_headings = [
            "## Character Creation And Advancement",
            "### Character Creation Flow",
            "### Classes Or Jobs",
            "### Species Or Ancestries",
            "### Backgrounds Or Origins",
            "### Stats And Derived Values",
            "### Advancement And Mastery",
            "### Synthesis Notes",
        ]
        missing = [heading for heading in required_headings if heading not in body]
        if missing and self.provider:
            repair_prompt = (
                "Repair this character-creation synthesis so it matches the required structure while preserving source-grounded mechanics.\n"
                "Return markdown only.\n"
                "Rules:\n"
                "- Prefer playable character-creation options and exact numbers over flavor.\n"
                "- If a source clearly frames a playable choice with nonstandard terminology, synthesize the natural canonical label.\n"
                "- Keep the result useful for a character builder and a GM reference.\n"
                "- Preserve the numbered starting-character procedure when the source packet contains it.\n"
                "- Do not mark starting resources or advancement thresholds as unknown when the source packet explicitly states them.\n"
                "- Do not invent unsupported mechanics.\n"
                "- Normalize obvious OCR/encoding artifacts.\n"
                "Missing headings:\n"
                + "\n".join(f"- {heading}" for heading in missing[:40])
                + "\n\n"
                f"# Ruleset\n{ruleset_name}\n\n"
                f"# Current Draft\n{body[:22000]}\n\n"
                f"# Source Packet\n{source_packet[:22000]}"
            )
            repaired_raw = self._complete(repair_prompt).strip()
            if repaired_raw:
                repaired = self._strip_code_fence(repaired_raw).strip()
                if repaired:
                    body = repaired
                    missing = [heading for heading in required_headings if heading not in body]
        for heading in missing:
            body += f"\n\n{heading}\nUnknown from provided text.\n"
        return body.strip()

    def _replace_markdown_section(self, body: str, heading: str, replacement_section: str) -> str:
        text = body.strip()
        replacement = replacement_section.strip()
        if not text:
            return replacement + "\n"
        if heading not in text:
            return text + "\n\n" + replacement + "\n"
        pattern = re.compile(rf"(?ms)^{re.escape(heading)}\n.*?(?=^## |\Z)")
        if pattern.search(text):
            text = pattern.sub(replacement + "\n", text, count=1)
        else:
            text = text + "\n\n" + replacement + "\n"
        return text.strip() + "\n"

    def _ensure_rules_summary_structure(self, title: str, candidate: str, source_text: str) -> str:
        required_headings = [
            "## Rule Scope And Source Notes",
            "## Core Resolution Procedure (Step-By-Step)",
            "## Character Creation And Advancement",
            "### Classes Or Jobs",
            "### Species Or Ancestries",
            "### Backgrounds Or Origins",
            "### Stats And Derived Values",
            "## Action Economy And Turn Structure",
            "## Combat Resolution",
            "## Magic, Powers, And Special Abilities",
            "## Equipment, Inventory, And Resources",
            "## Conditions, Statuses, And Damage/Healing",
            "## Travel, Downtime, Social, And Exploration Procedures",
            "## GM Adjudication Guardrails",
            "## Edge Cases And Rule Exceptions",
            "## Quick Reference Checklists",
            "### On A Player Action",
            "### On A Failed Check",
            "### Between Scenes",
            "## Open Questions / Missing Rule Text",
        ]
        body = candidate.strip()
        missing = [heading for heading in required_headings if heading not in body]
        if missing and self.provider:
            repair_prompt = (
                "Repair this rules summary so it matches the required structure while preserving source-grounded mechanics.\n"
                "Return markdown only.\n"
                "Hard Rules:\n"
                "- Prioritize concrete rules procedures, numbers, and legal character options over flavor text.\n"
                "- Use the mechanics source packet to fill headings when body-text evidence exists there.\n"
                "- Treat table-of-contents lines as weak evidence unless body text is absent.\n"
                "- Keep [Explicit] and [Inference] labels intact.\n"
                "- Normalize obvious OCR/encoding artifacts and use plain ASCII punctuation where possible.\n"
                "Missing headings:\n"
                + "\n".join(f"- {heading}" for heading in missing[:40])
                + "\n\n"
                f"# Summary Title\n{title}\n\n"
                f"# Current Summary Draft\n{body[:22000]}\n\n"
                f"# Mechanics Source Packet\n{source_text[:22000]}"
            )
            repaired_raw = self._complete(repair_prompt).strip()
            if repaired_raw:
                repaired = self._strip_code_fence(repaired_raw).strip()
                if repaired:
                    if "# Structured Rules Summary" not in repaired:
                        repaired = f"# Structured Rules Summary: {title}\n\n{repaired}"
                    body = repaired
                    missing = [heading for heading in required_headings if heading not in body]
        for heading in missing:
            body += f"\n\n{heading}\nUnknown from provided text.\n"
        return body.strip()

    def _build_rules_summary_source_packet(
        self,
        title: str,
        text: str,
        rules_index: dict[str, list[str]] | None = None,
    ) -> str:
        normalized = text.replace("\r\n", "\n").replace("\r", "\n")
        if not normalized.strip():
            return ""

        lines = normalized.splitlines()
        anchors = self._normalize_rules_index_payload(rules_index or {})
        role_tokens = [item.lower() for item in anchors.get("classes_or_jobs", [])[:8]]
        ancestry_tokens = [item.lower() for item in anchors.get("species_or_ancestries", [])[:8]]
        section_specs = [
            (
                "Character Creation And Advancement",
                [
                    "character creation",
                    "characters are normally created",
                    "group creation",
                    "world creation",
                    "experience and levels",
                    "optional advancement rules",
                    "heroic skills",
                    "background",
                    "origin",
                    "choose two or three classes",
                    "calculate your starting hit points",
                    "gain a new character level",
                    "starting characters enter the game at level 5",
                    "select a species such as",
                    "species and heritage has no mechanical impact",
                ]
                + role_tokens
                + ancestry_tokens,
            ),
            (
                "Checks And Core Resolution",
                [
                    "checks",
                    "performing an attribute check",
                    "critical success",
                    "fumble",
                    "opportunities",
                    "difficulty levels",
                    "situational modifiers",
                    "opposed checks",
                    "group checks",
                    "open checks",
                ],
            ),
            (
                "Attributes Stats And Resources",
                [
                    "attributes",
                    "dexterity",
                    "insight",
                    "willpower",
                    "hit points",
                    "mind points",
                    "inventory points",
                    "fabula points",
                    "ultima points",
                    "defense",
                    "magic defense",
                    "initiative",
                ],
            ),
            (
                "Conflict Turn Structure And Actions",
                [
                    "conflict scenes",
                    "structure of a conflict",
                    "initiative",
                    "rounds and turns",
                    "space and distances",
                    "actions",
                    "attack",
                    "guard",
                    "hinder",
                    "inventory",
                    "objective",
                    "spell",
                    "study",
                    "skill",
                    "teamwork",
                ],
            ),
            (
                "Damage Recovery And Conditions",
                [
                    "damage",
                    "improvising damage",
                    "status effects",
                    "conditions",
                    "0 hit points",
                    "resting",
                    "surrendering",
                    "sacrifice",
                ],
            ),
            (
                "Magic Powers And Special Systems",
                [
                    "magic",
                    "spells",
                    "rituals",
                    "rituals during conflicts",
                    "arcana",
                    "summons",
                    "zero powers",
                    "quirks",
                    "magic 2.0",
                    "soul network",
                ],
            ),
            (
                "Equipment Inventory And Projects",
                [
                    "economy and items",
                    "services and transports",
                    "equipment",
                    "martial items",
                    "basic weapons",
                    "basic armors",
                    "projects",
                    "custom weapons",
                    "rare items",
                    "artifacts",
                    "technology",
                    "cybernetics",
                ],
            ),
            (
                "Travel Exploration And GM Guidance",
                [
                    "journeys and travels",
                    "dangers",
                    "discoveries",
                    "dungeons",
                    "vehicle-scale battles",
                    "group vehicle",
                    "space travel",
                    "the game master",
                    "the game master's role",
                    "villains",
                    "rewards",
                    "art of villains",
                ],
            ),
        ]

        parts = [
            f"# Mechanics-First Source Packet\nRulebook: {title}",
            "Use body-text excerpts as higher priority than front matter and table-of-contents lines when both are present.",
        ]
        formula_specs = [
            (
                "Core Character Resources",
                [
                    "your maximum hit points are equal to your total character level + five times your",
                    "your maximum mind points are equal to your total character level + five times your",
                    "your character begins the game with full hit points and mind points",
                ],
            ),
            (
                "Inventory And Starting Wealth",
                [
                    "your maximum inventory points are equal to 6",
                    "your character begins the game with full inventory points",
                    "starting budget of 500 zenit",
                ],
            ),
            (
                "Defense And Initiative",
                [
                    "your defense is equal to your current dexterity die size",
                    "your magic defense is equal to your current insight die size",
                    "your initiative modifier is equal to 0",
                    "your defenses will be further influenced by the armor and shields you are wearing",
                    "your initiative modifier will also be influenced by your choice of armor",
                ],
            ),
            (
                "Level Advancement Benefits",
                [
                    "if you just reached level 20 or 40, choose one of your attributes and increase its base die size by one step",
                    "increase your maximum hit points and mind points by one point each",
                    "you may only gain one level per session",
                ],
            ),
            (
                "Level 20 And 40 Attribute Increase",
                [
                    "if you just reached level 20 or 40, choose one of your attributes and increase its base die size by one step",
                    "up to a maximum of d12",
                    "increasing your attributes",
                ],
            ),
        ]
        for label, triggers in formula_specs:
            snippets = self._collect_excerpt_windows(lines, triggers, limit=1, before=6, after=20, max_chars=2200)
            if snippets:
                parts.append(f"## Excerpt Group: {label}\n" + "\n\n---\n\n".join(snippets))
        head = normalized[:5000].strip()
        if head:
            parts.append("## Excerpt Group: Front Matter And TOC Context\n" + head)
        if anchors:
            parts.append("## Extracted Canonical Option Anchors\n" + json.dumps(anchors, ensure_ascii=True, indent=2))
        for label, triggers in section_specs:
            snippets = self._collect_excerpt_windows(lines, triggers, limit=2, before=4, after=28, max_chars=2800)
            if snippets:
                parts.append(f"## Excerpt Group: {label}\n" + "\n\n---\n\n".join(snippets))
        if len(normalized) > 24000:
            tail = normalized[-3500:].strip()
            if tail:
                parts.append("## Excerpt Group: Late Book Context\n" + tail)
        packet = "\n\n".join(part for part in parts if part.strip())
        return packet[:42000]

    def _collect_excerpt_windows(
        self,
        lines: list[str],
        triggers: list[str],
        *,
        limit: int,
        before: int,
        after: int,
        max_chars: int,
    ) -> list[str]:
        lowered_triggers = [trigger.strip().lower() for trigger in triggers if trigger.strip()]
        if not lowered_triggers:
            return []
        candidates: list[tuple[int, int, str]] = []
        for index, raw_line in enumerate(lines):
            lowered = raw_line.strip().lower()
            if not lowered:
                continue
            if not any(trigger in lowered for trigger in lowered_triggers):
                continue
            start = max(0, index - before)
            end = min(len(lines), index + after)
            snippet = "\n".join(lines[start:end]).strip()
            if len(snippet) < 80:
                continue
            line_score = 0
            line_text = raw_line.strip()
            if len(line_text) >= 18:
                line_score += 1
            if not re.search(r"\.{2,}\s*\d{1,4}\s*$", line_text):
                line_score += 4
            if re.search(r"[a-z]", line_text):
                line_score += 2
            if any(char in line_text for char in [":", ";", ","]):
                line_score += 1
            body_followup = "\n".join(lines[index : min(len(lines), index + 8)])
            if len(re.findall(r"[a-z]{3,}", body_followup)) >= 20:
                line_score += 3
            candidates.append((line_score, index, snippet[:max_chars]))
        candidates.sort(key=lambda item: (-item[0], item[1]))
        snippets: list[str] = []
        seen: set[str] = set()
        for _, _, snippet in candidates:
            key = re.sub(r"\s+", " ", snippet[:240]).strip().lower()
            if key in seen:
                continue
            seen.add(key)
            snippets.append(snippet)
            if len(snippets) >= limit:
                break
        return snippets

    def _resolve_rulebook_identity(self, source_stem: str, source_text: str) -> dict[str, str]:
        default_display = self._default_rulebook_display_name(source_stem)
        default_slug = slugify(default_display)
        if not self.provider:
            return {"display_name": default_display, "slug": default_slug}

        prompt = (
            "Create a concise artifact identity for this rulebook. Return JSON only.\n"
            "Schema:\n"
            "{\n"
            '  "display_name": string,\n'
            '  "artifact_slug": string\n'
            "}\n"
            "Rules:\n"
            "- display_name should be 2-8 words and practical for a GM file list.\n"
            "- artifact_slug should be lowercase, hyphenated, and <= 80 chars.\n"
            "- Avoid long hashes, ISBN strings, and scanner/source suffix noise.\n"
            "- Preserve enough uniqueness to distinguish books in the same system.\n"
            "- Return JSON only.\n\n"
            f"# Source Filename Stem\n{source_stem}\n\n"
            f"# Source Excerpt\n{source_text[:5000]}"
        )
        raw = self._complete(prompt).strip()
        parsed = self._extract_json(raw)
        if not parsed:
            return {"display_name": default_display, "slug": default_slug}

        display_name = str(parsed.get("display_name", "")).strip() or default_display
        if len(display_name) > 96:
            display_name = display_name[:96].strip()
        artifact_slug = self._sanitize_artifact_slug(str(parsed.get("artifact_slug", "")).strip())
        if not artifact_slug:
            artifact_slug = slugify(display_name or default_display)
        return {"display_name": display_name, "slug": artifact_slug}

    def _reserve_rulebook_slug(self, candidate_slug: str) -> str:
        base_slug = self._sanitize_artifact_slug(candidate_slug) or "rulebook"
        slug = base_slug
        index = 2
        while self._rulebook_slug_exists(slug):
            slug = f"{base_slug}-{index}"
            index += 1
        return slug

    def _rulebook_slug_exists(self, slug: str) -> bool:
        checks = [
            self.repository.ruleset_path(slug),
            self.repository.rulebooks_dir / f"{slug}.md",
            self.repository.processed_rules_dir / f"{slug}.summary.md",
            self.repository.processed_rules_dir / f"{slug}.chunks.json",
            self.repository.processed_rules_dir / f"{slug}.index.json",
            self.repository.processed_rules_dir / f"{slug}.options.md",
        ]
        return any(path.exists() for path in checks)

    def _sanitize_artifact_slug(self, value: str) -> str:
        token = value.strip().lower()
        if not token:
            return ""
        token = re.sub(r"[^a-z0-9-]+", "-", token)
        token = re.sub(r"-{2,}", "-", token).strip("-")
        if not token:
            return ""
        if len(token) > 80:
            token = token[:80].strip("-")
        return token

    def _default_rulebook_display_name(self, source_stem: str) -> str:
        cleaned = source_stem.replace("_", " ")
        cleaned = re.sub(r"\b(anna['’]s archive|archive|scan|ocr)\b", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\b\d{9,}\b", "", cleaned)
        cleaned = re.sub(r"-{2,}", "-", cleaned)
        cleaned = re.sub(r"\s{2,}", " ", cleaned).strip(" -")
        if not cleaned:
            cleaned = source_stem.strip() or "Rulebook"
        if len(cleaned) > 96:
            cleaned = cleaned[:96].strip()
        return cleaned

    def _build_ruleset_compendium_prompt(self, campaign_slug: str, sources: list[dict[str, Any]]) -> str:
        return (
            "You are generating a merged campaign ruleset compendium from multiple rulebooks.\n"
            "Return markdown only.\n"
            "Required structure:\n"
            "# Campaign Ruleset Compendium\n"
            "## Scope And Sources\n"
            "## Rulebook Precedence And Merge Policy\n"
            "## Character Creation Constraints\n"
            "## Core Resolution Procedures\n"
            "## Action Economy And Turn Structure\n"
            "## Combat And Conflict\n"
            "## Resource And Progression Rules\n"
            "## GM Adjudication Guardrails\n"
            "## Conflicts And Ambiguities Across Sources\n"
            "## Canonical Character Options (Do Not Rename)\n"
            "## Operational Turn Checklist\n"
            "Rules:\n"
            "- Base content strictly on provided source summaries and indexes.\n"
            "- Do not invent mechanics not supported by sources.\n"
            "- Tag source-specific statements with [source:<rulebook_slug>] when helpful.\n"
            "- If sources conflict, do not hide it; list a conflict and a safe default adjudication.\n"
            "- Keep output practical for running play at the table.\n\n"
            f"# Campaign Slug\n{campaign_slug}\n\n"
            f"# Source Summaries And Indexes\n{json.dumps(sources, ensure_ascii=True)}"
        )

    def _merge_rules_index_result(self, merged: dict[str, list[str]], payload: dict[str, Any]) -> None:
        for key in ["classes_or_jobs", "species_or_ancestries", "backgrounds", "key_stats"]:
            values = payload.get(key, [])
            if not isinstance(values, list):
                continue
            seen = {item.lower() for item in merged.get(key, [])}
            for item in values:
                token = str(item).strip()
                if not token:
                    continue
                lowered = token.lower()
                if lowered in seen:
                    continue
                seen.add(lowered)
                merged.setdefault(key, []).append(token)
                if len(merged[key]) >= 60:
                    break

    def _build_option_candidate_lines(self, text: str, limit: int = 200) -> list[str]:
        lines = text.replace("\r\n", "\n").replace("\r", "\n").splitlines()
        output: list[str] = []
        seen: set[str] = set()
        trigger_tokens = [
            "class",
            "job",
            "archetype",
            "species",
            "ancestry",
            "race",
            "lineage",
            "heritage",
            "background",
            "attribute",
            "stat",
            "points",
            "resource",
            "resources",
            "defense",
            "initiative",
            "status",
            "statuses",
            "condition",
            "conditions",
            "hp",
            "mp",
            "ip",
        ]
        for raw_line in lines:
            line = raw_line.strip()
            if not line:
                continue
            cleaned = re.sub(r"^[-*\u2022]\s*", "", line)
            cleaned = re.sub(r"^\d+[.)]\s*", "", cleaned).strip("`*_ ")
            if not cleaned:
                continue
            lowered = cleaned.lower()
            if not any(token in lowered for token in trigger_tokens):
                continue
            if len(cleaned) > 140:
                continue
            key = re.sub(r"\s+", " ", cleaned).strip().lower()
            if key in seen:
                continue
            seen.add(key)
            output.append(cleaned)
            if len(output) >= limit:
                break
        return output

    def _extract_toc_candidate_titles(self, text: str, limit: int = 200) -> list[str]:
        normalized = text.replace("\r\n", "\n").replace("\r", "\n")
        if not normalized.strip():
            return []
        toc_pattern = re.compile(
            r"^\s*([A-Z][A-Za-z0-9'&,\-\/ ]{2,80}?)\s*(?:\.{2,}|\s{2,})\s*(\d{1,4})\s*$"
        )
        block_markers = [
            "table of contents",
            "contents",
            "press start",
            "character creation",
            "character classes",
            "classes",
            "species",
            "ancestry",
            "background",
        ]
        output: list[str] = []
        seen: set[str] = set()
        in_contents_zone = False
        lines = normalized.splitlines()
        for index, raw_line in enumerate(lines):
            line = raw_line.strip()
            if not line:
                continue
            lowered = line.lower()
            if any(marker in lowered for marker in block_markers):
                in_contents_zone = True
            if in_contents_zone and line.startswith("#"):
                in_contents_zone = False
            match = toc_pattern.match(line)
            if not match:
                continue
            title = re.sub(r"\s{2,}", " ", match.group(1)).strip(" -:\t")
            if not title:
                continue
            # Prefer character option-like labels and nearby context around contents blocks.
            keep = in_contents_zone or any(
                token in title.lower()
                for token in ["class", "job", "arcanist", "weaponmaster", "species", "ancestry", "background", "race"]
            )
            if not keep and index > 0:
                prev = lines[index - 1].strip().lower()
                keep = any(token in prev for token in ["class", "job", "species", "ancestry", "background", "character"])
            if not keep:
                continue
            key = title.lower()
            if key in seen:
                continue
            seen.add(key)
            output.append(title)
            if len(output) >= limit:
                break
        return output

    def _merge_candidate_lines(self, primary: list[str], secondary: list[str], limit: int = 320) -> list[str]:
        merged: list[str] = []
        seen: set[str] = set()
        for source in [primary, secondary]:
            for item in source:
                token = str(item).strip()
                if not token:
                    continue
                key = token.lower()
                if key in seen:
                    continue
                seen.add(key)
                merged.append(token)
                if len(merged) >= limit:
                    return merged
        return merged

    def _short_provider_excerpt(self, text: str, limit: int = 260) -> str:
        compact = re.sub(r"\s+", " ", text).strip()
        return compact[:limit]

    def _append_rules_index_sections(self, summary: str, index_payload: dict[str, list[str]]) -> str:
        body = summary.strip()
        if not body:
            return summary

        mapping = [
            ("classes_or_jobs", "## Canonical Classes Or Jobs"),
            ("species_or_ancestries", "## Canonical Species Or Ancestries"),
            ("backgrounds", "## Canonical Backgrounds"),
            ("key_stats", "## Canonical Key Stats"),
        ]
        for key, heading in mapping:
            values = index_payload.get(key, [])
            if not values:
                continue
            if heading in body:
                continue
            body += "\n\n" + heading + "\n" + "\n".join(f"- {item}" for item in values[:60])
        return body

    def _merge_rules_indices(self, payloads: list[dict[str, Any]]) -> dict[str, list[str]]:
        merged: dict[str, list[str]] = {
            "classes_or_jobs": [],
            "species_or_ancestries": [],
            "backgrounds": [],
            "key_stats": [],
        }
        for payload in payloads:
            if not isinstance(payload, dict):
                continue
            self._merge_rules_index_result(merged, payload)
        return {key: value for key, value in merged.items() if value}

    def _normalize_rules_index_payload(self, payload: dict[str, Any]) -> dict[str, list[str]]:
        normalized: dict[str, list[str]] = {}
        for key in ["classes_or_jobs", "species_or_ancestries", "backgrounds", "key_stats"]:
            values = payload.get(key, [])
            if not isinstance(values, list):
                continue
            deduped: list[str] = []
            seen: set[str] = set()
            for item in values:
                token = str(item).strip()
                if not token:
                    continue
                lowered = token.lower()
                if key == "key_stats":
                    if lowered in {"bonds", "feelings"}:
                        continue
                    if lowered in {"fabula point", "fabula points"}:
                        token = "Fabula Points"
                    elif lowered == "hit points":
                        token = "HP"
                    elif lowered == "mind points":
                        token = "MP"
                    lowered = token.lower()
                if lowered in seen:
                    continue
                seen.add(lowered)
                deduped.append(token)
                if len(deduped) >= 80:
                    break
            if deduped:
                normalized[key] = deduped
        return normalized

    def _build_compendium_fallback_markdown(
        self,
        campaign_slug: str,
        merged_index: dict[str, list[str]],
        sources: list[dict[str, Any]],
    ) -> str:
        lines = ["# Campaign Ruleset Compendium", ""]
        lines.append("## Scope And Sources")
        if sources:
            lines.append(f"- Attached rulesets: {len(sources)}")
            lines.extend(f"- {item.get('rulebook_slug', 'unknown')}" for item in sources[:20])
        else:
            lines.append("- No source summaries were available.")
        lines.append("")
        lines.append("## Canonical Character Options (Do Not Rename)")
        if merged_index.get("classes_or_jobs"):
            lines.append("### Classes Or Jobs")
            lines.extend(f"- {item}" for item in merged_index["classes_or_jobs"][:60])
            lines.append("")
        if merged_index.get("species_or_ancestries"):
            lines.append("### Species Or Ancestries")
            lines.extend(f"- {item}" for item in merged_index["species_or_ancestries"][:60])
            lines.append("")
        if merged_index.get("backgrounds"):
            lines.append("### Backgrounds")
            lines.extend(f"- {item}" for item in merged_index["backgrounds"][:60])
            lines.append("")
        if merged_index.get("key_stats"):
            lines.append("### Key Stats")
            lines.extend(f"- {item}" for item in merged_index["key_stats"][:60])
            lines.append("")
        lines.append("## Notes")
        lines.append(
            f"- Generated fallback compendium for campaign '{campaign_slug}'. Re-run with AI provider for richer synthesis."
        )
        lines.append("")
        return "\n".join(lines).strip() + "\n"

    def _complete(self, prompt: str) -> str:
        if not self.provider:
            self.logger.warning("LLM completion skipped: provider not configured.")
            return ""
        first_line = prompt.splitlines()[0].strip() if prompt.splitlines() else "llm_call"
        self.logger.info("LLM completion start: headline=%s prompt_chars=%s", first_line[:120], len(prompt))
        try:
            response = self.provider.complete(prompt)
            self.logger.info("LLM completion success: headline=%s response_chars=%s", first_line[:120], len(response))
            return response
        except Exception as exc:  # pragma: no cover - provider runtime failure
            self.provider_error = str(exc)
            self.logger.exception("LLM completion failed: headline=%s error=%s", first_line[:120], exc)
            return ""

    def _load_prompt(self, filename: str) -> str:
        path = bundled_path("prompts", filename)
        if path.exists():
            return path.read_text(encoding="utf-8")
        return ""

    def _strip_code_fence(self, text: str) -> str:
        stripped = text.strip()
        if not stripped.startswith("```"):
            return stripped
        stripped = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", stripped)
        stripped = re.sub(r"\s*```$", "", stripped)
        return stripped.strip()

    def _extract_json(self, text: str) -> dict[str, Any]:
        parsed, _ = self._extract_json_with_reason(text)
        return parsed

    def _extract_json_with_reason(self, text: str) -> tuple[dict[str, Any], str]:
        if not text:
            return {}, "empty response"
        payload = self._strip_code_fence(text).strip()
        start = payload.find("{")
        end = payload.rfind("}")
        if start == -1 or end == -1 or end <= start:
            return {}, "no JSON object delimiters found"
        fragment = payload[start : end + 1]
        try:
            result = json.loads(fragment)
        except Exception as exc:
            return {}, f"JSON parse error: {exc}"
        if not isinstance(result, dict):
            return {}, "top-level JSON is not an object"
        return result, ""
