from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
from typing import Any, Callable

from PyQt5.QtCore import Qt, QThread
from PyQt5.QtWidgets import (
    QApplication,
    QComboBox,
    QCheckBox,
    QFileDialog,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QProgressDialog,
    QPushButton,
    QScrollArea,
    QSplitter,
    QTabWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from app.core.app_logging import get_logger, log_file_path
from app.core.config import AppSettings, ProviderSettings, load_settings, save_settings
from app.core.character_builder import suggested_system_fields
from app.core.models import utc_now
from app.core.paths import project_root, user_root
from app.core.system_profiles import list_systems, load_system_pack
from app.gm.authoring import AuthoringService
from app.gm.session import SessionService
from app.gm.world_builder import CampaignBuilderService
from app.ingest.service import IngestService
from app.llm.providers import create_provider, find_codex_executable, get_provider_record
from app.storage.repository import Repository, slugify
from app.gui.task_runner import TaskWorker


ROOT = project_root()


def parse_list(raw: str) -> list[str]:
    return [item.strip() for item in raw.split(",") if item.strip()]


def parse_mapping(raw: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for chunk in [item.strip() for item in raw.split(",") if item.strip()]:
        if "=" not in chunk:
            continue
        key, value = chunk.split("=", 1)
        result[key.strip()] = value.strip()
    return result


def reasoning_display_value(value: str) -> str:
    token = " ".join(value.strip().lower().replace("-", " ").replace("_", " ").split())
    if not token or token == "auto":
        return "auto"
    if token == "xhigh":
        return "very high"
    return token


def reasoning_storage_value(value: str) -> str:
    token = " ".join(value.strip().lower().replace("-", " ").replace("_", " ").split())
    if not token or token == "auto":
        return ""
    if token == "very high":
        return "xhigh"
    return token


class TabletopMasterWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.logger = get_logger("gui.pyqt")
        self.settings = load_settings(ROOT)
        self.repository = Repository(self.settings.data_dir)
        self.ingest_service = IngestService(self.repository, root=ROOT, settings=self.settings)
        self.session_service = SessionService(ROOT, self.settings, self.repository)
        self.campaign_builder = CampaignBuilderService(ROOT, self.settings, self.repository)
        self.authoring_service = AuthoringService(ROOT, self.settings, self.repository)
        self.logger.info(
            "Window init: data_dir=%s provider=%s model=%s",
            self.settings.data_dir,
            self.settings.provider.name,
            self.settings.provider.model,
        )

        self.active_campaign_slug: str | None = None
        self.active_module_slug: str | None = None
        self.selected_rulebook_slug: str | None = None
        self.selected_module_browser_slug: str | None = None
        self.selected_character_id: str | None = None
        self.selected_house_rule_id: str | None = None
        self.selected_record_ref: tuple[str, str] | None = None
        self.role_option_details: dict[str, str] = {}
        self.species_option_details: dict[str, str] = {}
        self.available_systems = list_systems()
        self._active_task_thread: QThread | None = None
        self._active_task_worker: TaskWorker | None = None
        self._active_progress_dialog: QProgressDialog | None = None

        self.setWindowTitle("Tabletop Master")
        self.resize(1650, 980)
        self._build_ui()
        self.load_settings_form()
        self.refresh_campaigns()
        self.refresh_browsers()
        self.refresh_status()
        self.log_system("Ready.")

    def _build_ui(self) -> None:
        root = QWidget()
        root_layout = QHBoxLayout(root)
        splitter = QSplitter(Qt.Horizontal)
        root_layout.addWidget(splitter)
        self.setCentralWidget(root)

        splitter.addWidget(self._build_left_panel())
        splitter.addWidget(self._build_center_panel())
        splitter.addWidget(self._build_right_panel())
        splitter.setSizes([480, 620, 550])

    def _build_left_panel(self) -> QWidget:
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        content = QWidget()
        layout = QVBoxLayout(content)

        campaigns_group, campaigns_layout = self._group("Campaigns")
        self.campaigns_list = QListWidget()
        self.campaigns_list.itemSelectionChanged.connect(self.on_campaign_selected)
        campaigns_layout.addWidget(self.campaigns_list)

        campaign_actions_row = QWidget()
        campaign_actions_layout = QHBoxLayout(campaign_actions_row)
        campaign_actions_layout.setContentsMargins(0, 0, 0, 0)
        load_campaign_btn = QPushButton("Load Selected Campaign")
        load_campaign_btn.clicked.connect(self.load_selected_campaign)
        campaign_actions_layout.addWidget(load_campaign_btn)
        delete_campaign_btn = QPushButton("Delete Selected Campaign")
        delete_campaign_btn.clicked.connect(self.delete_selected_campaign)
        campaign_actions_layout.addWidget(delete_campaign_btn)
        campaigns_layout.addWidget(campaign_actions_row)

        create_help = QLabel(
            "Build Or Update Campaign runs AI world generation. "
            "Type a concrete change in Build Campaign Chat to apply it immediately. "
            "Leave chat empty to use the guided interview flow."
        )
        create_help.setWordWrap(True)
        campaigns_layout.addWidget(create_help)

        self.campaign_name_input = QLineEdit()
        self.campaign_name_input.setPlaceholderText("Campaign name")
        campaigns_layout.addWidget(self.campaign_name_input)
        self.campaign_system_input = QLineEdit()
        self.campaign_system_input.setPlaceholderText("Campaign system")
        campaigns_layout.addWidget(self.campaign_system_input)

        build_buttons_row = QWidget()
        build_buttons_layout = QHBoxLayout(build_buttons_row)
        build_buttons_layout.setContentsMargins(0, 0, 0, 0)
        create_btn = QPushButton("Build Or Update Campaign")
        create_btn.clicked.connect(self.create_campaign)
        build_buttons_layout.addWidget(create_btn)
        iterate_btn = QPushButton("Continue Iterating Campaign")
        iterate_btn.clicked.connect(self.continue_iterating_campaign)
        build_buttons_layout.addWidget(iterate_btn)
        campaigns_layout.addWidget(build_buttons_row)

        save_meta_btn = QPushButton("Save Campaign Meta")
        save_meta_btn.clicked.connect(self.save_campaign_meta)
        campaigns_layout.addWidget(save_meta_btn)

        campaigns_layout.addWidget(QLabel("Build Campaign Chat"))
        self.worldbuild_chat_log = QTextEdit()
        self.worldbuild_chat_log.setReadOnly(True)
        self.worldbuild_chat_log.setFixedHeight(140)
        campaigns_layout.addWidget(self.worldbuild_chat_log)
        self.worldbuild_input = QLineEdit()
        self.worldbuild_input.setPlaceholderText(
            "Enter a change request (for direct apply) or an interview reply."
        )
        campaigns_layout.addWidget(self.worldbuild_input)
        layout.addWidget(campaigns_group)

        world_group, world_layout = self._group("Selected Campaign Content")
        world_layout.addWidget(QLabel("AI Campaign Brief"))
        self.ai_campaign_brief = QTextEdit()
        self.ai_campaign_brief.setFixedHeight(90)
        world_layout.addWidget(self.ai_campaign_brief)

        world_layout.addWidget(QLabel("World Overview"))
        self.world_overview_text = QTextEdit()
        self.world_overview_text.setFixedHeight(110)
        world_layout.addWidget(self.world_overview_text)

        world_layout.addWidget(QLabel("Campaign Notes"))
        self.campaign_notes_text = QTextEdit()
        self.campaign_notes_text.setFixedHeight(110)
        world_layout.addWidget(self.campaign_notes_text)

        world_layout.addWidget(QLabel("Campaign Plot"))
        self.campaign_plot_text = QTextEdit()
        self.campaign_plot_text.setFixedHeight(110)
        world_layout.addWidget(self.campaign_plot_text)

        content_row_one = QWidget()
        content_row_one_layout = QHBoxLayout(content_row_one)
        content_row_one_layout.setContentsMargins(0, 0, 0, 0)
        load_docs_btn = QPushButton("Load Campaign Files")
        load_docs_btn.clicked.connect(self.load_campaign_documents)
        content_row_one_layout.addWidget(load_docs_btn)
        save_docs_btn = QPushButton("Save Campaign Files")
        save_docs_btn.clicked.connect(self.save_campaign_documents)
        content_row_one_layout.addWidget(save_docs_btn)
        world_layout.addWidget(content_row_one)

        content_row_two = QWidget()
        content_row_two_layout = QHBoxLayout(content_row_two)
        content_row_two_layout.setContentsMargins(0, 0, 0, 0)
        refine_notes_btn = QPushButton("AI Refine World/Notes")
        refine_notes_btn.clicked.connect(self.save_world_and_notes)
        content_row_two_layout.addWidget(refine_notes_btn)
        backfill_btn = QPushButton("Backfill Missing Content (AI)")
        backfill_btn.clicked.connect(self.backfill_campaign_content)
        content_row_two_layout.addWidget(backfill_btn)
        world_layout.addWidget(content_row_two)
        layout.addWidget(world_group)

        rules_group, rules_layout = self._group("Rulesets")
        self.rulebook_path_input = QLineEdit()
        self.rulebook_path_input.setPlaceholderText("Ruleset source file path")
        rules_layout.addWidget(self._path_row(self.rulebook_path_input, "Browse File", self.browse_rulebook_file))
        ingest_rulebook_btn = QPushButton("Ingest Ruleset File")
        ingest_rulebook_btn.clicked.connect(self.ingest_rulebook_path)
        rules_layout.addWidget(ingest_rulebook_btn)
        self.rulebook_folder_input = QLineEdit()
        self.rulebook_folder_input.setPlaceholderText("Ruleset source folder path")
        rules_layout.addWidget(self._path_row(self.rulebook_folder_input, "Browse Folder", self.browse_rulebook_folder))
        ingest_folder_btn = QPushButton("Ingest Ruleset Folder")
        ingest_folder_btn.clicked.connect(self.ingest_rulebook_folder)
        rules_layout.addWidget(ingest_folder_btn)
        self.rulebook_browser = QListWidget()
        self.rulebook_browser.itemSelectionChanged.connect(self.on_rulebook_selected)
        rules_layout.addWidget(self.rulebook_browser)
        rulebook_row = QWidget()
        rulebook_row_layout = QHBoxLayout(rulebook_row)
        rulebook_row_layout.setContentsMargins(0, 0, 0, 0)
        attach_rulebook_btn = QPushButton("Select Ruleset For Campaign")
        attach_rulebook_btn.clicked.connect(self.attach_selected_rulebook)
        rulebook_row_layout.addWidget(attach_rulebook_btn)
        detach_rulebook_btn = QPushButton("Deselect Ruleset")
        detach_rulebook_btn.clicked.connect(self.detach_selected_rulebook)
        rulebook_row_layout.addWidget(detach_rulebook_btn)
        rules_layout.addWidget(rulebook_row)
        layout.addWidget(rules_group)

        modules_group, modules_layout = self._group("Modules")
        self.module_path_input = QLineEdit()
        self.module_path_input.setPlaceholderText("Module file path")
        modules_layout.addWidget(self._path_row(self.module_path_input, "Browse File", self.browse_module_file))
        ingest_module_btn = QPushButton("Ingest Module Path")
        ingest_module_btn.clicked.connect(self.ingest_module_path)
        modules_layout.addWidget(ingest_module_btn)
        self.module_browser = QListWidget()
        self.module_browser.itemSelectionChanged.connect(self.on_module_selected)
        modules_layout.addWidget(self.module_browser)
        module_row = QWidget()
        module_row_layout = QHBoxLayout(module_row)
        module_row_layout.setContentsMargins(0, 0, 0, 0)
        set_active_module_btn = QPushButton("Set Active Module")
        set_active_module_btn.clicked.connect(self.set_active_module_from_browser)
        module_row_layout.addWidget(set_active_module_btn)
        clear_active_module_btn = QPushButton("Clear Active Module")
        clear_active_module_btn.clicked.connect(self.clear_active_module)
        module_row_layout.addWidget(clear_active_module_btn)
        modules_layout.addWidget(module_row)
        self.module_reveal_input = QLineEdit()
        self.module_reveal_input.setPlaceholderText("Reveal module fact")
        modules_layout.addWidget(self.module_reveal_input)
        reveal_fact_btn = QPushButton("Reveal Module Fact")
        reveal_fact_btn.clicked.connect(self.reveal_module_fact)
        modules_layout.addWidget(reveal_fact_btn)
        layout.addWidget(modules_group)

        character_group, character_layout = self._group("Character Builder")
        character_layout.addWidget(QLabel("Character Options From Ruleset"))
        self.character_options_text = QTextEdit()
        self.character_options_text.setReadOnly(True)
        self.character_options_text.setFixedHeight(80)
        character_layout.addWidget(self.character_options_text)
        options_row = QWidget()
        options_row_layout = QHBoxLayout(options_row)
        options_row_layout.setContentsMargins(0, 0, 0, 0)
        jobs_col = QWidget()
        jobs_col_layout = QVBoxLayout(jobs_col)
        jobs_col_layout.setContentsMargins(0, 0, 0, 0)
        jobs_col_layout.addWidget(QLabel("Jobs / Classes"))
        self.character_role_options = QListWidget()
        self.character_role_options.setFixedHeight(90)
        self.character_role_options.itemSelectionChanged.connect(self.on_role_option_selected)
        jobs_col_layout.addWidget(self.character_role_options)
        options_row_layout.addWidget(jobs_col)
        species_col = QWidget()
        species_col_layout = QVBoxLayout(species_col)
        species_col_layout.setContentsMargins(0, 0, 0, 0)
        species_col_layout.addWidget(QLabel("Species / Races"))
        self.character_species_options = QListWidget()
        self.character_species_options.setFixedHeight(90)
        self.character_species_options.itemSelectionChanged.connect(self.on_species_option_selected)
        species_col_layout.addWidget(self.character_species_options)
        options_row_layout.addWidget(species_col)
        character_layout.addWidget(options_row)
        character_layout.addWidget(QLabel("Selected Option Details"))
        self.character_option_detail_text = QTextEdit()
        self.character_option_detail_text.setReadOnly(True)
        self.character_option_detail_text.setFixedHeight(90)
        character_layout.addWidget(self.character_option_detail_text)

        character_actions_row = QWidget()
        character_actions_layout = QHBoxLayout(character_actions_row)
        character_actions_layout.setContentsMargins(0, 0, 0, 0)
        suggest_character_options_btn = QPushButton("Load Ruleset Options")
        suggest_character_options_btn.clicked.connect(self.suggest_character_options)
        character_actions_layout.addWidget(suggest_character_options_btn)
        character_generate_btn = QPushButton("Generate Classes/Species Kit (AI)")
        character_generate_btn.clicked.connect(self.generate_character_kit)
        character_actions_layout.addWidget(character_generate_btn)
        character_layout.addWidget(character_actions_row)

        self.character_name_input = QLineEdit()
        self.character_name_input.setPlaceholderText("Character name")
        character_layout.addWidget(self.character_name_input)
        self.character_concept_input = QLineEdit()
        self.character_concept_input.setPlaceholderText("Concept")
        character_layout.addWidget(self.character_concept_input)
        self.character_role_input = QLineEdit()
        self.character_role_input.setPlaceholderText("Role/Class")
        character_layout.addWidget(self.character_role_input)
        self.character_ancestry_input = QLineEdit()
        self.character_ancestry_input.setPlaceholderText("Ancestry/Species")
        character_layout.addWidget(self.character_ancestry_input)
        self.character_background_input = QLineEdit()
        self.character_background_input.setPlaceholderText("Background")
        character_layout.addWidget(self.character_background_input)
        self.character_drive_input = QLineEdit()
        self.character_drive_input.setPlaceholderText("Drive")
        character_layout.addWidget(self.character_drive_input)
        self.character_flaw_input = QLineEdit()
        self.character_flaw_input.setPlaceholderText("Flaw")
        character_layout.addWidget(self.character_flaw_input)
        self.character_bonds_input = QLineEdit()
        self.character_bonds_input.setPlaceholderText("Bonds (comma separated)")
        character_layout.addWidget(self.character_bonds_input)
        self.character_stats_input = QLineEdit()
        self.character_stats_input.setPlaceholderText("Stats (key=value, comma separated)")
        character_layout.addWidget(self.character_stats_input)
        self.character_system_fields_input = QLineEdit()
        self.character_system_fields_input.setPlaceholderText("System fields (key=value, comma separated)")
        character_layout.addWidget(self.character_system_fields_input)
        self.character_notes_input = QTextEdit()
        self.character_notes_input.setPlaceholderText("Character notes")
        self.character_notes_input.setFixedHeight(90)
        character_layout.addWidget(self.character_notes_input)

        character_bottom_row = QWidget()
        character_bottom_layout = QHBoxLayout(character_bottom_row)
        character_bottom_layout.setContentsMargins(0, 0, 0, 0)
        draft_character_btn = QPushButton("Draft Character (AI)")
        draft_character_btn.clicked.connect(self.draft_character)
        character_bottom_layout.addWidget(draft_character_btn)
        save_character_btn = QPushButton("Save Character")
        save_character_btn.clicked.connect(self.save_character)
        character_bottom_layout.addWidget(save_character_btn)
        clear_character_btn = QPushButton("Clear Character Form")
        clear_character_btn.clicked.connect(self.clear_character_form)
        character_bottom_layout.addWidget(clear_character_btn)
        delete_character_btn = QPushButton("Delete Selected Character")
        delete_character_btn.clicked.connect(self.delete_selected_character)
        character_bottom_layout.addWidget(delete_character_btn)
        character_layout.addWidget(character_bottom_row)
        layout.addWidget(character_group)

        settings_group, settings_layout = self._group("Runtime Settings")
        settings_layout.addWidget(QLabel("Provider Name"))
        self.provider_name_input = QLineEdit()
        self.provider_name_input.setPlaceholderText("offline, openai, codex, ollama, lmstudio, or local-openai")
        self.provider_name_input.editingFinished.connect(self.refresh_provider_model_presets)
        settings_layout.addWidget(self.provider_name_input)
        settings_layout.addWidget(QLabel("Provider Model"))
        self.provider_model_input = QLineEdit()
        self.provider_model_input.setPlaceholderText("Model id, or leave blank to use the recommended default")
        self.provider_model_input.editingFinished.connect(self.refresh_provider_model_presets)
        settings_layout.addWidget(self.provider_model_input)
        settings_layout.addWidget(QLabel("Recommended Model Preset"))
        self.provider_model_preset_combo = QComboBox()
        self.provider_model_preset_combo.currentIndexChanged.connect(self.apply_provider_model_preset)
        settings_layout.addWidget(self.provider_model_preset_combo)
        self.provider_model_hint = QLabel()
        self.provider_model_hint.setWordWrap(True)
        settings_layout.addWidget(self.provider_model_hint)
        settings_layout.addWidget(QLabel("Manual Setup Guide"))
        self.provider_setup_text = QTextEdit()
        self.provider_setup_text.setReadOnly(True)
        self.provider_setup_text.setFixedHeight(140)
        settings_layout.addWidget(self.provider_setup_text)
        settings_layout.addWidget(QLabel("Provider Base URL"))
        self.provider_base_url_input = QLineEdit()
        self.provider_base_url_input.setPlaceholderText("Base URL for OpenAI-compatible providers")
        self.provider_base_url_input.editingFinished.connect(self.refresh_provider_model_presets)
        settings_layout.addWidget(self.provider_base_url_input)
        settings_layout.addWidget(QLabel("API Key Env Var"))
        self.provider_env_input = QLineEdit()
        self.provider_env_input.setPlaceholderText("API key env var")
        settings_layout.addWidget(self.provider_env_input)
        settings_layout.addWidget(QLabel("Reasoning Effort"))
        self.provider_reasoning_input = QComboBox()
        self.provider_reasoning_input.addItems(["auto", "minimal", "low", "medium", "high", "very high"])
        settings_layout.addWidget(self.provider_reasoning_input)
        self.provider_workspace_agentic_checkbox = QCheckBox("Enable scoped Codex workspace editing")
        settings_layout.addWidget(self.provider_workspace_agentic_checkbox)
        self.provider_workspace_agentic_hint = QLabel(
            "When Codex is selected, file-creation tasks can run in a temp copy of the target folder only."
        )
        self.provider_workspace_agentic_hint.setWordWrap(True)
        settings_layout.addWidget(self.provider_workspace_agentic_hint)

        provider_presets_row = QWidget()
        provider_presets_layout = QHBoxLayout(provider_presets_row)
        provider_presets_layout.setContentsMargins(0, 0, 0, 0)
        use_codex_btn = QPushButton("Use Codex")
        use_codex_btn.clicked.connect(self.configure_provider_codex)
        provider_presets_layout.addWidget(use_codex_btn)
        use_openai_btn = QPushButton("Use OpenAI")
        use_openai_btn.clicked.connect(self.configure_provider_openai)
        provider_presets_layout.addWidget(use_openai_btn)
        use_ollama_btn = QPushButton("Use Ollama")
        use_ollama_btn.clicked.connect(self.configure_provider_ollama)
        provider_presets_layout.addWidget(use_ollama_btn)
        use_lmstudio_btn = QPushButton("Use LM Studio")
        use_lmstudio_btn.clicked.connect(self.configure_provider_lmstudio)
        provider_presets_layout.addWidget(use_lmstudio_btn)
        settings_layout.addWidget(provider_presets_row)

        local_model_row = QWidget()
        local_model_layout = QHBoxLayout(local_model_row)
        local_model_layout.setContentsMargins(0, 0, 0, 0)
        refresh_models_btn = QPushButton("Refresh Discovered Models")
        refresh_models_btn.clicked.connect(self.refresh_local_models)
        local_model_layout.addWidget(refresh_models_btn)
        settings_layout.addWidget(local_model_row)

        codex_status_btn = QPushButton("Check Codex Login Status")
        codex_status_btn.clicked.connect(self.check_codex_login_status)
        settings_layout.addWidget(codex_status_btn)
        codex_login_btn = QPushButton("Start Codex Login")
        codex_login_btn.clicked.connect(self.start_codex_login)
        settings_layout.addWidget(codex_login_btn)
        self.api_key_input = QLineEdit()
        self.api_key_input.setPlaceholderText("Optional: OpenAI API key for this app session")
        self.api_key_input.setEchoMode(QLineEdit.Password)
        settings_layout.addWidget(self.api_key_input)
        apply_api_key_btn = QPushButton("Apply API Key To Session")
        apply_api_key_btn.clicked.connect(self.apply_session_api_key)
        settings_layout.addWidget(apply_api_key_btn)
        self.retrieval_max_input = QLineEdit()
        self.retrieval_max_input.setPlaceholderText("Retrieval max chunks")
        settings_layout.addWidget(self.retrieval_max_input)
        self.story_interval_input = QLineEdit()
        self.story_interval_input.setPlaceholderText("Major story update interval (turns)")
        settings_layout.addWidget(self.story_interval_input)
        save_settings_btn = QPushButton("Save Settings")
        save_settings_btn.clicked.connect(self.save_runtime_settings)
        settings_layout.addWidget(save_settings_btn)

        settings_layout.addWidget(QLabel("Ingest / Extraction Provider"))
        self.ingest_use_runtime_checkbox = QCheckBox("Use runtime provider for ingest / extraction")
        self.ingest_use_runtime_checkbox.stateChanged.connect(self.on_ingest_use_runtime_toggled)
        settings_layout.addWidget(self.ingest_use_runtime_checkbox)
        settings_layout.addWidget(QLabel("Ingest Provider Name"))
        self.ingest_provider_name_input = QLineEdit()
        self.ingest_provider_name_input.setPlaceholderText("local-openai, ollama, lmstudio, openai, codex, or offline")
        self.ingest_provider_name_input.editingFinished.connect(self.refresh_ingest_provider_model_presets)
        settings_layout.addWidget(self.ingest_provider_name_input)
        settings_layout.addWidget(QLabel("Ingest Provider Model"))
        self.ingest_provider_model_input = QLineEdit()
        self.ingest_provider_model_input.setPlaceholderText("Model id for extraction")
        self.ingest_provider_model_input.editingFinished.connect(self.refresh_ingest_provider_model_presets)
        settings_layout.addWidget(self.ingest_provider_model_input)
        settings_layout.addWidget(QLabel("Ingest Model Preset"))
        self.ingest_provider_model_preset_combo = QComboBox()
        self.ingest_provider_model_preset_combo.currentIndexChanged.connect(self.apply_ingest_provider_model_preset)
        settings_layout.addWidget(self.ingest_provider_model_preset_combo)
        self.ingest_provider_model_hint = QLabel()
        self.ingest_provider_model_hint.setWordWrap(True)
        settings_layout.addWidget(self.ingest_provider_model_hint)
        settings_layout.addWidget(QLabel("Ingest Setup Guide"))
        self.ingest_provider_setup_text = QTextEdit()
        self.ingest_provider_setup_text.setReadOnly(True)
        self.ingest_provider_setup_text.setFixedHeight(120)
        settings_layout.addWidget(self.ingest_provider_setup_text)
        settings_layout.addWidget(QLabel("Ingest Provider Base URL"))
        self.ingest_provider_base_url_input = QLineEdit()
        self.ingest_provider_base_url_input.setPlaceholderText("Base URL for extraction provider")
        self.ingest_provider_base_url_input.editingFinished.connect(self.refresh_ingest_provider_model_presets)
        settings_layout.addWidget(self.ingest_provider_base_url_input)
        settings_layout.addWidget(QLabel("Ingest API Key Env Var"))
        self.ingest_provider_env_input = QLineEdit()
        self.ingest_provider_env_input.setPlaceholderText("API key env var")
        settings_layout.addWidget(self.ingest_provider_env_input)
        settings_layout.addWidget(QLabel("Ingest Reasoning Effort"))
        self.ingest_provider_reasoning_input = QComboBox()
        self.ingest_provider_reasoning_input.addItems(["auto", "minimal", "low", "medium", "high", "very high"])
        settings_layout.addWidget(self.ingest_provider_reasoning_input)
        self.ingest_provider_workspace_agentic_checkbox = QCheckBox("Enable scoped Codex workspace editing")
        settings_layout.addWidget(self.ingest_provider_workspace_agentic_checkbox)
        self.ingest_provider_workspace_agentic_hint = QLabel(
            "When Codex is selected, ingest refinements can run only inside the ruleset folder being written."
        )
        self.ingest_provider_workspace_agentic_hint.setWordWrap(True)
        settings_layout.addWidget(self.ingest_provider_workspace_agentic_hint)

        ingest_presets_row = QWidget()
        ingest_presets_layout = QHBoxLayout(ingest_presets_row)
        ingest_presets_layout.setContentsMargins(0, 0, 0, 0)
        use_runtime_ingest_btn = QPushButton("Use Runtime Provider")
        use_runtime_ingest_btn.clicked.connect(self.copy_runtime_provider_to_ingest)
        ingest_presets_layout.addWidget(use_runtime_ingest_btn)
        use_local_ingest_btn = QPushButton("Use Local Extraction")
        use_local_ingest_btn.clicked.connect(self.configure_ingest_provider_local)
        ingest_presets_layout.addWidget(use_local_ingest_btn)
        use_ollama_ingest_btn = QPushButton("Use Ollama")
        use_ollama_ingest_btn.clicked.connect(self.configure_ingest_provider_ollama)
        ingest_presets_layout.addWidget(use_ollama_ingest_btn)
        use_lmstudio_ingest_btn = QPushButton("Use LM Studio")
        use_lmstudio_ingest_btn.clicked.connect(self.configure_ingest_provider_lmstudio)
        ingest_presets_layout.addWidget(use_lmstudio_ingest_btn)
        settings_layout.addWidget(ingest_presets_row)

        ingest_model_row = QWidget()
        ingest_model_layout = QHBoxLayout(ingest_model_row)
        ingest_model_layout.setContentsMargins(0, 0, 0, 0)
        refresh_ingest_models_btn = QPushButton("Refresh Ingest Models")
        refresh_ingest_models_btn.clicked.connect(self.refresh_ingest_local_models)
        ingest_model_layout.addWidget(refresh_ingest_models_btn)
        settings_layout.addWidget(ingest_model_row)

        layout.addWidget(settings_group)

        layout.addStretch(1)
        scroll.setWidget(content)
        return scroll

    def _build_center_panel(self) -> QWidget:
        panel = QWidget()
        layout = QVBoxLayout(panel)

        session_group, session_layout = self._group("Session")
        self.chat_log = QTextEdit()
        self.chat_log.setReadOnly(True)
        session_layout.addWidget(self.chat_log)
        self.message_input = QTextEdit()
        self.message_input.setFixedHeight(90)
        session_layout.addWidget(self.message_input)
        send_btn = QPushButton("Send Turn")
        send_btn.clicked.connect(self.send_turn)
        session_layout.addWidget(send_btn)
        layout.addWidget(session_group, stretch=3)

        logs_group, logs_layout = self._group("System Log")
        self.system_log = QTextEdit()
        self.system_log.setReadOnly(True)
        logs_layout.addWidget(self.system_log)
        layout.addWidget(logs_group, stretch=2)
        return panel

    def _build_right_panel(self) -> QWidget:
        panel = QWidget()
        layout = QVBoxLayout(panel)

        entities_group, entities_layout = self._group("Created Entities")
        entities_layout.addWidget(QLabel("Characters"))
        self.character_browser = QListWidget()
        self.character_browser.itemSelectionChanged.connect(self.on_character_selected)
        entities_layout.addWidget(self.character_browser)
        entities_layout.addWidget(QLabel("House Rules"))
        self.house_rule_browser = QListWidget()
        self.house_rule_browser.itemSelectionChanged.connect(self.on_house_rule_selected)
        entities_layout.addWidget(self.house_rule_browser)
        entities_layout.addWidget(QLabel("Records"))
        self.show_hidden_records_checkbox = QCheckBox("Show GM Hidden Records")
        self.show_hidden_records_checkbox.stateChanged.connect(self.on_show_hidden_records_toggled)
        entities_layout.addWidget(self.show_hidden_records_checkbox)
        self.record_browser = QListWidget()
        self.record_browser.itemSelectionChanged.connect(self.on_record_selected)
        entities_layout.addWidget(self.record_browser)
        clear_selection_btn = QPushButton("Clear Current Selection")
        clear_selection_btn.clicked.connect(self.clear_current_selection)
        entities_layout.addWidget(clear_selection_btn)
        delete_entity_btn = QPushButton("Delete Selected Entity")
        delete_entity_btn.clicked.connect(self.delete_selected_entity)
        entities_layout.addWidget(delete_entity_btn)
        layout.addWidget(entities_group, stretch=2)

        details_group, details_layout = self._group("Campaign Details")
        self.detail_tabs = QTabWidget()
        self.status_text = self._readonly_text()
        self.campaign_info_text = self._readonly_text()
        self.chronicle_text = self._readonly_text()
        self.session_summaries_text = self._readonly_text()
        self.module_text = self._readonly_text()
        self.selection_text = self._readonly_text()
        self.detail_tabs.addTab(self.status_text, "Status")
        self.detail_tabs.addTab(self.campaign_info_text, "Campaign Info")
        self.detail_tabs.addTab(self.chronicle_text, "Chronicle")
        self.detail_tabs.addTab(self.session_summaries_text, "Session")
        self.detail_tabs.addTab(self.module_text, "Module")
        self.detail_tabs.addTab(self.selection_text, "Selection")
        details_layout.addWidget(self.detail_tabs)
        layout.addWidget(details_group, stretch=3)
        return panel

    def _group(self, title: str) -> tuple[QGroupBox, QVBoxLayout]:
        group = QGroupBox(title)
        layout = QVBoxLayout(group)
        return group, layout

    def _path_row(self, line_edit: QLineEdit, button_label: str, browse_handler) -> QWidget:
        row = QWidget()
        row_layout = QHBoxLayout(row)
        row_layout.setContentsMargins(0, 0, 0, 0)
        row_layout.addWidget(line_edit, stretch=1)
        browse_button = QPushButton(button_label)
        browse_button.clicked.connect(browse_handler)
        row_layout.addWidget(browse_button)
        return row

    def _readonly_text(self) -> QTextEdit:
        widget = QTextEdit()
        widget.setReadOnly(True)
        return widget

    def _selected_data(self, list_widget: QListWidget) -> str | None:
        items = list_widget.selectedItems()
        if not items:
            return None
        value = items[0].data(Qt.UserRole)
        return str(value) if value is not None else None

    def _restore_selection(self, list_widget: QListWidget, target: str | None) -> None:
        if target is None:
            return
        for idx in range(list_widget.count()):
            item = list_widget.item(idx)
            if str(item.data(Qt.UserRole)) == target:
                list_widget.setCurrentRow(idx)
                return

    def _show_info_popup(self, title: str, message: str) -> None:
        QMessageBox.information(self, title, message)

    def _show_error_popup(self, title: str, message: str) -> None:
        QMessageBox.critical(self, title, message)

    def _cleanup_background_task(self) -> None:
        if self._active_progress_dialog is not None:
            self._active_progress_dialog.close()
            self._active_progress_dialog.deleteLater()
            self._active_progress_dialog = None
        if self._active_task_thread is not None:
            self._active_task_thread.quit()
            self._active_task_thread.wait(5000)
            self._active_task_thread.deleteLater()
            self._active_task_thread = None
        if self._active_task_worker is not None:
            self._active_task_worker.deleteLater()
            self._active_task_worker = None

    def _run_background_task(
        self,
        title: str,
        initial_message: str,
        task: Callable[..., Any],
        on_success: Callable[[Any], None],
        on_failure: Callable[[str], None] | None = None,
    ) -> None:
        if self._active_task_thread is not None:
            self.log_system("Another background task is already running.")
            return

        dialog = QProgressDialog(initial_message, None, 0, 100, self)
        dialog.setWindowTitle(title)
        dialog.setWindowModality(Qt.ApplicationModal)
        dialog.setCancelButton(None)
        dialog.setAutoClose(False)
        dialog.setAutoReset(False)
        dialog.setValue(0)
        dialog.show()
        self._active_progress_dialog = dialog

        thread = QThread(self)
        worker = TaskWorker(task)
        self._active_task_thread = thread
        self._active_task_worker = worker
        worker.moveToThread(thread)

        def update_progress(percent: int, message: str) -> None:
            if self._active_progress_dialog is None:
                return
            percent = max(0, min(100, int(percent)))
            label = initial_message
            if message.strip():
                label = f"{initial_message}\n{message.strip()}"
            self._active_progress_dialog.setLabelText(label)
            self._active_progress_dialog.setValue(percent)

        def finish_with_success(result: Any) -> None:
            self._cleanup_background_task()
            on_success(result)

        def finish_with_failure(reason: str) -> None:
            self._cleanup_background_task()
            if on_failure:
                on_failure(reason)
            else:
                self.log_system(f"{title} failed: {reason}")
                self._show_error_popup(title, reason)

        thread.started.connect(worker.run)
        worker.progress.connect(update_progress)
        worker.finished.connect(finish_with_success)
        worker.failed.connect(finish_with_failure)
        thread.start()

    def _finish_background_failure(self, action_label: str, reason: str) -> None:
        self.log_system(f"{action_label} failed: {reason}")
        if self._should_log_ai_setup_steps(reason):
            self.log_ai_setup_steps()

    def load_settings_form(self) -> None:
        self.provider_name_input.setText(self.settings.provider.name)
        self.provider_model_input.setText(self.settings.provider.model)
        self.provider_base_url_input.setText(self.settings.provider.base_url)
        self.provider_env_input.setText(self.settings.provider.api_key_env)
        reasoning = reasoning_display_value(self.settings.provider.reasoning_effort)
        index = self.provider_reasoning_input.findText(reasoning)
        self.provider_reasoning_input.setCurrentIndex(index if index >= 0 else 0)
        self.provider_workspace_agentic_checkbox.setChecked(bool(self.settings.provider.workspace_agentic))
        self.retrieval_max_input.setText(str(self.settings.retrieval_max_chunks))
        self.story_interval_input.setText(str(self.settings.story_update_interval_turns))
        self.refresh_provider_model_presets()

        ingest_provider = self.settings.ingest_provider or self.settings.provider
        self.ingest_use_runtime_checkbox.setChecked(self.settings.ingest_provider is None)
        self.ingest_provider_name_input.setText(ingest_provider.name)
        self.ingest_provider_model_input.setText(ingest_provider.model)
        self.ingest_provider_base_url_input.setText(ingest_provider.base_url)
        self.ingest_provider_env_input.setText(ingest_provider.api_key_env)
        ingest_reasoning = reasoning_display_value(ingest_provider.reasoning_effort)
        ingest_index = self.ingest_provider_reasoning_input.findText(ingest_reasoning)
        self.ingest_provider_reasoning_input.setCurrentIndex(ingest_index if ingest_index >= 0 else 0)
        self.ingest_provider_workspace_agentic_checkbox.setChecked(bool(ingest_provider.workspace_agentic))
        self.refresh_ingest_provider_model_presets()
        self._sync_ingest_provider_controls()

    def _sync_ingest_provider_controls(self) -> None:
        using_runtime = self.ingest_use_runtime_checkbox.isChecked()
        for widget in [
            self.ingest_provider_name_input,
            self.ingest_provider_model_input,
            self.ingest_provider_model_preset_combo,
            self.ingest_provider_base_url_input,
            self.ingest_provider_env_input,
            self.ingest_provider_reasoning_input,
            self.ingest_provider_workspace_agentic_checkbox,
        ]:
            widget.setEnabled(not using_runtime)
        for widget in [self.ingest_provider_model_hint, self.ingest_provider_setup_text, self.ingest_provider_workspace_agentic_hint]:
            widget.setEnabled(not using_runtime)

    def on_ingest_use_runtime_toggled(self, *_args: object) -> None:
        if self.ingest_use_runtime_checkbox.isChecked():
            self.copy_runtime_provider_to_ingest()
        self._sync_ingest_provider_controls()

    def _ingest_provider_token(self) -> str:
        provider_name = self.ingest_provider_name_input.text().strip().lower()
        provider_base_url = self.ingest_provider_base_url_input.text().strip()
        return provider_name or ("local-openai" if provider_base_url else "offline")

    def copy_runtime_provider_to_ingest(self) -> None:
        self.ingest_use_runtime_checkbox.setChecked(True)
        self.ingest_provider_name_input.setText(self.provider_name_input.text().strip() or "offline")
        self.ingest_provider_model_input.setText(self.provider_model_input.text().strip())
        self.ingest_provider_base_url_input.setText(self.provider_base_url_input.text().strip())
        self.ingest_provider_env_input.setText(self.provider_env_input.text().strip())
        self.ingest_provider_reasoning_input.setCurrentText(self.provider_reasoning_input.currentText())
        self.ingest_provider_workspace_agentic_checkbox.setChecked(self.provider_workspace_agentic_checkbox.isChecked())
        self.refresh_ingest_provider_model_presets()
        self._sync_ingest_provider_controls()

    def refresh_campaigns(self) -> None:
        target = self.active_campaign_slug
        self.campaigns_list.clear()
        for campaign in self.repository.list_campaigns():
            item = QListWidgetItem(f"{campaign.name} ({campaign.slug})")
            item.setData(Qt.UserRole, campaign.slug)
            self.campaigns_list.addItem(item)
        self._restore_selection(self.campaigns_list, target)

    def refresh_browsers(self) -> None:
        selected_rulebook = self.selected_rulebook_slug
        selected_module = self.selected_module_browser_slug
        selected_character = self.selected_character_id
        selected_house_rule = self.selected_house_rule_id
        selected_record = f"{self.selected_record_ref[0]}:{self.selected_record_ref[1]}" if self.selected_record_ref else None
        show_hidden_records = bool(getattr(self, "show_hidden_records_checkbox", None) and self.show_hidden_records_checkbox.isChecked())

        self.rulebook_browser.clear()
        active_rulebooks = set()
        if self.active_campaign_slug:
            configured = self.repository.get_active_rulebooks(self.active_campaign_slug)
            active_rulebooks = set(configured)
        for rulebook_slug in self.repository.list_rulebooks():
            ruleset_meta = self.repository.get_rulebook_metadata(rulebook_slug)
            display_name = str(ruleset_meta.get("display_name") or rulebook_slug)
            suffix = " [active]" if rulebook_slug in active_rulebooks else ""
            item = QListWidgetItem(f"{display_name} ({rulebook_slug}){suffix}")
            item.setData(Qt.UserRole, rulebook_slug)
            self.rulebook_browser.addItem(item)
        self._restore_selection(self.rulebook_browser, selected_rulebook)

        self.module_browser.clear()
        for module_slug in self.repository.list_modules():
            suffix = " [active]" if module_slug == self.active_module_slug else ""
            item = QListWidgetItem(f"{module_slug}{suffix}")
            item.setData(Qt.UserRole, module_slug)
            self.module_browser.addItem(item)
        self._restore_selection(self.module_browser, selected_module)

        self.character_browser.clear()
        self.house_rule_browser.clear()
        self.record_browser.clear()
        if not self.active_campaign_slug:
            return

        for character in self.repository.list_characters(self.active_campaign_slug):
            label = f"{character.get('name', 'unknown')} ({character.get('role', 'adventurer')})"
            item = QListWidgetItem(label)
            item.setData(Qt.UserRole, character.get("id", ""))
            self.character_browser.addItem(item)
        self._restore_selection(self.character_browser, selected_character)

        for house_rule in self.repository.list_house_rules(self.active_campaign_slug):
            item = QListWidgetItem(house_rule.get("title", "house rule"))
            item.setData(Qt.UserRole, house_rule.get("id", ""))
            self.house_rule_browser.addItem(item)
        self._restore_selection(self.house_rule_browser, selected_house_rule)

        for record_type in sorted(Repository.RECORD_FOLDERS):
            for record in self.repository.list_records(self.active_campaign_slug, record_type):
                if bool(record.get("hidden", False)) and not show_hidden_records:
                    continue
                hidden = "hidden" if record.get("hidden") else "public"
                label = f"{record_type}: {record.get('title', 'untitled')} [{hidden}]"
                item = QListWidgetItem(label)
                record_id = record.get("id", "")
                item.setData(Qt.UserRole, f"{record_type}:{record_id}")
                self.record_browser.addItem(item)
        self._restore_selection(self.record_browser, selected_record)

    def on_show_hidden_records_toggled(self) -> None:
        self.selected_record_ref = None
        self.refresh_browsers()
        self.refresh_status()

    def on_campaign_selected(self) -> None:
        slug = self._selected_data(self.campaigns_list)
        if not slug:
            return
        if slug != self.active_campaign_slug:
            self.activate_campaign(slug)

    def load_selected_campaign(self) -> None:
        slug = self._selected_data(self.campaigns_list)
        if not slug:
            self.log_system("Select a campaign from the list first.")
            return
        self.activate_campaign(slug)
        self.log_system(f"Loaded campaign '{slug}'.")

    def delete_selected_campaign(self) -> None:
        slug = self._selected_data(self.campaigns_list) or self.active_campaign_slug
        if not slug:
            self.log_system("Select a campaign to delete.")
            return
        campaign = self.repository.get_campaign(slug)
        if not campaign:
            self.log_system(f"Campaign not found: {slug}")
            return
        self.repository.delete_campaign(slug)
        if self.active_campaign_slug == slug:
            self.active_campaign_slug = None
            self.active_module_slug = None
            self.selected_character_id = None
            self.selected_house_rule_id = None
            self.selected_record_ref = None
            self.chat_log.clear()
            self.worldbuild_chat_log.setPlainText("")
            self.campaign_name_input.setText("")
            self.campaign_system_input.setText("")
            self.ai_campaign_brief.setPlainText("")
            self.world_overview_text.setPlainText("")
            self.campaign_notes_text.setPlainText("")
            self.campaign_plot_text.setPlainText("")
            self.clear_character_form()
        self.refresh_campaigns()
        self.refresh_browsers()
        self.refresh_status()
        self.log_system(f"Deleted campaign '{campaign.name}' ({slug}).")

    def load_campaign_documents(self) -> None:
        if not self.active_campaign_slug:
            self.log_system("Select or create a campaign before loading files.")
            return
        self.world_overview_text.setPlainText(self.repository.read_world_overview(self.active_campaign_slug))
        self.campaign_notes_text.setPlainText(self.repository.read_campaign_notes(self.active_campaign_slug))
        self.campaign_plot_text.setPlainText(self.repository.read_campaign_plot(self.active_campaign_slug))
        self.log_system("Loaded campaign files into editor panes.")

    def save_campaign_documents(self) -> None:
        if not self.active_campaign_slug:
            self.log_system("Select or create a campaign before saving files.")
            return
        self.repository.save_world_overview(self.active_campaign_slug, self.world_overview_text.toPlainText().strip())
        self.repository.save_campaign_notes(self.active_campaign_slug, self.campaign_notes_text.toPlainText().strip())
        self.repository.save_campaign_plot(self.active_campaign_slug, self.campaign_plot_text.toPlainText().strip())
        self.refresh_status()
        self.log_system("Saved campaign world, notes, and plot files.")

    def generate_character_kit(self) -> None:
        if not self.active_campaign_slug:
            self.log_system("Select or build a campaign before generating classes/species.")
            return
        if not self._ensure_ruleset_ready(self.active_campaign_slug, "Generate Classes/Species Kit"):
            self.refresh_status()
            return
        brief = self.ai_campaign_brief.toPlainText().strip()
        self._run_background_task(
            title="Generate Classes/Species Kit",
            initial_message="Generating classes/species kit from ruleset and campaign context",
            task=lambda progress_callback=None: self.campaign_builder.generate_character_kit(
                self.active_campaign_slug,
                brief=brief,
                require_ai=True,
                progress_callback=progress_callback,
            ),
            on_success=lambda result: self._finish_character_kit(result),
            on_failure=lambda reason: self._finish_background_failure("Generate Classes/Species Kit", reason),
        )

    def _finish_character_kit(self, result: dict[str, Any]) -> None:
        self.refresh_status()
        self.suggest_character_options()
        self.log_system(
            "Generated classes/species kit "
            f"({result.get('mode', 'unknown')}): class aliases {result.get('role_aliases', 0)}, "
            f"species aliases {result.get('ancestry_aliases', 0)}."
        )
        if str(result.get("mode", "")).strip().lower() != "ai":
            self._log_ai_fallback(self.campaign_builder.provider_error)

    def backfill_campaign_content(self) -> None:
        if not self.active_campaign_slug:
            self.log_system("Select or build a campaign before backfilling content.")
            return
        if not self._ensure_ruleset_ready(self.active_campaign_slug, "Backfill Missing Content"):
            self.refresh_status()
            return
        brief = self.ai_campaign_brief.toPlainText().strip()
        self._run_background_task(
            title="Backfill Missing Content",
            initial_message="Backfilling campaign gaps",
            task=lambda progress_callback=None: self.campaign_builder.backfill_existing_campaign(
                self.active_campaign_slug,
                brief=brief,
                require_ai=True,
                progress_callback=progress_callback,
            ),
            on_success=lambda result: self._finish_backfill(result),
            on_failure=lambda reason: self._finish_background_failure("Backfill Missing Content", reason),
        )

    def _finish_backfill(self, result: dict[str, Any]) -> None:
        self.world_overview_text.setPlainText(self.repository.read_world_overview(self.active_campaign_slug))
        self.campaign_notes_text.setPlainText(self.repository.read_campaign_notes(self.active_campaign_slug))
        self.campaign_plot_text.setPlainText(self.repository.read_campaign_plot(self.active_campaign_slug))
        self.refresh_browsers()
        self.refresh_status()
        if result.get("role_profile_filled"):
            self.suggest_character_options()

        if result.get("nothing_missing"):
            self.log_system("Backfill complete: no missing sections were detected.")
            return

        self.log_system(
            "Backfill complete "
            f"({result.get('mode', 'unknown')}): world {result.get('world_overview_filled', False)}, "
            f"notes {result.get('campaign_notes_filled', False)}, plot {result.get('campaign_plot_filled', False)}, "
            f"blueprint {result.get('blueprint_filled', False)}, class profile {result.get('role_profile_filled', False)}, "
            f"suggested trails +{result.get('suggested_trails_added', 0)}, "
            f"lore +{result.get('lore', 0)}, locations +{result.get('locations', 0)}, "
            f"factions +{result.get('factions', 0)}, npcs +{result.get('npcs', 0)}."
        )

    def on_rulebook_selected(self) -> None:
        self.selected_rulebook_slug = self._selected_data(self.rulebook_browser)
        self.refresh_status()

    def on_module_selected(self) -> None:
        self.selected_module_browser_slug = self._selected_data(self.module_browser)
        self.refresh_status()

    def on_role_option_selected(self) -> None:
        selected = self._selected_data(self.character_role_options)
        if not selected:
            return
        self.character_role_input.setText(selected)
        self._show_option_details("role", selected)

    def on_species_option_selected(self) -> None:
        selected = self._selected_data(self.character_species_options)
        if not selected:
            return
        self.character_ancestry_input.setText(selected)
        self._show_option_details("species", selected)

    def on_character_selected(self) -> None:
        self.selected_character_id = self._selected_data(self.character_browser)
        self.selected_house_rule_id = None
        self.selected_record_ref = None
        if self.active_campaign_slug and self.selected_character_id:
            record = self.repository.get_character(self.active_campaign_slug, self.selected_character_id)
            if record:
                self._load_character_into_form(record)
        self.refresh_status()

    def on_house_rule_selected(self) -> None:
        self.selected_house_rule_id = self._selected_data(self.house_rule_browser)
        self.selected_character_id = None
        self.selected_record_ref = None
        self.refresh_status()

    def on_record_selected(self) -> None:
        data = self._selected_data(self.record_browser)
        self.selected_character_id = None
        self.selected_house_rule_id = None
        if data and ":" in data:
            record_type, record_id = data.split(":", 1)
            self.selected_record_ref = (record_type, record_id)
        else:
            self.selected_record_ref = None
        self.refresh_status()

    def activate_campaign(self, slug: str) -> None:
        self.active_campaign_slug = slug
        state = self.repository.load_campaign_state(slug)
        self.active_module_slug = state.get("active_module") or None
        campaign = self.repository.get_campaign(slug)
        if campaign:
            self.campaign_name_input.setText(campaign.name)
            self.campaign_system_input.setText(campaign.system)
        self.world_overview_text.setPlainText(self.repository.read_world_overview(slug))
        self.campaign_notes_text.setPlainText(self.repository.read_campaign_notes(slug))
        self.campaign_plot_text.setPlainText(self.repository.read_campaign_plot(slug))
        session = self.campaign_builder.get_interactive_worldbuild(slug)
        brief = str(session.get("consolidated_brief", "")).strip() if isinstance(session, dict) else ""
        if not brief:
            brief = str(state.get("campaign_plot_excerpt", "")).strip()
        self.ai_campaign_brief.setPlainText(brief)
        self.selected_character_id = None
        self.selected_house_rule_id = None
        self.selected_record_ref = None
        self.clear_character_form()
        self.refresh_campaigns()
        self.refresh_browsers()
        self.refresh_worldbuild_chat()
        self.refresh_status()

    def create_campaign(self) -> None:
        if not self.campaign_builder.provider:
            reason = self.campaign_builder.provider_error or "AI provider is not configured."
            self.log_system(f"Build Or Update Campaign failed: {reason}")
            if self._should_log_ai_setup_steps(reason):
                self.log_ai_setup_steps()
            return
        campaign = self._resolve_or_create_campaign_for_build()
        if not campaign:
            return
        if not self._ensure_ruleset_ready(campaign.slug, "Build Or Update Campaign"):
            self.refresh_status()
            return
        reply = self.worldbuild_input.text().strip()
        seed = self.ai_campaign_brief.toPlainText().strip()
        self._run_background_task(
            title="Build Campaign",
            initial_message=f"Running interactive build for {campaign.name}",
            task=lambda progress_callback=None, campaign_slug=campaign.slug, reply=reply, seed=seed: self._interactive_campaign_build_task(
                campaign_slug,
                reply=reply,
                seed=seed,
                progress_callback=progress_callback,
            ),
            on_success=lambda result, campaign_slug=campaign.slug: self._finish_interactive_campaign_build(
                campaign_slug,
                result,
                reply=reply,
                seed=seed,
            ),
            on_failure=lambda reason: self._finish_background_failure("Build Or Update Campaign", reason),
        )

    def _interactive_campaign_build_task(
        self,
        campaign_slug: str,
        reply: str,
        seed: str,
        progress_callback: Callable[[int, str], None] | None = None,
    ) -> dict[str, Any]:
        session = self.campaign_builder.get_interactive_worldbuild(campaign_slug)
        is_active = bool(session.get("active")) if isinstance(session, dict) else False
        is_ready = bool(session.get("ready_to_build")) if isinstance(session, dict) else False

        if reply and (not is_active or self._looks_like_directive_message(reply)):
            result = self.campaign_builder.apply_campaign_directive(
                campaign_slug,
                directive=reply,
                require_ai=True,
                progress_callback=progress_callback,
            )
            return {"action": "directive", "result": result, "reply": reply}

        if not is_active:
            step = self.campaign_builder.start_interactive_worldbuild(
                campaign_slug,
                seed_input=seed,
                progress_callback=progress_callback,
            )
            if step.get("ready_to_build") and step.get("consolidated_brief"):
                result = self.campaign_builder.finalize_interactive_worldbuild(
                    campaign_slug,
                    progress_callback=progress_callback,
                )
                return {"action": "start_finalize", "step": step, "result": result, "seed": seed}
            return {"action": "start", "step": step, "seed": seed}

        if is_ready:
            result = self.campaign_builder.finalize_interactive_worldbuild(
                campaign_slug,
                progress_callback=progress_callback,
            )
            return {"action": "finalize", "result": result}

        if not reply:
            return {"action": "waiting"}

        step = self.campaign_builder.continue_interactive_worldbuild(
            campaign_slug,
            reply,
            progress_callback=progress_callback,
        )
        if step.get("ready_to_build") and step.get("consolidated_brief"):
            result = self.campaign_builder.finalize_interactive_worldbuild(
                campaign_slug,
                progress_callback=progress_callback,
            )
            return {"action": "continue_finalize", "step": step, "result": result, "reply": reply}
        return {"action": "continue", "step": step, "reply": reply}

    def _finish_interactive_campaign_build(
        self,
        campaign_slug: str,
        outcome: dict[str, Any],
        reply: str = "",
        seed: str = "",
    ) -> None:
        action = str(outcome.get("action", "")).strip()
        step = outcome.get("step", {}) if isinstance(outcome.get("step", {}), dict) else {}
        result = outcome.get("result", {}) if isinstance(outcome.get("result", {}), dict) else {}

        if action in {"directive", "continue", "continue_finalize"}:
            self.worldbuild_input.setText("")

        if action == "directive":
            assistant_message = str(result.get("assistant_message", "")).strip()
            if assistant_message:
                self.log_system(f"Builder AI: {assistant_message}")
            self.ai_campaign_brief.setPlainText(reply)
        elif action == "start":
            assistant_message = str(step.get("assistant_message", "")).strip()
            if assistant_message:
                self.log_system(f"Builder AI: {assistant_message}")
        elif action == "start_finalize":
            consolidated_brief = str(result.get("consolidated_brief", "")).strip()
            if consolidated_brief:
                self.ai_campaign_brief.setPlainText(consolidated_brief)
        elif action == "finalize":
            consolidated_brief = str(result.get("consolidated_brief", "")).strip()
            if consolidated_brief:
                self.ai_campaign_brief.setPlainText(consolidated_brief)
        elif action == "continue":
            assistant_message = str(step.get("assistant_message", "")).strip()
            if assistant_message:
                self.log_system(f"Builder AI: {assistant_message}")
        elif action == "continue_finalize":
            consolidated_brief = str(result.get("consolidated_brief", "")).strip()
            if consolidated_brief:
                self.ai_campaign_brief.setPlainText(consolidated_brief)
        else:
            self.log_system("Interactive build step completed.")

        self.world_overview_text.setPlainText(self.repository.read_world_overview(campaign_slug))
        self.campaign_notes_text.setPlainText(self.repository.read_campaign_notes(campaign_slug))
        self.campaign_plot_text.setPlainText(self.repository.read_campaign_plot(campaign_slug))
        self.refresh_worldbuild_chat()
        self.refresh_browsers()
        self.refresh_status()

        role_alias_count, ancestry_alias_count = self._campaign_profile_alias_counts(campaign_slug)
        if action in {"start_finalize", "continue_finalize", "finalize"}:
            self.log_system(
                "Build Campaign complete "
                f"({result.get('mode', 'unknown')}): lore {result.get('lore', 0)}, "
                f"locations {result.get('locations', 0)}, factions {result.get('factions', 0)}, "
                f"npcs {result.get('npcs', 0)}, class aliases {role_alias_count}, species aliases {ancestry_alias_count}."
            )
        elif action == "directive":
            self.log_system(
                "Applied campaign update "
                f"({result.get('mode', 'unknown')}): world {result.get('world_overview_updated', False)}, "
                f"notes {result.get('campaign_notes_updated', False)}, plot {result.get('campaign_plot_updated', False)}, "
                f"lore {result.get('lore', 0)}, locations {result.get('locations', 0)}, "
                f"factions {result.get('factions', 0)}, npcs {result.get('npcs', 0)}, "
                f"hidden surprises +{result.get('hidden_surprises_added', 0)}, "
                f"class aliases {role_alias_count}, species aliases {ancestry_alias_count}."
            )
            assistant_message = str(result.get("assistant_message", "")).strip()
            if assistant_message:
                self.log_system(f"Builder AI: {assistant_message}")
        elif action in {"start", "continue"}:
            self.log_system(f"Interactive build {action}.")
        elif action == "waiting":
            self.log_system("Interactive builder is waiting for your reply.")

    def _resolve_or_create_campaign_for_build(self):
        requested_name = self.campaign_name_input.text().strip()
        system_name = self.campaign_system_input.text().strip() or "generic"
        if requested_name:
            target_slug = slugify(requested_name)
            existing = self.repository.get_campaign(target_slug)
            if existing:
                if existing.slug != self.active_campaign_slug:
                    self.log_system(f"Using existing campaign '{existing.name}' for interactive build.")
                    self.activate_campaign(existing.slug)
                return existing
            campaign = self.repository.create_campaign(requested_name, system=system_name)
            self.active_campaign_slug = campaign.slug
            self.active_module_slug = None
            self.refresh_campaigns()
            self.activate_campaign(campaign.slug)
            self.log_system(f"Created campaign '{campaign.name}'.")
            return campaign

        if self.active_campaign_slug:
            campaign = self.repository.get_campaign(self.active_campaign_slug)
            if campaign:
                return campaign
        self.log_system("Enter a campaign name or select an existing campaign before building.")
        return None

    def _ruleset_prereq_message(self, campaign_slug: str, action_label: str | None = None) -> str | None:
        prefix = f"{action_label} blocked: " if action_label else ""
        ingested_rulebooks = self.repository.list_rulebooks()
        if not ingested_rulebooks:
            return f"{prefix}no ingested rulesets. Ingest a ruleset first."
        selected_rulebooks = self.repository.get_active_rulebooks(campaign_slug)
        if not selected_rulebooks:
            return (
                f"{prefix}no ruleset selected for this campaign. "
                "Select a ruleset and click 'Select Ruleset For Campaign'."
            )
        active_rules = self.repository.read_active_rules(campaign_slug)
        if "## Ruleset:" not in active_rules:
            return (
                f"{prefix}active rules could not be built from selected rulesets. "
                "Re-ingest and re-attach the selected ruleset."
            )
        return None

    def _ensure_ruleset_ready(self, campaign_slug: str, action_label: str) -> bool:
        message = self._ruleset_prereq_message(campaign_slug, action_label=action_label)
        if message:
            self.log_system(message)
            return False
        return True

    def _active_campaign_system(self) -> str:
        if not self.active_campaign_slug:
            return "generic"
        campaign = self.repository.get_campaign(self.active_campaign_slug)
        return campaign.system if campaign else "generic"

    def _campaign_profile_alias_counts(self, campaign_slug: str) -> tuple[int, int]:
        state = self.repository.load_campaign_state(campaign_slug)
        profile = state.get("campaign_role_profile", {}) if isinstance(state.get("campaign_role_profile", {}), dict) else {}
        role_aliases = profile.get("aliases", []) if isinstance(profile.get("aliases", []), list) else []
        ancestry_aliases = profile.get("ancestry_aliases", []) if isinstance(profile.get("ancestry_aliases", []), list) else []

        role_count = len(
            [
                item
                for item in role_aliases
                if isinstance(item, dict)
                and str(item.get("display_name", "")).strip()
                and str(item.get("canonical_role", "")).strip()
            ]
        )
        ancestry_count = len(
            [
                item
                for item in ancestry_aliases
                if isinstance(item, dict)
                and str(item.get("display_name", "")).strip()
                and str(item.get("canonical_ancestry", "")).strip()
            ]
        )
        return role_count, ancestry_count

    def _read_character_payload(self) -> dict[str, object]:
        return {
            "name": self.character_name_input.text().strip(),
            "concept": self.character_concept_input.text().strip(),
            "role": self.character_role_input.text().strip(),
            "ancestry": self.character_ancestry_input.text().strip(),
            "background": self.character_background_input.text().strip(),
            "drive": self.character_drive_input.text().strip(),
            "flaw": self.character_flaw_input.text().strip(),
            "bonds": parse_list(self.character_bonds_input.text().strip()),
            "notes": self.character_notes_input.toPlainText().strip(),
            "stats": parse_mapping(self.character_stats_input.text().strip()),
            "system_fields": parse_mapping(self.character_system_fields_input.text().strip()),
        }

    def _load_character_into_form(self, record: dict[str, object]) -> None:
        self.character_name_input.setText(str(record.get("name", "")))
        self.character_concept_input.setText(str(record.get("concept", "")))
        self.character_role_input.setText(str(record.get("role", "")))
        self.character_ancestry_input.setText(str(record.get("ancestry", "")))
        self.character_background_input.setText(str(record.get("background", "")))
        self.character_drive_input.setText(str(record.get("drive", "")))
        self.character_flaw_input.setText(str(record.get("flaw", "")))
        self.character_bonds_input.setText(",".join(str(item) for item in record.get("bonds", []) if str(item).strip()))
        stats = record.get("stats", {})
        if isinstance(stats, dict):
            self.character_stats_input.setText(",".join(f"{key}={value}" for key, value in stats.items()))
        else:
            self.character_stats_input.setText("")
        system_fields = record.get("system_fields", {})
        if isinstance(system_fields, dict):
            self.character_system_fields_input.setText(",".join(f"{key}={value}" for key, value in system_fields.items()))
        else:
            self.character_system_fields_input.setText("")
        self.character_notes_input.setPlainText(str(record.get("notes", "")))

    def _show_option_details(self, option_kind: str, option_name: str) -> None:
        if not self.active_campaign_slug:
            return
        if option_kind == "role":
            detail = self.role_option_details.get(option_name, "").strip()
        else:
            detail = self.species_option_details.get(option_name, "").strip()
        if not detail:
            system_name = self._active_campaign_system()
            try:
                detail, mode = self.authoring_service.explain_character_option(
                    self.active_campaign_slug,
                    system_name=system_name,
                    option_kind=option_kind,
                    option_name=option_name,
                )
                if option_kind == "role":
                    self.role_option_details[option_name] = detail
                else:
                    self.species_option_details[option_name] = detail
                if mode != "ai":
                    self._log_ai_fallback(self.authoring_service.provider_error)
            except Exception as exc:
                detail = f"Unable to load option details: {exc}"
        self.character_option_detail_text.setPlainText(detail.strip() or "No details available.")

    def suggest_character_options(self) -> None:
        if not self.active_campaign_slug:
            self.log_system("Select or create a campaign before requesting character options.")
            return
        if not self._ensure_ruleset_ready(self.active_campaign_slug, "Suggest Character Options"):
            self.refresh_status()
            return
        system_name = self._active_campaign_system()
        concept_hint = self.character_concept_input.text().strip()
        self._run_background_task(
            title="Load Ruleset Options",
            initial_message=f"Loading class/species options for {system_name}",
            task=lambda progress_callback=None: self.authoring_service.suggest_character_options(
                self.active_campaign_slug,
                system_name=system_name,
                concept_hint=concept_hint,
                progress_callback=progress_callback,
            ),
            on_success=lambda result: self._finish_character_options(result),
        )

    def _finish_character_options(self, result: tuple[dict[str, Any], str]) -> None:
        options, mode = result
        roles = [str(item).strip() for item in options.get("roles", []) if str(item).strip()]
        ancestries = [str(item).strip() for item in options.get("ancestries", []) if str(item).strip()]
        backgrounds = [str(item).strip() for item in options.get("backgrounds", []) if str(item).strip()]
        stats_fields = [str(item).strip() for item in options.get("stats_fields", []) if str(item).strip()]
        system_fields = [str(item).strip() for item in options.get("system_fields", []) if str(item).strip()]
        starter_concepts = [str(item).strip() for item in options.get("starter_concepts", []) if str(item).strip()]
        build_notes = [str(item).strip() for item in options.get("build_notes", []) if str(item).strip()]
        self.role_option_details = {
            str(key).strip(): str(value).strip()
            for key, value in (options.get("role_details", {}) or {}).items()
            if str(key).strip() and str(value).strip()
        }
        self.species_option_details = {
            str(key).strip(): str(value).strip()
            for key, value in (options.get("ancestry_details", {}) or {}).items()
            if str(key).strip() and str(value).strip()
        }

        self.character_role_options.clear()
        for role in roles:
            item = QListWidgetItem(role)
            item.setData(Qt.UserRole, role)
            self.character_role_options.addItem(item)

        self.character_species_options.clear()
        for ancestry in ancestries:
            item = QListWidgetItem(ancestry)
            item.setData(Qt.UserRole, ancestry)
            self.character_species_options.addItem(item)

        lines: list[str] = []
        lines.append("Background Options:")
        lines.append(", ".join(backgrounds[:10]) or "none")
        if stats_fields:
            lines.append("")
            lines.append("Stat Fields (Strict Keys):")
            lines.append(", ".join(stats_fields[:20]))
        if system_fields:
            lines.append("")
            lines.append("System Fields (Strict Keys):")
            lines.append(", ".join(system_fields[:20]))
        if starter_concepts:
            lines.append("")
            lines.append("Starter Concepts:")
            lines.extend(f"- {item}" for item in starter_concepts[:5])
        if build_notes:
            lines.append("")
            lines.append("Build Notes:")
            lines.extend(f"- {item}" for item in build_notes[:5])
        self.character_options_text.setPlainText("\n".join(lines).strip())

        if not self.character_role_input.text().strip() and roles:
            self.character_role_input.setText(roles[0])
        if not self.character_ancestry_input.text().strip() and ancestries:
            self.character_ancestry_input.setText(ancestries[0])
        if not self.character_background_input.text().strip() and backgrounds:
            self.character_background_input.setText(backgrounds[0])
        if not self.character_concept_input.text().strip() and starter_concepts:
            self.character_concept_input.setText(starter_concepts[0])
        if stats_fields and not self.character_stats_input.text().strip():
            self.character_stats_input.setText(",".join(f"{field}=" for field in stats_fields[:12]))
        if system_fields and not self.character_system_fields_input.text().strip():
            self.character_system_fields_input.setText(",".join(f"{field}=" for field in system_fields[:12]))

        if self.character_role_options.count() > 0:
            self.character_role_options.setCurrentRow(0)
        elif self.character_species_options.count() > 0:
            self.character_species_options.setCurrentRow(0)
        else:
            self.character_option_detail_text.setPlainText("No clickable options returned.")

        self.log_system(f"Loaded strict character options from selected ruleset ({mode}).")
        if mode in {"fallback", "heuristic"} and self.authoring_service.provider_error:
            self._log_ai_fallback(self.authoring_service.provider_error)

    def draft_character(self) -> None:
        if not self.active_campaign_slug:
            self.log_system("Select or create a campaign before drafting a character.")
            return
        if not self._ensure_ruleset_ready(self.active_campaign_slug, "Draft Character"):
            self.refresh_status()
            return
        system_name = self._active_campaign_system()
        payload = self._read_character_payload()
        self._run_background_task(
            title="Draft Character",
            initial_message=f"Drafting character for {system_name}",
            task=lambda progress_callback=None: self.authoring_service.draft_character(
                self.active_campaign_slug,
                system_name,
                payload,
                progress_callback=progress_callback,
            ),
            on_success=lambda result: self._finish_drafted_character(system_name, result),
        )

    def _finish_drafted_character(self, system_name: str, result: tuple[Any, str]) -> None:
        character, mode = result
        self._load_character_into_form(character.to_dict())
        fields = parse_mapping(self.character_system_fields_input.text().strip())
        for field_name in suggested_system_fields(system_name):
            fields.setdefault(field_name, "")
        self.character_system_fields_input.setText(",".join(f"{key}={value}" for key, value in fields.items()))
        self.log_system(f"Drafted character for '{system_name}' using strict ruleset constraints ({mode}).")
        if mode != "ai":
            self._log_ai_fallback(self.authoring_service.provider_error)

    def save_character(self) -> None:
        if not self.active_campaign_slug:
            self.log_system("Select or create a campaign before saving a character.")
            return
        if not self._ensure_ruleset_ready(self.active_campaign_slug, "Save Character"):
            self.refresh_status()
            return
        system_name = self._active_campaign_system()
        payload = self._read_character_payload()
        self._run_background_task(
            title="Save Character",
            initial_message=f"Saving character for {system_name}",
            task=lambda progress_callback=None: self.authoring_service.draft_character(
                self.active_campaign_slug,
                system_name,
                payload,
                progress_callback=progress_callback,
            ),
            on_success=lambda result: self._finish_saved_character(result),
        )

    def _finish_saved_character(self, result: tuple[Any, str]) -> None:
        character, mode = result
        if self.selected_character_id:
            existing = self.repository.get_character(self.active_campaign_slug, self.selected_character_id)
            if existing:
                character.id = existing.get("id", character.id)
                character.created_at = existing.get("created_at", character.created_at)
                self.repository.update_character(self.active_campaign_slug, character)
                self.log_system(f"Updated character '{character.name}' ({mode}).")
            else:
                self.repository.save_character(self.active_campaign_slug, character)
                self.selected_character_id = character.id
                self.log_system(f"Saved character '{character.name}' ({mode}).")
        else:
            self.repository.save_character(self.active_campaign_slug, character)
            self.selected_character_id = character.id
            self.log_system(f"Saved character '{character.name}' ({mode}).")
        if mode != "ai":
            self._log_ai_fallback(self.authoring_service.provider_error)
        self.refresh_browsers()
        self.refresh_status()

    def clear_character_form(self) -> None:
        self.character_options_text.setPlainText("")
        self.character_option_detail_text.setPlainText("")
        self.character_role_options.clear()
        self.character_species_options.clear()
        self.role_option_details = {}
        self.species_option_details = {}
        self.character_name_input.setText("")
        self.character_concept_input.setText("")
        self.character_role_input.setText("")
        self.character_ancestry_input.setText("")
        self.character_background_input.setText("")
        self.character_drive_input.setText("")
        self.character_flaw_input.setText("")
        self.character_bonds_input.setText("")
        self.character_stats_input.setText("")
        self.character_system_fields_input.setText("")
        self.character_notes_input.setPlainText("")
        self.selected_character_id = None
        self.character_browser.clearSelection()
        self.refresh_status()

    def delete_selected_character(self) -> None:
        if not self.active_campaign_slug:
            self.log_system("Select a campaign before deleting a character.")
            return
        if not self.selected_character_id:
            self.log_system("Select a character from the browser first.")
            return
        self.repository.delete_character(self.active_campaign_slug, self.selected_character_id)
        self.log_system("Deleted selected character.")
        self.selected_character_id = None
        self.refresh_browsers()
        self.refresh_status()

    def save_campaign_meta(self) -> None:
        if not self.active_campaign_slug:
            self.log_system("Select or create a campaign before saving metadata.")
            return
        name = self.campaign_name_input.text().strip() or None
        system_name = self.campaign_system_input.text().strip() or None
        campaign = self.repository.update_campaign(self.active_campaign_slug, name=name, system=system_name)
        if campaign:
            self.campaign_name_input.setText(campaign.name)
            self.campaign_system_input.setText(campaign.system)
            self.refresh_campaigns()
            self.refresh_status()
            self.log_system("Saved campaign metadata.")

    def save_world_and_notes(self) -> None:
        if not self.active_campaign_slug:
            self.log_system("Select or create a campaign before saving world notes.")
            return
        world_input = self.world_overview_text.toPlainText().strip()
        notes_input = self.campaign_notes_text.toPlainText().strip()
        self._run_background_task(
            title="Refine World Notes",
            initial_message="Refining world overview and campaign notes",
            task=lambda progress_callback=None: self.authoring_service.improve_world_and_notes(
                self.active_campaign_slug,
                world_input,
                notes_input,
                progress_callback=progress_callback,
            ),
            on_success=lambda result: self._finish_world_and_notes(result),
        )

    def _finish_world_and_notes(self, result: tuple[str, str, str]) -> None:
        world_output, notes_output, mode = result
        self.repository.save_world_overview(self.active_campaign_slug, world_output)
        self.repository.save_campaign_notes(self.active_campaign_slug, notes_output)
        self.world_overview_text.setPlainText(world_output)
        self.campaign_notes_text.setPlainText(notes_output)
        self.refresh_status()
        self.log_system(f"Saved world overview and campaign notes ({mode}).")
        if mode != "ai":
            self._log_ai_fallback(self.authoring_service.provider_error)

    def continue_iterating_campaign(self) -> None:
        if not self.active_campaign_slug:
            self.log_system("Select or build a campaign before continuing iteration.")
            return
        if not self._ensure_ruleset_ready(self.active_campaign_slug, "Continue Iterating Campaign"):
            self.refresh_status()
            return
        brief = self.ai_campaign_brief.toPlainText().strip()
        if not brief:
            self.log_system("Enter a campaign brief before running iteration.")
            return
        self._run_background_task(
            title="Continue Campaign Iteration",
            initial_message="Running iterative AI refinement for selected campaign",
            task=lambda progress_callback=None: self.campaign_builder.generate_campaign_foundation(
                self.active_campaign_slug,
                brief=brief,
                require_ai=True,
                progress_callback=progress_callback,
            ),
            on_success=lambda result: self._finish_continue_iteration(result),
            on_failure=lambda reason: self._finish_background_failure("Continue iteration", reason),
        )

    def _finish_continue_iteration(self, result: dict[str, Any]) -> None:
        self.world_overview_text.setPlainText(self.repository.read_world_overview(self.active_campaign_slug))
        self.campaign_notes_text.setPlainText(self.repository.read_campaign_notes(self.active_campaign_slug))
        self.campaign_plot_text.setPlainText(self.repository.read_campaign_plot(self.active_campaign_slug))
        self.refresh_browsers()
        self.refresh_status()
        role_alias_count, ancestry_alias_count = self._campaign_profile_alias_counts(self.active_campaign_slug)
        self.log_system(
            "Continue iteration complete "
            f"({result.get('mode', 'unknown')}): lore {result.get('lore', 0)}, "
            f"locations {result.get('locations', 0)}, factions {result.get('factions', 0)}, "
            f"npcs {result.get('npcs', 0)}, class aliases {role_alias_count}, species aliases {ancestry_alias_count}."
        )

    def _looks_like_directive_message(self, message: str) -> bool:
        lowered = message.strip().lower()
        if not lowered:
            return False
        if lowered.endswith("?") and len(lowered.split()) <= 12:
            return False
        directive_tokens = [
            "change",
            "update",
            "add",
            "remove",
            "replace",
            "revise",
            "rewrite",
            "expand",
            "generate",
            "create",
            "make",
            "tweak",
            "adjust",
            "no more questions",
            "dont ask",
            "don't ask",
            "instead",
        ]
        if any(token in lowered for token in directive_tokens):
            return True
        return len(lowered.split()) >= 10 and not lowered.endswith("?")

    def refresh_worldbuild_chat(self) -> None:
        if not self.active_campaign_slug:
            self.worldbuild_chat_log.setPlainText("")
            return
        session = self.campaign_builder.get_interactive_worldbuild(self.active_campaign_slug)
        conversation = session.get("conversation", []) if isinstance(session, dict) else []
        lines: list[str] = []
        if isinstance(conversation, list):
            for item in conversation:
                if not isinstance(item, dict):
                    continue
                role = str(item.get("role", "")).strip().lower()
                content = str(item.get("content", "")).strip()
                if not content:
                    continue
                speaker = "You" if role == "user" else "Builder AI"
                lines.append(f"{speaker}: {content}")
                lines.append("")
        if not lines:
            lines = ["No interactive worldbuild session yet."]
        self.worldbuild_chat_log.setPlainText("\n".join(lines).strip())

    def browse_rulebook_file(self) -> None:
        selected_path, _ = QFileDialog.getOpenFileName(
            self,
            "Select Ruleset Source File",
            str(Path.home()),
            "Ruleset Files (*.txt *.md *.docx *.pdf);;All Files (*)",
        )
        if selected_path:
            self.rulebook_path_input.setText(selected_path)

    def browse_rulebook_folder(self) -> None:
        selected_path = QFileDialog.getExistingDirectory(
            self,
            "Select Ruleset Source Folder",
            str(Path.home()),
        )
        if selected_path:
            self.rulebook_folder_input.setText(selected_path)

    def ingest_rulebook_path(self) -> None:
        raw_path = self.rulebook_path_input.text().strip()
        if not raw_path:
            self.log_system("Ruleset file path is empty.")
            return
        self._ingest_rulebook(Path(raw_path).expanduser())

    def ingest_sample_rulebook(self) -> None:
        self._ingest_rulebook(ROOT / "data" / "rulebooks" / "sample_rulebook.txt")

    def _ingest_rulebook(self, path: Path) -> None:
        if not path.exists():
            self.log_system(f"Ruleset file path not found: {path}")
            return
        self._run_background_task(
            title="Ingest Ruleset",
            initial_message=f"Ingesting {path.name}",
            task=lambda progress_callback=None: self.ingest_service.ingest_rulebook(
                path,
                campaign_slug=None,
                progress_callback=progress_callback,
            ),
            on_success=lambda name: self._finish_rulebook_ingest(name),
        )

    def _finish_rulebook_ingest(self, name: str) -> None:
        mode = self.ingest_service.last_mode
        self.selected_rulebook_slug = self.ingest_service.last_rulebook_slug or slugify(name)
        self.log_system(f"Ingested ruleset '{name}' as '{self.selected_rulebook_slug}' ({mode}).")
        index_payload = self.ingest_service.last_rules_index_payload if isinstance(self.ingest_service.last_rules_index_payload, dict) else {}
        if index_payload:
            class_count = len(index_payload.get("classes_or_jobs", [])) if isinstance(index_payload.get("classes_or_jobs", []), list) else 0
            species_count = len(index_payload.get("species_or_ancestries", [])) if isinstance(index_payload.get("species_or_ancestries", []), list) else 0
            background_count = len(index_payload.get("backgrounds", [])) if isinstance(index_payload.get("backgrounds", []), list) else 0
            self.log_system(
                "Rules index extracted: "
                f"{class_count} classes/jobs, {species_count} species/ancestries, {background_count} backgrounds."
            )
        if self.active_campaign_slug:
            self.log_system(
                f"To use this ruleset in '{self.active_campaign_slug}', select it and click 'Select Ruleset For Campaign'."
            )
        if mode != "ai":
            self._log_ai_fallback(self.ingest_service.provider_error)
        self.refresh_browsers()
        self.refresh_status()

    def ingest_rulebook_folder(self) -> None:
        raw_path = self.rulebook_folder_input.text().strip()
        if not raw_path:
            self.log_system("Ruleset folder path is empty.")
            return
        folder = Path(raw_path).expanduser()
        self._run_background_task(
            title="Ingest Ruleset Folder",
            initial_message=f"Ingesting folder {folder.name}",
            task=lambda progress_callback=None: self.ingest_service.ingest_rulebook_directory(
                folder,
                campaign_slug=None,
                progress_callback=progress_callback,
            ),
            on_success=lambda results: self._finish_rulebook_folder_ingest(folder, results),
        )

    def _finish_rulebook_folder_ingest(self, folder: Path, results: list[dict[str, Any]]) -> None:
        ingested = [item for item in results if item.get("status") == "ingested"]
        failed = [item for item in results if item.get("status") == "failed"]
        skipped = [item for item in results if item.get("status") == "skipped"]
        self.log_system(
            f"Ruleset folder processed: {len(ingested)} sources ingested, {len(skipped)} skipped, {len(failed)} failed."
        )
        for item in results:
            source = Path(item.get("file", "")).name
            status = item.get("status")
            if status == "ingested":
                self.log_system(
                    f"OK {source} -> {item.get('name', 'unknown')} ({item.get('slug', 'unknown-slug')}) "
                    f"[{item.get('mode', 'heuristic')}]"
                )
            elif status == "skipped":
                self.log_system(f"SKIP {source} -> {item.get('reason', 'skipped')}")
            else:
                self.log_system(f"FAIL {source} -> {item.get('reason', 'unknown failure')}")
        if ingested:
            first_slug = str(ingested[0].get("slug", "")).strip()
            if first_slug:
                self.selected_rulebook_slug = first_slug
        if self.active_campaign_slug and ingested:
            self.log_system(
                "Ruleset was ingested but not auto-selected. Select it and click 'Select Ruleset For Campaign'."
            )
        self.refresh_browsers()
        self.refresh_status()

    def attach_selected_rulebook(self) -> None:
        if not self.active_campaign_slug:
            self.log_system("Select a campaign before selecting a ruleset.")
            return
        if not self.selected_rulebook_slug:
            self.log_system("Select a ruleset from the browser first.")
            return
        self.repository.attach_rulebook(self.active_campaign_slug, self.selected_rulebook_slug)
        self.repository.rebuild_active_rules(self.active_campaign_slug)
        self._run_background_task(
            title="Refresh Campaign Ruleset Compendium",
            initial_message="Refreshing merged campaign rules after selection",
            task=lambda progress_callback=None: self.ingest_service.refresh_campaign_ruleset_compendium(
                self.active_campaign_slug,
                require_ai=True,
                progress_callback=progress_callback,
            ),
            on_success=lambda result: self._finish_ruleset_attachment(result, attached=True),
            on_failure=lambda reason: self._finish_background_failure("Ruleset compendium update", reason),
        )

    def detach_selected_rulebook(self) -> None:
        if not self.active_campaign_slug:
            self.log_system("Select a campaign before deselecting rulesets.")
            return
        if not self.selected_rulebook_slug:
            self.log_system("Select a ruleset from the browser first.")
            return
        self.repository.detach_rulebook(self.active_campaign_slug, self.selected_rulebook_slug)
        self.repository.rebuild_active_rules(self.active_campaign_slug)
        self._run_background_task(
            title="Refresh Campaign Ruleset Compendium",
            initial_message="Refreshing merged campaign rules after selection change",
            task=lambda progress_callback=None: self.ingest_service.refresh_campaign_ruleset_compendium(
                self.active_campaign_slug,
                require_ai=True,
                progress_callback=progress_callback,
            ),
            on_success=lambda result: self._finish_ruleset_attachment(result, attached=False),
            on_failure=lambda reason: self._finish_background_failure("Ruleset compendium update", reason),
        )

    def ingest_module_path(self) -> None:
        raw_path = self.module_path_input.text().strip()
        if not raw_path:
            self.log_system("Module path is empty.")
            return
        self._ingest_module(Path(raw_path).expanduser())

    def browse_module_file(self) -> None:
        selected_path, _ = QFileDialog.getOpenFileName(
            self,
            "Select Module File",
            str(Path.home()),
            "Module Files (*.txt *.md *.docx *.pdf);;All Files (*)",
        )
        if selected_path:
            self.module_path_input.setText(selected_path)

    def ingest_sample_module(self) -> None:
        self._ingest_module(ROOT / "data" / "modules" / "sample_module.txt")

    def _ingest_module(self, path: Path) -> None:
        if not path.exists():
            self.log_system(f"Module path not found: {path}")
            return
        self._run_background_task(
            title="Ingest Module",
            initial_message=f"Ingesting module {path.name}",
            task=lambda progress_callback=None: self.ingest_service.ingest_module(
                path,
                campaign_slug=self.active_campaign_slug,
                progress_callback=progress_callback,
            ),
            on_success=lambda name: self._finish_module_ingest(name),
        )

    def _finish_module_ingest(self, name: str) -> None:
        self.active_module_slug = slugify(name)
        mode = self.ingest_service.last_mode
        self.log_system(f"Ingested module '{name}' ({mode}).")
        if mode != "ai":
            self._log_ai_fallback(self.ingest_service.provider_error)
        self.refresh_browsers()
        self.refresh_status()

    def _finish_ruleset_attachment(self, result: dict[str, Any], attached: bool) -> None:
        self.log_system(
            "Updated campaign ruleset compendium "
            f"({result.get('mode', 'unknown')}, {result.get('sources', 0)} sources)."
        )
        self.refresh_browsers()
        self.refresh_status()
        action = "Selected" if attached else "Deselected"
        self.log_system(f"{action} ruleset '{self.selected_rulebook_slug}' for campaign use.")

    def set_active_module_from_browser(self) -> None:
        if not self.active_campaign_slug:
            self.log_system("Select a campaign before setting an active module.")
            return
        if not self.selected_module_browser_slug:
            self.log_system("Select a module from the browser first.")
            return
        self.repository.set_active_module(self.active_campaign_slug, self.selected_module_browser_slug)
        self.active_module_slug = self.selected_module_browser_slug
        self.refresh_browsers()
        self.refresh_status()
        self.log_system(f"Set active module to '{self.selected_module_browser_slug}'.")

    def clear_active_module(self) -> None:
        if not self.active_campaign_slug:
            self.log_system("Select a campaign before clearing the active module.")
            return
        self.repository.clear_active_module(self.active_campaign_slug)
        self.active_module_slug = None
        self.refresh_browsers()
        self.refresh_status()
        self.log_system("Cleared active module.")

    def reveal_module_fact(self) -> None:
        if not self.active_campaign_slug or not self.active_module_slug:
            self.log_system("Select a campaign with an active module before revealing facts.")
            return
        fact = self.module_reveal_input.text().strip()
        if not fact:
            self.log_system("Module reveal text is empty.")
            return
        self.repository.reveal_module_fact(self.active_campaign_slug, self.active_module_slug, fact)
        self.module_reveal_input.setText("")
        self.refresh_status()
        self.log_system("Revealed a module fact.")

    def set_provider_model(self, model: str, reasoning_effort: str = "auto") -> None:
        self.provider_model_input.setText(model)
        target = reasoning_display_value(reasoning_effort)
        index = self.provider_reasoning_input.findText(target)
        self.provider_reasoning_input.setCurrentIndex(index if index >= 0 else 0)
        self.refresh_provider_model_presets()
        self.log_system(f"Set provider model to '{model}' with reasoning '{target}'.")

    def configure_provider_codex(self) -> None:
        provider_record = get_provider_record("codex")
        self.provider_name_input.setText("codex")
        self.provider_model_input.setText(str(provider_record.get("default_model", "gpt-5.3-codex")))
        self.provider_base_url_input.setText("")
        self.provider_env_input.setText("")
        self.provider_reasoning_input.setCurrentText("very high")
        self.refresh_provider_model_presets()
        self.save_runtime_settings()
        self.log_system("Configured Codex login mode and applied settings.")

    def configure_provider_openai(self) -> None:
        provider_record = get_provider_record("openai")
        self.provider_name_input.setText("openai")
        self.provider_model_input.setText(str(provider_record.get("default_model", "gpt-5")))
        self.provider_base_url_input.setText(str(provider_record.get("default_base_url", "https://api.openai.com/v1")))
        self.provider_env_input.setText(str(provider_record.get("default_api_key_env", "OPENAI_API_KEY")))
        self.provider_reasoning_input.setCurrentText("auto")
        self.refresh_provider_model_presets()
        self.save_runtime_settings()
        self.log_system("Configured OpenAI API mode and applied settings.")

    def configure_provider_ollama(self) -> None:
        provider_record = get_provider_record("ollama")
        self.provider_name_input.setText("ollama")
        self.provider_base_url_input.setText(str(provider_record.get("default_base_url", "http://localhost:11434/v1")))
        self.provider_env_input.setText("")
        self.provider_reasoning_input.setCurrentText("auto")
        self.provider_model_input.setText(str(provider_record.get("default_model", "")))
        self.refresh_provider_model_presets()
        self.save_runtime_settings()
        self.refresh_local_models()
        self.log_system("Configured Ollama local model mode and applied settings.")

    def configure_provider_lmstudio(self) -> None:
        provider_record = get_provider_record("lmstudio")
        self.provider_name_input.setText("lmstudio")
        self.provider_base_url_input.setText(str(provider_record.get("default_base_url", "http://localhost:1234/v1")))
        self.provider_env_input.setText("")
        self.provider_reasoning_input.setCurrentText("auto")
        self.provider_model_input.setText(str(provider_record.get("default_model", "")))
        self.refresh_provider_model_presets()
        self.save_runtime_settings()
        self.refresh_local_models()
        self.log_system("Configured LM Studio local model mode and applied settings.")

    def apply_provider_model_preset(self, index: int) -> None:
        if index < 0:
            return
        model = str(self.provider_model_preset_combo.itemData(index) or "").strip()
        if not model:
            return
        self.provider_model_input.setText(model)
        self.refresh_provider_model_presets()
        self.log_system(f"Applied model preset '{model}'.")

    def refresh_provider_model_presets(self, discovered_models: list[str] | None = None) -> None:
        provider_name = self.provider_name_input.text().strip().lower()
        provider_base_url = self.provider_base_url_input.text().strip()
        provider_token = provider_name or ("local-openai" if provider_base_url else "offline")
        provider_record = get_provider_record(provider_token)
        recommended_models = provider_record.get("recommended_models", [])
        if not isinstance(recommended_models, list):
            recommended_models = []
        discovered_models = [str(item).strip() for item in (discovered_models or []) if str(item).strip()]
        combined_models: list[str] = []
        if discovered_models:
            combined_models.extend(discovered_models)
        for model in recommended_models:
            model_id = str(model).strip()
            if model_id and model_id not in combined_models:
                combined_models.append(model_id)
        default_model = str(provider_record.get("default_model", "")).strip()
        if not combined_models and default_model:
            combined_models.append(default_model)

        self.provider_model_preset_combo.blockSignals(True)
        try:
            self.provider_model_preset_combo.clear()
            if combined_models:
                self.provider_model_preset_combo.addItem("Select a model preset", "")
                for model in combined_models:
                    self.provider_model_preset_combo.addItem(model, model)
            else:
                self.provider_model_preset_combo.addItem("No model presets available", "")
            current_model = self.provider_model_input.text().strip()
            if current_model == "local-fallback":
                current_model = ""
            selected_model = current_model or default_model
            if selected_model and not current_model:
                self.provider_model_input.setText(selected_model)
            if selected_model:
                index = self.provider_model_preset_combo.findData(selected_model)
                if index >= 0:
                    self.provider_model_preset_combo.setCurrentIndex(index)
        finally:
            self.provider_model_preset_combo.blockSignals(False)

        description = str(provider_record.get("description", "")).strip()
        backend = str(provider_record.get("backend", "")).strip()
        hint_lines = []
        if description:
            hint_lines.append(description)
        if backend in {"openai_http", "openai"} and provider_token in {"local-openai", "ollama", "lmstudio"}:
            hint_lines.append("Start the local server, then refresh to load exact model ids from /v1/models.")
            hint_lines.append("Preset labels are recommendations; discovery will replace them with the exact runtime ids.")
        if combined_models:
            source_label = "discovered" if discovered_models else "configured"
            hint_lines.append(f"Model presets from {source_label} settings: {', '.join(combined_models[:8])}.")
        elif default_model:
            hint_lines.append(f"Default model: {default_model}.")
        self.provider_model_hint.setText(" ".join(hint_lines))
        self.provider_setup_text.setPlainText(
            self._build_provider_setup_guide(
                provider_token=provider_token,
                provider_record=provider_record,
                selected_model=selected_model,
                base_url=provider_base_url,
            )
        )

    def set_ingest_provider_model(self, model: str, reasoning_effort: str = "auto") -> None:
        self.ingest_provider_model_input.setText(model)
        target = reasoning_display_value(reasoning_effort)
        index = self.ingest_provider_reasoning_input.findText(target)
        self.ingest_provider_reasoning_input.setCurrentIndex(index if index >= 0 else 0)
        self.refresh_ingest_provider_model_presets()
        self.log_system(f"Set ingest provider model to '{model}' with reasoning '{target}'.")

    def configure_ingest_provider_local(self) -> None:
        provider_record = get_provider_record("local-openai")
        self.ingest_use_runtime_checkbox.setChecked(False)
        self.ingest_provider_name_input.setText("local-openai")
        self.ingest_provider_model_input.setText(str(provider_record.get("default_model", "")))
        self.ingest_provider_base_url_input.setText(str(provider_record.get("default_base_url", "")))
        self.ingest_provider_env_input.setText("")
        self.ingest_provider_reasoning_input.setCurrentText("auto")
        self.refresh_ingest_provider_model_presets()
        self._sync_ingest_provider_controls()
        self.log_system("Configured local extraction provider mode.")

    def configure_ingest_provider_ollama(self) -> None:
        provider_record = get_provider_record("ollama")
        self.ingest_use_runtime_checkbox.setChecked(False)
        self.ingest_provider_name_input.setText("ollama")
        self.ingest_provider_base_url_input.setText(str(provider_record.get("default_base_url", "http://localhost:11434/v1")))
        self.ingest_provider_env_input.setText("")
        self.ingest_provider_reasoning_input.setCurrentText("auto")
        self.ingest_provider_model_input.setText(str(provider_record.get("default_model", "")))
        self.refresh_ingest_provider_model_presets()
        self._sync_ingest_provider_controls()
        self.log_system("Configured Ollama as the ingest provider.")

    def configure_ingest_provider_lmstudio(self) -> None:
        provider_record = get_provider_record("lmstudio")
        self.ingest_use_runtime_checkbox.setChecked(False)
        self.ingest_provider_name_input.setText("lmstudio")
        self.ingest_provider_base_url_input.setText(str(provider_record.get("default_base_url", "http://localhost:1234/v1")))
        self.ingest_provider_env_input.setText("")
        self.ingest_provider_reasoning_input.setCurrentText("auto")
        self.ingest_provider_model_input.setText(str(provider_record.get("default_model", "")))
        self.refresh_ingest_provider_model_presets()
        self._sync_ingest_provider_controls()
        self.log_system("Configured LM Studio as the ingest provider.")

    def apply_ingest_provider_model_preset(self, index: int) -> None:
        if index < 0:
            return
        model = str(self.ingest_provider_model_preset_combo.itemData(index) or "").strip()
        if not model:
            return
        self.ingest_provider_model_input.setText(model)
        self.refresh_ingest_provider_model_presets()
        self.log_system(f"Applied ingest model preset '{model}'.")

    def refresh_ingest_provider_model_presets(self, discovered_models: list[str] | None = None) -> None:
        if self.ingest_use_runtime_checkbox.isChecked():
            runtime_provider = self.provider_name_input.text().strip().lower()
            runtime_base_url = self.provider_base_url_input.text().strip()
            provider_token = runtime_provider or ("local-openai" if runtime_base_url else "offline")
        else:
            provider_token = self._ingest_provider_token()
            runtime_base_url = self.ingest_provider_base_url_input.text().strip()
        provider_record = get_provider_record(provider_token)
        recommended_models = provider_record.get("recommended_models", [])
        if not isinstance(recommended_models, list):
            recommended_models = []
        discovered_models = [str(item).strip() for item in (discovered_models or []) if str(item).strip()]
        combined_models: list[str] = []
        if discovered_models:
            combined_models.extend(discovered_models)
        for model in recommended_models:
            model_id = str(model).strip()
            if model_id and model_id not in combined_models:
                combined_models.append(model_id)
        default_model = str(provider_record.get("default_model", "")).strip()
        if not combined_models and default_model:
            combined_models.append(default_model)

        self.ingest_provider_model_preset_combo.blockSignals(True)
        try:
            self.ingest_provider_model_preset_combo.clear()
            if combined_models:
                self.ingest_provider_model_preset_combo.addItem("Select a model preset", "")
                for model in combined_models:
                    self.ingest_provider_model_preset_combo.addItem(model, model)
            else:
                self.ingest_provider_model_preset_combo.addItem("No model presets available", "")
            current_model = self.ingest_provider_model_input.text().strip()
            if current_model == "local-fallback":
                current_model = ""
            selected_model = current_model or default_model
            if selected_model and not current_model:
                self.ingest_provider_model_input.setText(selected_model)
            if selected_model:
                index = self.ingest_provider_model_preset_combo.findData(selected_model)
                if index >= 0:
                    self.ingest_provider_model_preset_combo.setCurrentIndex(index)
        finally:
            self.ingest_provider_model_preset_combo.blockSignals(False)

        description = str(provider_record.get("description", "")).strip()
        backend = str(provider_record.get("backend", "")).strip()
        hint_lines = []
        if description:
            hint_lines.append(description)
        if backend in {"openai_http", "openai"} and provider_token in {"local-openai", "ollama", "lmstudio"}:
            hint_lines.append("Start the local server, then refresh to load exact model ids from /v1/models.")
            hint_lines.append("Preset labels are recommendations; discovery will replace them with the exact runtime ids.")
        if combined_models:
            source_label = "discovered" if discovered_models else "configured"
            hint_lines.append(f"Model presets from {source_label} settings: {', '.join(combined_models[:8])}.")
        elif default_model:
            hint_lines.append(f"Default model: {default_model}.")
        if self.ingest_use_runtime_checkbox.isChecked():
            hint_lines.append("Using the runtime provider for ingest / extraction.")
        self.ingest_provider_model_hint.setText(" ".join(hint_lines))
        self.ingest_provider_setup_text.setPlainText(
            self._build_provider_setup_guide(
                provider_token=provider_token,
                provider_record=provider_record,
                selected_model=selected_model,
                base_url=runtime_base_url,
            )
        )

    def _build_provider_setup_guide(
        self,
        *,
        provider_token: str,
        provider_record: dict[str, object],
        selected_model: str,
        base_url: str,
    ) -> str:
        recommended_models = provider_record.get("recommended_models", [])
        if not isinstance(recommended_models, list):
            recommended_models = []
        fallback_model = selected_model or (str(recommended_models[0]).strip() if recommended_models else "")

        if provider_token == "ollama":
            target_model = fallback_model or "qwen2.5"
            return "\n".join(
                [
                    "You install the Ollama model yourself; the app does not download model weights.",
                    f"1. In PowerShell run: ollama pull {target_model}",
                    "2. Make sure the Ollama local server is running.",
                    "3. In this app, click 'Refresh Discovered Models'.",
                    "4. Use the discovered model id for play, ingestion, and campaign building.",
                    "Smaller fallback example: ollama pull phi3:mini",
                ]
            )

        if provider_token == "lmstudio":
            search_model = fallback_model or "Qwen/Qwen2.5-7B-Instruct"
            return "\n".join(
                [
                    "You install the LM Studio model yourself; the app does not download model weights.",
                    "1. Open LM Studio and go to Discover.",
                    f"2. Search for: {search_model}",
                    "3. Download an instruct-capable model or quantization that your machine can run.",
                    "4. Load it in LM Studio and start the local server.",
                    "5. In this app, click 'Refresh Discovered Models' and use the discovered runtime id.",
                ]
            )

        if provider_token == "local-openai":
            search_hint = fallback_model or "Qwen/Qwen2.5-7B-Instruct"
            return "\n".join(
                [
                    "This mode assumes you run your own OpenAI-compatible local server.",
                    "1. Install and start the model in that server yourself.",
                    f"2. Suggested model family to load: {search_hint}",
                    f"3. Set the Base URL here to that server ({base_url or 'for example http://localhost:8000/v1'}).",
                    "4. Click 'Refresh Discovered Models' and use the exact returned model id.",
                ]
            )

        if provider_token == "codex":
            return "\n".join(
                [
                    "Codex mode does not pull a local model.",
                    "1. Click 'Start Codex Login'.",
                    "2. Finish ChatGPT sign-in in the spawned terminal.",
                    "3. Click 'Check Codex Login Status'.",
                    "4. Pick the GPT/Codex model version you want from the preset dropdown.",
                    "5. 'Very High' maps to xhigh and will be downgraded automatically if the selected model does not support it.",
                ]
            )

        if provider_token == "openai":
            return "\n".join(
                [
                    "OpenAI mode does not use a local model pull.",
                    "1. Paste or set your OpenAI API key.",
                    "2. Click 'Apply API Key To Session' or save it in your environment.",
                    "3. Choose the OpenAI model you want to use.",
                ]
            )

        return "\n".join(
            [
                "Offline mode uses deterministic local fallback logic only.",
                "Switch to Codex, OpenAI, Ollama, LM Studio, or local-openai to use an LLM.",
            ]
        )

    def _discover_provider_models(
        self,
        provider_name: str,
        provider_base_url: str,
        provider_model: str,
        provider_env: str,
        provider_reasoning: str,
        progress_callback: Callable[[int, str], None] | None = None,
    ) -> list[str]:
        provider_name = provider_name.strip().lower() or "local-openai"
        if provider_name not in {"local-openai", "openai", "ollama", "lmstudio"} and not provider_base_url.strip():
            raise ValueError("set a local OpenAI-compatible provider first.")
        if progress_callback is not None:
            progress_callback(10, "Creating provider")
        temp_settings = AppSettings(
            data_dir=self.settings.data_dir,
            provider=ProviderSettings(
                name=provider_name,
                model=provider_model,
                api_key_env=provider_env,
                base_url=provider_base_url,
                reasoning_effort=provider_reasoning,
            ),
            retrieval_max_chunks=self.settings.retrieval_max_chunks,
            story_update_interval_turns=self.settings.story_update_interval_turns,
        )
        temp_provider = create_provider(temp_settings.provider)
        if not hasattr(temp_provider, "list_models"):
            raise RuntimeError("Selected provider does not support model discovery.")
        if progress_callback is not None:
            progress_callback(55, "Querying available models")
        models = temp_provider.list_models()
        if progress_callback is not None:
            progress_callback(90, f"Found {len(models)} models")
        return models

    def refresh_local_models(self) -> None:
        provider_name = self.provider_name_input.text().strip().lower()
        provider_base_url = self.provider_base_url_input.text().strip()
        if provider_name not in {"local-openai", "openai", "ollama", "lmstudio"} and not provider_base_url:
            self.log_system("Local model refresh skipped: set a local OpenAI-compatible provider first.")
            return
        self._run_background_task(
            title="Refresh Local Models",
            initial_message="Discovering runtime models",
            task=lambda progress_callback=None: self._discover_provider_models(
                provider_name=provider_name or "local-openai",
                provider_base_url=provider_base_url,
                provider_model=self.provider_model_input.text().strip(),
                provider_env=self.provider_env_input.text().strip(),
                provider_reasoning=reasoning_storage_value(self.provider_reasoning_input.currentText()),
                progress_callback=progress_callback,
            ),
            on_success=self._finish_refresh_local_models,
            on_failure=lambda reason: self._finish_background_failure("Local model refresh", reason),
        )

    def _finish_refresh_local_models(self, models: list[str]) -> None:
        if not models:
            self.log_system("Local provider is reachable, but no models were returned.")
            self.refresh_provider_model_presets()
            return
        current_model = self.provider_model_input.text().strip()
        if current_model == "local-fallback":
            current_model = ""
        model_changed = False
        if not current_model or current_model not in models:
            self.provider_model_input.setText(models[0])
            model_changed = True
        self.refresh_provider_model_presets(discovered_models=models)
        self.log_system("Local models discovered: " + ", ".join(models[:12]))
        if model_changed:
            self.save_runtime_settings()

    def refresh_ingest_local_models(self) -> None:
        if self.ingest_use_runtime_checkbox.isChecked():
            self.log_system("Ingest model refresh skipped: ingest is inheriting the runtime provider.")
            return
        provider_name = self.ingest_provider_name_input.text().strip().lower()
        provider_base_url = self.ingest_provider_base_url_input.text().strip()
        if provider_name not in {"local-openai", "openai", "ollama", "lmstudio"} and not provider_base_url:
            self.log_system("Ingest model refresh skipped: set a local OpenAI-compatible ingest provider first.")
            return
        self._run_background_task(
            title="Refresh Ingest Models",
            initial_message="Discovering ingest models",
            task=lambda progress_callback=None: self._discover_provider_models(
                provider_name=provider_name or "local-openai",
                provider_base_url=provider_base_url,
                provider_model=self.ingest_provider_model_input.text().strip(),
                provider_env=self.ingest_provider_env_input.text().strip(),
                provider_reasoning=reasoning_storage_value(self.ingest_provider_reasoning_input.currentText()),
                progress_callback=progress_callback,
            ),
            on_success=self._finish_refresh_ingest_models,
            on_failure=lambda reason: self._finish_background_failure("Ingest model refresh", reason),
        )

    def _finish_refresh_ingest_models(self, models: list[str]) -> None:
        if not models:
            self.log_system("Ingest provider is reachable, but no models were returned.")
            self.refresh_ingest_provider_model_presets()
            return
        current_model = self.ingest_provider_model_input.text().strip()
        if current_model == "local-fallback":
            current_model = ""
        model_changed = False
        if not current_model or current_model not in models:
            self.ingest_provider_model_input.setText(models[0])
            model_changed = True
        self.refresh_ingest_provider_model_presets(discovered_models=models)
        self.log_system("Ingest models discovered: " + ", ".join(models[:12]))
        if model_changed:
            self.save_runtime_settings()

    def apply_session_api_key(self) -> None:
        api_key = self.api_key_input.text().strip()
        if not api_key:
            self.log_system("API key input is empty.")
            return
        env_name = self.provider_env_input.text().strip() or "OPENAI_API_KEY"
        os.environ[env_name] = api_key
        self.api_key_input.setText("")
        if self.provider_name_input.text().strip().lower() != "openai":
            self.provider_name_input.setText("openai")
        self.provider_base_url_input.setText("https://api.openai.com/v1")
        self.provider_reasoning_input.setCurrentText("auto")
        self.save_runtime_settings()
        self.log_system(f"Applied API key to session env var '{env_name}' and applied settings.")

    def check_codex_login_status(self) -> None:
        codex_exe = find_codex_executable()
        if not codex_exe:
            self.log_system("Codex login status check failed: codex executable not found.")
            self.log_system("Install Codex CLI, or add codex to PATH, or set CODEX_CLI_PATH in your environment.")
            return
        self.log_system(f"Using codex executable: {codex_exe}")
        try:
            completed = subprocess.run(
                [codex_exe, "login", "status"],
                capture_output=True,
                text=False,
                timeout=30,
                check=False,
            )
        except Exception as exc:
            self.log_system(f"Failed to check Codex login status: {exc}")
            return

        stdout_text = (completed.stdout or b"").decode("utf-8", errors="replace")
        stderr_text = (completed.stderr or b"").decode("utf-8", errors="replace")
        combined = "\n".join(
            part.strip() for part in [stdout_text, stderr_text] if part.strip()
        )
        if completed.returncode == 0:
            self.log_system("Codex login status: logged in.")
        else:
            self.log_system("Codex login status: not logged in.")
            self.log_system("Click 'Start Codex Login', complete sign-in, then click 'Check Codex Login Status' again.")
        if combined:
            self.log_system(f"Codex output: {combined.splitlines()[-1]}")

    def start_codex_login(self) -> None:
        codex_exe = find_codex_executable()
        if not codex_exe:
            self.log_system("Failed to start Codex login: codex executable not found.")
            self.log_system("Install Codex CLI, or add codex to PATH, or set CODEX_CLI_PATH in your environment.")
            return
        self.log_system(f"Using codex executable: {codex_exe}")
        try:
            creation_flags = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
            subprocess.Popen([codex_exe, "login"], creationflags=creation_flags)
        except Exception as exc:
            self.log_system(f"Failed to start Codex login: {exc}")
            return
        self.log_system("Started Codex login in a new terminal window. Complete sign-in, then click 'Check Codex Login Status'.")

    def save_runtime_settings(self) -> None:
        provider_base_url = self.provider_base_url_input.text().strip()
        provider_name = self.provider_name_input.text().strip()
        if not provider_name:
            provider_name = "local-openai" if provider_base_url else "offline"
        provider_model = self.provider_model_input.text().strip()
        if provider_model == "local-fallback":
            provider_model = ""
        provider_env = self.provider_env_input.text().strip()
        provider_reasoning = reasoning_storage_value(self.provider_reasoning_input.currentText())
        provider_workspace_agentic = self.provider_workspace_agentic_checkbox.isChecked()
        if provider_name.lower() == "openai" and not provider_env:
            provider_env = "OPENAI_API_KEY"
        ingest_provider = None
        if not self.ingest_use_runtime_checkbox.isChecked():
            ingest_provider_base_url = self.ingest_provider_base_url_input.text().strip()
            ingest_provider_name = self.ingest_provider_name_input.text().strip()
            if not ingest_provider_name:
                ingest_provider_name = "local-openai" if ingest_provider_base_url else "offline"
            ingest_provider_model = self.ingest_provider_model_input.text().strip()
            if ingest_provider_model == "local-fallback":
                ingest_provider_model = ""
            ingest_provider_env = self.ingest_provider_env_input.text().strip()
            ingest_provider_reasoning = reasoning_storage_value(self.ingest_provider_reasoning_input.currentText())
            if ingest_provider_name.lower() == "openai" and not ingest_provider_env:
                ingest_provider_env = "OPENAI_API_KEY"
            ingest_provider = ProviderSettings(
                name=ingest_provider_name,
                model=ingest_provider_model,
                api_key_env=ingest_provider_env,
                base_url=ingest_provider_base_url,
                reasoning_effort=ingest_provider_reasoning,
                workspace_agentic=self.ingest_provider_workspace_agentic_checkbox.isChecked(),
            )
        try:
            retrieval_max = int(self.retrieval_max_input.text().strip() or str(self.settings.retrieval_max_chunks))
        except ValueError:
            self.log_system("Retrieval max chunks must be an integer.")
            return
        try:
            story_interval = int(self.story_interval_input.text().strip() or str(self.settings.story_update_interval_turns))
        except ValueError:
            self.log_system("Major story update interval must be an integer.")
            return
        new_settings = AppSettings(
            data_dir=self.settings.data_dir,
            provider=ProviderSettings(
                name=provider_name,
                model=provider_model,
                api_key_env=provider_env,
                base_url=provider_base_url,
                reasoning_effort=provider_reasoning,
                workspace_agentic=provider_workspace_agentic,
            ),
            ingest_provider=ingest_provider,
            retrieval_max_chunks=max(1, retrieval_max),
            story_update_interval_turns=max(1, story_interval),
        )
        save_settings(new_settings)
        try:
            new_ingest_service = IngestService(self.repository, root=ROOT, settings=new_settings)
            new_session_service = SessionService(ROOT, new_settings, self.repository)
            new_campaign_builder = CampaignBuilderService(ROOT, new_settings, self.repository)
            new_authoring_service = AuthoringService(ROOT, new_settings, self.repository)
        except Exception as exc:
            self.log_system(f"Saved runtime settings, but provider initialization failed: {exc}")
            return
        self.settings = new_settings
        self.ingest_service = new_ingest_service
        self.session_service = new_session_service
        self.campaign_builder = new_campaign_builder
        self.authoring_service = new_authoring_service
        self.load_settings_form()
        self.refresh_status()
        self.log_system("Saved runtime settings.")
        provider_warning = str(getattr(self.campaign_builder.provider, "configuration_warning", "")).strip()
        if provider_warning:
            self.log_system(f"Provider warning: {provider_warning}")
        if provider_name.lower().strip() == "codex" and not self.campaign_builder.provider:
            if self.campaign_builder.provider_error:
                self.log_system(f"Codex provider warning: {self.campaign_builder.provider_error}")
            self.log_system("If Windows cannot find codex, install Codex CLI or set CODEX_CLI_PATH.")

    def send_turn(self) -> None:
        if not self.active_campaign_slug:
            self.log_system("Select or create a campaign before starting a session.")
            return
        user_message = self.message_input.toPlainText().strip()
        if not user_message:
            return
        if not self._ensure_ruleset_ready(self.active_campaign_slug, "Send Turn"):
            self.refresh_status()
            return
        self._run_background_task(
            title="Send Turn",
            initial_message="Running GM turn",
            task=lambda progress_callback=None: self.session_service.run_turn(
                self.active_campaign_slug,
                user_message,
                module_slug=self.active_module_slug,
                progress_callback=progress_callback,
            ),
            on_success=lambda result: self._finish_turn(user_message, result),
            on_failure=lambda reason: self._finish_background_failure("Send Turn", reason),
        )

    def _finish_turn(self, user_message: str, result: tuple[str, list[str]]) -> None:
        response, labels = result
        self.chat_log.append(f"Player: {user_message}")
        self.chat_log.append(f"GM: {response}")
        self.chat_log.append(f"Context: {', '.join(labels) or 'none'}")
        self.chat_log.append("")
        self.message_input.setPlainText("")
        self.refresh_status()

    def delete_selected_entity(self) -> None:
        if not self.active_campaign_slug:
            self.log_system("Select a campaign before deleting entities.")
            return
        if self.selected_character_id:
            self.repository.delete_character(self.active_campaign_slug, self.selected_character_id)
            self.log_system("Deleted selected character.")
            self.selected_character_id = None
            self.clear_character_form()
            self.refresh_browsers()
            self.refresh_status()
            return
        if self.selected_house_rule_id:
            self.repository.delete_house_rule(self.active_campaign_slug, self.selected_house_rule_id)
            self.log_system("Deleted selected house rule.")
            self.selected_house_rule_id = None
            self.refresh_browsers()
            self.refresh_status()
            return
        if self.selected_record_ref:
            record_type, record_id = self.selected_record_ref
            self.repository.delete_record(self.active_campaign_slug, record_type, record_id)
            self.log_system(f"Deleted selected {record_type} record.")
            self.selected_record_ref = None
            self.refresh_browsers()
            self.refresh_status()
            return
        self.log_system("Select a character, house rule, or record to delete.")

    def clear_current_selection(self) -> None:
        self.selected_character_id = None
        self.selected_house_rule_id = None
        self.selected_record_ref = None
        self.selected_rulebook_slug = None
        self.selected_module_browser_slug = None
        self.character_browser.clearSelection()
        self.house_rule_browser.clearSelection()
        self.record_browser.clearSelection()
        self.rulebook_browser.clearSelection()
        self.module_browser.clearSelection()
        self.refresh_status()
        self.log_system("Cleared selected item.")

    def refresh_status(self) -> None:
        if not self.active_campaign_slug:
            self.status_text.setPlainText("No campaign selected.")
            self.campaign_info_text.setPlainText("")
            self.chronicle_text.setPlainText("")
            self.session_summaries_text.setPlainText("")
            self.module_text.setPlainText("")
            self.selection_text.setPlainText("")
            self.worldbuild_chat_log.setPlainText("")
            return

        campaign = self.repository.get_campaign(self.active_campaign_slug)
        system_name = campaign.system if campaign else "generic"
        state = self.repository.load_campaign_state(self.active_campaign_slug)
        campaign_plot = self.repository.read_campaign_plot(self.active_campaign_slug)
        all_rulebooks = self.repository.list_rulebooks()
        configured_rulebooks = self.repository.get_active_rulebooks(self.active_campaign_slug)
        active_rulebooks = configured_rulebooks
        ruleset_gate_message = self._ruleset_prereq_message(self.active_campaign_slug, action_label=None)
        revealed = self.repository.get_revealed_module_facts(self.active_campaign_slug, self.active_module_slug) if self.active_module_slug else []
        conflicts = self.repository.load_house_rule_conflicts(self.active_campaign_slug)
        manifest = self.repository.get_module_manifest(self.active_module_slug) if self.active_module_slug else {}
        role_alias_count, ancestry_alias_count = self._campaign_profile_alias_counts(self.active_campaign_slug)
        suggested_trail_count = len([item for item in state.get("suggested_trails", []) if str(item).strip()])
        system_pack = load_system_pack(system_name)
        provider_record = get_provider_record(self.settings.provider.name)
        show_hidden_records = bool(getattr(self, "show_hidden_records_checkbox", None) and self.show_hidden_records_checkbox.isChecked())
        hidden_record_total = 0
        for record_type in sorted(Repository.RECORD_FOLDERS):
            hidden_record_total += len([item for item in self.repository.list_records(self.active_campaign_slug, record_type) if item.get("hidden")])

        record_counts = []
        for record_type in sorted(Repository.RECORD_FOLDERS):
            record_counts.append(f"{record_type}: {len(self.repository.list_records(self.active_campaign_slug, record_type))}")
        record_counts.append(f"characters: {len(self.repository.list_characters(self.active_campaign_slug))}")
        record_counts.append(f"house_rules: {len(self.repository.list_house_rules(self.active_campaign_slug))}")
        status_lines = [
            f"Campaign: {self.active_campaign_slug}",
            f"System: {system_name}",
            f"Provider: {self.settings.provider.name} ({self.settings.provider.model})",
            f"Provider endpoint: {self.settings.provider.base_url or 'default'}",
            f"Reasoning effort: {reasoning_display_value(self.settings.provider.reasoning_effort)}",
            f"Ingest provider: {(self.settings.ingest_provider or self.settings.provider).name} ({(self.settings.ingest_provider or self.settings.provider).model})",
            f"Ingest endpoint: {(self.settings.ingest_provider or self.settings.provider).base_url or 'inherits runtime/default'}",
            f"Provider description: {str(provider_record.get('description', '')).strip() or 'n/a'}",
            f"User data: {user_root()}",
            f"Log file: {log_file_path()}",
            f"Major story interval: {self.settings.story_update_interval_turns} turns",
            f"Rulesets ingested: {', '.join(all_rulebooks) or 'none'}",
            f"Rulesets selected: {', '.join(active_rulebooks) or 'none'}",
            f"Ruleset gate: {'READY' if not ruleset_gate_message else 'BLOCKED'}",
            f"Modules: {', '.join(self.repository.list_modules()) or 'none'}",
            f"Active module: {self.active_module_slug or 'none'}",
            f"Plot outline size: {len(campaign_plot.strip())} chars",
            f"Class profile aliases: {role_alias_count} | Species profile aliases: {ancestry_alias_count}",
            f"Suggested trails: {suggested_trail_count}",
            f"Hidden records total: {hidden_record_total} | Visible in records list: {'yes' if show_hidden_records else 'no'}",
            f"Revealed module facts: {len(revealed)}",
            f"Quest threads: {len(state.get('quest_threads', []))}",
            f"Treasure log: {len(state.get('treasure_log', []))}",
            f"Location: {state.get('current_location') or 'unknown'}",
            f"Scene: {state.get('current_scene') or 'none'}",
            f"Time: day {state.get('timekeeping', {}).get('current_day', 1)}, {state.get('timekeeping', {}).get('current_watch', 'Morning')}",
            "",
            f"Available systems: {', '.join(self.available_systems) or 'generic'}",
            f"Active system: {system_name}",
        ]
        provider_presets = provider_record.get("recommended_models", [])
        if isinstance(provider_presets, list) and provider_presets:
            status_lines.append(f"Model presets: {', '.join(str(item) for item in provider_presets[:6] if str(item).strip())}")
        if ruleset_gate_message:
            status_lines.append(f"Ruleset gate reason: {ruleset_gate_message}")
        if system_pack.get("character_guide"):
            status_lines.append(system_pack["character_guide"][:260])
        status_lines.extend(record_counts)
        self.status_text.setPlainText("\n".join(status_lines))
        self.campaign_info_text.setPlainText(self.repository.read_campaign_info(self.active_campaign_slug))
        self.chronicle_text.setPlainText(self.repository.read_chronicle(self.active_campaign_slug)[-3500:])
        self.session_summaries_text.setPlainText(self.repository.read_session_summaries(self.active_campaign_slug)[-3500:])

        module_lines: list[str] = []
        if manifest:
            module_lines.append(f"Module: {manifest.get('title', self.active_module_slug)}")
            for key, label in [
                ("hooks", "Hook"),
                ("locations", "Location"),
                ("room_keys", "Room key"),
                ("npcs", "NPC"),
                ("encounters", "Encounter"),
                ("treasures", "Treasure"),
            ]:
                values = manifest.get(key, [])
                if values:
                    module_lines.append(f"{label}: {values[0]}")
        for conflict in conflicts[:3]:
            module_lines.append(f"Conflict: {conflict.get('title', 'rule')} -> {conflict.get('message', '')}")
        for fact in revealed[:4]:
            module_lines.append(f"Revealed: {fact}")
        if not module_lines:
            module_lines.append("No module manifest or conflicts in view.")
        self.module_text.setPlainText("\n".join(module_lines))

        selection_lines: list[str] = []
        if self.selected_character_id:
            record = self.repository.get_character(self.active_campaign_slug, self.selected_character_id)
            if record:
                selection_lines.extend(
                    [
                        f"Character: {record.get('name', 'unknown')}",
                        f"Role: {record.get('role', 'adventurer')}",
                        f"Concept: {record.get('concept', 'n/a')}",
                        f"Drive: {record.get('drive', 'n/a')}",
                        "",
                        record.get("notes", "")[:900],
                    ]
                )
        elif self.selected_house_rule_id:
            house_rule = self.repository.get_house_rule(self.active_campaign_slug, self.selected_house_rule_id)
            if house_rule:
                selection_lines.extend(
                    [
                        f"House Rule: {house_rule.get('title', 'house rule')}",
                        f"Precedence: {house_rule.get('precedence', 'additive')}",
                        f"Rationale: {house_rule.get('rationale', 'n/a') or 'n/a'}",
                        "",
                        house_rule.get("text", "")[:900],
                    ]
                )
        elif self.selected_record_ref:
            record = self.repository.get_record(self.active_campaign_slug, self.selected_record_ref[0], self.selected_record_ref[1])
            if record:
                selection_lines.extend(
                    [
                        f"Record: {record.get('title', 'untitled')}",
                        f"Type: {record.get('record_type', self.selected_record_ref[0])}",
                        f"Tags: {', '.join(record.get('tags', [])) or 'none'}",
                        f"Visibility: {'hidden' if record.get('hidden') else 'public'}",
                        "",
                        record.get("body", "")[:900],
                    ]
                )
        elif self.selected_rulebook_slug:
            selection_lines.append(f"Ruleset selected: {self.selected_rulebook_slug}")
            active_set = set(active_rulebooks)
            selection_lines.append(f"Selected for campaign: {'yes' if self.selected_rulebook_slug in active_set else 'no'}")
        elif self.selected_module_browser_slug:
            selection_lines.append(f"Module selected: {self.selected_module_browser_slug}")
            selection_lines.append(f"Active: {'yes' if self.selected_module_browser_slug == self.active_module_slug else 'no'}")
        else:
            if revealed:
                selection_lines.extend([f"Revealed: {fact}" for fact in revealed[:3]])
            else:
                plot_excerpt = self.repository.read_campaign_plot(self.active_campaign_slug)[:700].strip()
                if plot_excerpt:
                    selection_lines.extend(["Campaign plot excerpt:", "", plot_excerpt])
                else:
                    selection_lines.append("No selected record, character, ruleset, or module.")
        self.selection_text.setPlainText("\n".join(selection_lines))

    def log_ai_setup_steps(self) -> None:
        self.log_system("AI setup in GUI:")
        self.log_system("1. Runtime Settings -> choose Codex, OpenAI, Ollama, LM Studio, or local-openai.")
        self.log_system("2. Use the Model Preset dropdown to pick a recommended model, or refresh discovered models from the running server.")
        self.log_system("3. Codex mode: click 'Start Codex Login', finish sign-in, then 'Check Codex Login Status'.")
        self.log_system("4. OpenAI mode: paste API key, click 'Apply API Key To Session' (auto-applies).")
        self.log_system("5. Local mode: start Ollama or LM Studio, then click 'Refresh Discovered Models'.")
        self.log_system("6. Retry Build Or Update Campaign.")
        self.log_system("If Windows cannot find codex, install Codex CLI or set CODEX_CLI_PATH.")
        self.log_system("If Codex is logged in but build still fails, check network/proxy/firewall access to api.openai.com.")

    def log_system(self, message: str) -> None:
        timestamp = utc_now().replace("T", " ").split("+", 1)[0]
        self.system_log.append(f"[{timestamp}] {message}")
        self.logger.info("%s", message)

    def _log_ai_fallback(self, reason: str | None) -> None:
        if reason:
            self.log_system(f"AI fallback reason: {reason}")
            if self._should_log_ai_setup_steps(reason):
                self.log_ai_setup_steps()

    def _should_log_ai_setup_steps(self, reason: str | None) -> bool:
        if not reason:
            return False
        lowered = reason.lower()
        setup_tokens = [
            "not configured",
            "not logged in",
            "missing api key",
            "unknown provider",
            "codex executable not found",
            "cannot find codex",
            "offline",
            "error sending request for url",
            "could not reach",
            "stream disconnected before completion",
            "network",
            "proxy",
            "firewall",
        ]
        return any(token in lowered for token in setup_tokens)


def run() -> None:
    app = QApplication.instance() or QApplication(sys.argv)
    window = TabletopMasterWindow()
    window.show()
    app.exec()
