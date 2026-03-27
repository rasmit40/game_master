from __future__ import annotations

from pathlib import Path
import shlex

from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import Button, Input, ListItem, ListView, RichLog, Static, TextArea

from app.core.character_builder import build_guided_character, recommend_role, suggested_system_fields, system_role_names
from app.core.system_pack_builder import scaffold_system_pack
from app.core.config import AppSettings, ProviderSettings, load_settings, save_settings
from app.core.models import CampaignRecord, Character, HouseRule, utc_now
from app.core.paths import bundled_path, project_root, user_root
from app.core.system_profiles import list_systems, load_system_pack
from app.gm.authoring import AuthoringService
from app.gm.world_builder import CampaignBuilderService
from app.gm.session import SessionService
from app.ingest.service import IngestService
from app.storage.repository import Repository, slugify


ROOT = project_root()


def parse_mapping(raw: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for chunk in [item.strip() for item in raw.split(",") if item.strip()]:
        if "=" not in chunk:
            continue
        key, value = chunk.split("=", 1)
        result[key.strip()] = value.strip()
    return result


def parse_list(raw: str) -> list[str]:
    return [item.strip() for item in raw.split(",") if item.strip()]


class TabletopMasterApp(App[None]):
    CSS = """
    Screen {
        layout: vertical;
    }
    #body {
        height: 1fr;
    }
    #sidebar, #inspector {
        width: 38;
        padding: 1;
        border: solid #808080;
    }
    #center {
        width: 1fr;
        padding: 1;
    }
    #chat-log {
        height: 1fr;
        border: solid gray;
        margin-bottom: 1;
    }
    #message {
        height: 6;
        margin-bottom: 1;
        border: solid #808080;
    }
    .tool-input {
        margin-bottom: 1;
    }
    .tool-area {
        height: 5;
        margin-bottom: 1;
    }
    .browser {
        height: 8;
        margin-bottom: 1;
        border: solid #808080;
    }
    #ingest-results {
        height: 12;
        margin-bottom: 1;
        border: solid #808080;
    }
    Button {
        width: 100%;
        margin-bottom: 1;
    }
    """

    def __init__(self) -> None:
        super().__init__()
        self.settings = load_settings(ROOT)
        self.repository = Repository(self.settings.data_dir)
        self.ingest_service = IngestService(self.repository, root=ROOT, settings=self.settings)
        self.session_service = SessionService(ROOT, self.settings, self.repository)
        self.campaign_builder = CampaignBuilderService(ROOT, self.settings, self.repository)
        self.authoring_service = AuthoringService(ROOT, self.settings, self.repository)
        self.active_campaign_slug: str | None = None
        self.active_module_slug: str | None = None
        self.selected_record_ref: tuple[str, str] | None = None
        self.selected_character_id: str | None = None
        self.selected_house_rule_id: str | None = None
        self.selected_rulebook_slug: str | None = None
        self.selected_module_browser_slug: str | None = None
        self.available_systems = list_systems()

    def compose(self) -> ComposeResult:
        with Horizontal(id="body"):
            with VerticalScroll(id="sidebar"):
                yield Static("Campaigns")
                yield ListView(id="campaigns", classes="browser")
                yield Input(placeholder="New campaign name", id="campaign-name", classes="tool-input")
                yield Input(placeholder="Campaign system", id="campaign-system", classes="tool-input")
                yield Button("Create Campaign (AI)", id="create-campaign")
                yield Button("Save Campaign Meta", id="save-campaign-meta")
                yield Static("Quick Command")
                yield Input(
                    placeholder='create campaign "My Campaign" --system "Fabula Ultima" --brief "campaign premise"',
                    id="quick-command",
                    classes="tool-input",
                )
                yield Button("Run Command", id="run-command")
                yield Static("System Packs")
                yield Input(placeholder="New system pack name", id="new-system-pack", classes="tool-input")
                yield Input(placeholder="Base pack (default _template)", id="new-system-base", classes="tool-input")
                yield Button("Create System Pack", id="create-system-pack")

                yield Static("World Overview")
                yield TextArea(id="world-overview", classes="tool-area")
                yield Static("Campaign Notes")
                yield TextArea(id="campaign-notes", classes="tool-area")
                yield Button("Save World And Notes", id="save-notes")
                yield Static("AI Campaign Builder")
                yield TextArea(id="ai-campaign-brief", classes="tool-area")
                yield Button("AI Build Campaign World", id="ai-build-campaign")

                yield Static("Rulebooks")
                yield Input(placeholder="Rulebook path", id="rulebook-path", classes="tool-input")
                yield Input(placeholder="Rulebook folder path", id="rulebook-dir", classes="tool-input")
                yield Button("Ingest Rulebook Path", id="ingest-rulebook-path")
                yield Button("Ingest Rulebook Folder", id="ingest-rulebook-folder")
                yield Button("Ingest Sample Rulebook", id="ingest-rulebook-sample")
                yield ListView(id="rulebook-browser", classes="browser")
                yield Button("Attach Selected Rulebook", id="attach-rulebook")
                yield Button("Detach Selected Rulebook", id="detach-rulebook")

                yield Static("Modules")
                yield Input(placeholder="Module path", id="module-path", classes="tool-input")
                yield Button("Ingest Module Path", id="ingest-module-path")
                yield Button("Ingest Sample Module", id="ingest-module-sample")
                yield Input(placeholder="Reveal module fact", id="module-reveal", classes="tool-input")
                yield Button("Reveal Module Fact", id="reveal-module-fact")
                yield ListView(id="module-browser", classes="browser")
                yield Button("Set Active Module", id="set-active-module")
                yield Button("Clear Active Module", id="clear-active-module")

                yield Static("House Rules")
                yield Input(placeholder="House rule title", id="house-rule-title", classes="tool-input")
                yield Input(placeholder="Rationale", id="house-rule-rationale", classes="tool-input")
                yield TextArea(id="house-rule-text", classes="tool-area")
                yield Button("Save House Rule", id="save-house-rule")
                yield Button("Delete Selected House Rule", id="delete-house-rule")
                yield Button("Clear House Rule Form", id="clear-house-rule")

                yield Static("Runtime Settings")
                yield Input(placeholder="Provider name", id="provider-name", classes="tool-input")
                yield Input(placeholder="Model", id="provider-model", classes="tool-input")
                yield Input(placeholder="API key env var", id="provider-env", classes="tool-input")
                yield Input(placeholder="Retrieval max chunks", id="retrieval-max", classes="tool-input")
                yield Input(placeholder="Major story update interval (turns)", id="story-interval", classes="tool-input")
                yield Button("Save Settings", id="save-settings")
            with Vertical(id="center"):
                yield RichLog(id="chat-log", markup=False)
                yield TextArea(id="message")
                yield Button("Send Turn", id="send-turn")
            with VerticalScroll(id="inspector"):
                yield Static("Character Creator")
                yield Input(placeholder="Name", id="character-name", classes="tool-input")
                yield Input(placeholder="Concept", id="character-concept", classes="tool-input")
                yield Input(placeholder="Role", id="character-role", classes="tool-input")
                yield Input(placeholder="Ancestry", id="character-ancestry", classes="tool-input")
                yield Input(placeholder="Background", id="character-background", classes="tool-input")
                yield Input(placeholder="Drive", id="character-drive", classes="tool-input")
                yield Input(placeholder="Flaw", id="character-flaw", classes="tool-input")
                yield Input(placeholder="Bonds: comma,separated", id="character-bonds", classes="tool-input")
                yield Input(placeholder="Stats: key=value,key=value", id="character-stats", classes="tool-input")
                yield Input(placeholder="System fields: key=value,key=value", id="character-system", classes="tool-input")
                yield TextArea(id="character-notes", classes="tool-area")
                yield Button("Draft Guided Character", id="draft-character")
                yield Button("Save Character", id="save-character")
                yield Button("Clear Character Form", id="clear-character")

                yield Static("Campaign Records")
                yield Input(placeholder="Type: lore|locations|factions|npcs", id="record-type", classes="tool-input")
                yield Input(placeholder="Record title", id="record-title", classes="tool-input")
                yield Input(placeholder="Tags: comma,separated", id="record-tags", classes="tool-input")
                yield Input(placeholder="Hidden? yes/no", id="record-hidden", classes="tool-input")
                yield TextArea(id="record-body", classes="tool-area")
                yield Button("Save Record", id="save-record")
                yield Button("Clear Record Form", id="clear-record")

                yield Static("Characters")
                yield ListView(id="character-browser", classes="browser")
                yield Static("House Rules")
                yield ListView(id="house-rule-browser", classes="browser")
                yield Static("Records")
                yield ListView(id="record-browser", classes="browser")
                yield Button("Clear Current Selection", id="clear-selection")

                yield Static("Ingestion Results")
                yield RichLog(id="ingest-results", markup=False)
                yield Static("Active Context")
                yield Static("No campaign selected.", id="status")
                yield Static("System Guidance")
                yield Static("", id="system-preview")
                yield Static("Chronicle Preview")
                yield Static("", id="chronicle")
                yield Static("Session Summaries")
                yield Static("", id="session-preview")
                yield Static("Module And Conflict Preview")
                yield Static("", id="module-preview")
                yield Static("Selection Preview")
                yield Static("", id="selection-preview")

    def on_mount(self) -> None:
        self.load_settings_form()
        self.refresh_campaigns()
        self.refresh_browsers()
        self.log_ingest("Ready.")

    def load_settings_form(self) -> None:
        self.query_one("#provider-name", Input).value = self.settings.provider.name
        self.query_one("#provider-model", Input).value = self.settings.provider.model
        self.query_one("#provider-env", Input).value = self.settings.provider.api_key_env
        self.query_one("#retrieval-max", Input).value = str(self.settings.retrieval_max_chunks)
        self.query_one("#story-interval", Input).value = str(self.settings.story_update_interval_turns)

    def refresh_campaigns(self) -> None:
        campaigns = self.query_one("#campaigns", ListView)
        campaigns.clear()
        for campaign in self.repository.list_campaigns():
            campaigns.append(ListItem(Static(f"{campaign.name} ({campaign.slug})", id=f"campaign-{campaign.slug}")))

    def refresh_browsers(self) -> None:
        characters = self.query_one("#character-browser", ListView)
        house_rules = self.query_one("#house-rule-browser", ListView)
        records = self.query_one("#record-browser", ListView)
        rulebooks = self.query_one("#rulebook-browser", ListView)
        modules = self.query_one("#module-browser", ListView)
        characters.clear()
        house_rules.clear()
        records.clear()
        rulebooks.clear()
        modules.clear()
        for rulebook_slug in self.repository.list_rulebooks():
            marker = ""
            if self.active_campaign_slug:
                active_rulebooks = self.repository.get_active_rulebooks(self.active_campaign_slug)
                effective_active = set(active_rulebooks) if active_rulebooks else set(self.repository.list_rulebooks())
                marker = " [active]" if rulebook_slug in effective_active else ""
            rulebooks.append(ListItem(Static(f"{rulebook_slug}{marker}", id=f"rulebook-{rulebook_slug}")))
        for module_slug in self.repository.list_modules():
            marker = " [active]" if module_slug == self.active_module_slug else ""
            modules.append(ListItem(Static(f"{module_slug}{marker}", id=f"module-{module_slug}")))
        if not self.active_campaign_slug:
            return
        for character in self.repository.list_characters(self.active_campaign_slug):
            label = f"{character.get('name', 'unknown')} ({character.get('role', 'adventurer')})"
            characters.append(ListItem(Static(label, id=f"character-{character.get('id', '')}")))
        for house_rule in self.repository.list_house_rules(self.active_campaign_slug):
            label = f"{house_rule.get('title', 'house rule')}"
            house_rules.append(ListItem(Static(label, id=f"house-rule-{house_rule.get('id', '')}")))
        for record_type in sorted(Repository.RECORD_FOLDERS):
            for record in self.repository.list_records(self.active_campaign_slug, record_type):
                hidden = "hidden" if record.get("hidden") else "public"
                label = f"{record_type}: {record.get('title', 'untitled')} [{hidden}]"
                records.append(
                    ListItem(Static(label, id=f"record-{record_type}-{record.get('id', '')}"))
                )

    def activate_campaign(self, slug: str) -> None:
        self.active_campaign_slug = slug
        state = self.repository.load_campaign_state(self.active_campaign_slug)
        self.active_module_slug = state.get("active_module") or None
        self.repository.rebuild_active_rules(self.active_campaign_slug)
        campaign = self.repository.get_campaign(self.active_campaign_slug)
        if campaign:
            self.query_one("#campaign-name", Input).value = campaign.name
            self.query_one("#campaign-system", Input).value = campaign.system
        self.query_one("#world-overview", TextArea).text = self.repository.read_world_overview(self.active_campaign_slug)
        self.query_one("#campaign-notes", TextArea).text = self.repository.read_campaign_notes(self.active_campaign_slug)
        self.selected_record_ref = None
        self.selected_character_id = None
        self.selected_house_rule_id = None
        self.selected_rulebook_slug = None
        self.selected_module_browser_slug = None
        self.refresh_browsers()
        self.refresh_status()

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        list_id = event.list_view.id if event.list_view else ""
        item = event.item
        if item is None or not item.children:
            return
        label = item.children[0]
        item_id = getattr(label, "id", "")
        if list_id == "campaigns" and item_id.startswith("campaign-"):
            self.activate_campaign(item_id.split("-", 1)[1])
            return
        if list_id == "rulebook-browser" and item_id.startswith("rulebook-"):
            self.selected_rulebook_slug = item_id.split("-", 1)[1]
            self.refresh_status()
            return
        if list_id == "module-browser" and item_id.startswith("module-"):
            self.selected_module_browser_slug = item_id.split("-", 1)[1]
            self.refresh_status()
            return
        if list_id == "house-rule-browser" and item_id.startswith("house-rule-") and self.active_campaign_slug:
            self.load_house_rule_into_form(item_id[len("house-rule-"):])
            return
        if list_id == "record-browser" and item_id.startswith("record-") and self.active_campaign_slug:
            _, record_type, record_id = item_id.split("-", 2)
            self.load_record_into_form(record_type, record_id)
            return
        if list_id == "character-browser" and item_id.startswith("character-") and self.active_campaign_slug:
            self.load_character_into_form(item_id.split("-", 1)[1])

    def on_button_pressed(self, event: Button.Pressed) -> None:
        actions = {
            "create-campaign": self.create_campaign,
            "create-system-pack": self.create_system_pack,
            "save-campaign-meta": self.save_campaign_meta,
            "run-command": self.run_quick_command,
            "save-notes": self.save_world_and_notes,
            "ai-build-campaign": self.ai_build_campaign,
            "ingest-rulebook-sample": self.ingest_sample_rulebook,
            "ingest-rulebook-path": self.ingest_rulebook_path,
            "ingest-rulebook-folder": self.ingest_rulebook_folder,
            "attach-rulebook": self.attach_selected_rulebook,
            "detach-rulebook": self.detach_selected_rulebook,
            "ingest-module-sample": self.ingest_sample_module,
            "ingest-module-path": self.ingest_module_path,
            "reveal-module-fact": self.reveal_module_fact,
            "set-active-module": self.set_active_module_from_browser,
            "clear-active-module": self.clear_active_module,
            "save-house-rule": self.save_house_rule,
            "delete-house-rule": self.delete_house_rule,
            "clear-house-rule": self.clear_house_rule_form,
            "save-settings": self.save_runtime_settings,
            "draft-character": self.draft_character,
            "save-character": self.save_character,
            "clear-character": self.clear_character_form,
            "save-record": self.save_record,
            "clear-record": self.clear_record_form,
            "clear-selection": self.clear_current_selection,
            "send-turn": self.send_turn,
        }
        handler = actions.get(event.button.id or "")
        if handler:
            handler()

    def run_quick_command(self) -> None:
        raw = self.query_one("#quick-command", Input).value.strip()
        if not raw:
            self.log_system("Quick command is empty.")
            return
        try:
            tokens = shlex.split(raw)
        except ValueError as exc:
            self.log_system(f"Quick command parse error: {exc}")
            return
        if len(tokens) < 2:
            self.log_system("Use commands like: create campaign \"My Game\" --system \"Fabula Ultima\" --brief \"campaign premise\"")
            return

        verb = tokens[0].lower()
        noun = tokens[1].lower()
        args = tokens[2:]
        self.query_one("#quick-command", Input).value = ""

        if verb == "create" and noun == "campaign":
            system = "generic"
            brief = ""
            name_parts: list[str] = []
            index = 0
            while index < len(args):
                if args[index] in {"--system", "-s"}:
                    index += 1
                    system_parts: list[str] = []
                    while index < len(args) and args[index] not in {"--brief", "-b"}:
                        system_parts.append(args[index])
                        index += 1
                    system = " ".join(system_parts).strip() or "generic"
                    continue
                if args[index] in {"--brief", "-b"}:
                    brief = " ".join(args[index + 1:]).strip()
                    break
                name_parts.append(args[index])
                index += 1
            self.query_one("#campaign-name", Input).value = " ".join(name_parts).strip() or "New Campaign"
            self.query_one("#campaign-system", Input).value = system
            if brief:
                self.query_one("#ai-campaign-brief", TextArea).text = brief
            self.create_campaign()
            return

        if verb == "select" and noun == "campaign":
            target = " ".join(args).strip().lower()
            if not target:
                self.log_system("Usage: select campaign <slug-or-name>")
                return
            for campaign in self.repository.list_campaigns():
                if campaign.slug.lower() == target or campaign.name.lower() == target:
                    self.activate_campaign(campaign.slug)
                    self.log_system(f"Selected campaign '{campaign.name}'.")
                    return
            self.log_system(f"No campaign matched '{target}'.")
            return

        if verb == "create" and noun in {"system-pack", "pack"}:
            base_pack = "_template"
            name_parts = []
            index = 0
            while index < len(args):
                if args[index] in {"--base", "-b"}:
                    base_pack = " ".join(args[index + 1:]).strip() or "_template"
                    break
                name_parts.append(args[index])
                index += 1
            self.query_one("#new-system-pack", Input).value = " ".join(name_parts).strip()
            self.query_one("#new-system-base", Input).value = base_pack
            self.create_system_pack()
            return

        if verb == "ingest" and noun == "rulebook":
            self.query_one("#rulebook-path", Input).value = " ".join(args).strip()
            self.ingest_rulebook_path()
            return

        if verb == "ingest" and noun in {"folder", "rulebook-folder"}:
            self.query_one("#rulebook-dir", Input).value = " ".join(args).strip()
            self.ingest_rulebook_folder()
            return

        if verb == "ingest" and noun == "module":
            self.query_one("#module-path", Input).value = " ".join(args).strip()
            self.ingest_module_path()
            return

        if verb == "attach" and noun == "rulebook":
            self.selected_rulebook_slug = slugify(" ".join(args).strip())
            self.attach_selected_rulebook()
            return

        if verb == "detach" and noun == "rulebook":
            self.selected_rulebook_slug = slugify(" ".join(args).strip())
            self.detach_selected_rulebook()
            return

        if verb in {"activate", "select"} and noun == "module":
            self.selected_module_browser_slug = slugify(" ".join(args).strip())
            self.set_active_module_from_browser()
            return

        if verb == "clear" and noun == "module":
            self.clear_active_module()
            return

        if verb == "ai" and noun in {"build-campaign", "campaign"}:
            self.query_one("#ai-campaign-brief", TextArea).text = " ".join(args).strip()
            self.ai_build_campaign()
            return

        if verb == "help":
            self.log_system("Commands: create campaign <name> --system <system> --brief <text>; select campaign <slug|name>; ingest rulebook <path>; ingest folder <path>; ingest module <path>; attach rulebook <slug>; detach rulebook <slug>; activate module <slug>; clear module; ai campaign <brief>; create system-pack <name> --base <pack>.")
            return

        self.log_system("Unknown quick command. Type 'help' for examples.")

    def create_campaign(self) -> None:
        name = self.query_one("#campaign-name", Input).value.strip() or "New Campaign"
        system_name = self.query_one("#campaign-system", Input).value.strip() or "generic"
        existing_slug = slugify(name)
        existing = self.repository.get_campaign(existing_slug)
        if existing:
            self.log_system(f"Campaign '{name}' already exists. Selecting existing campaign.")
            self.activate_campaign(existing.slug)
            return
        brief = self.query_one("#ai-campaign-brief", TextArea).text.strip()
        if not brief:
            self.log_system("AI campaign brief is required. Campaigns must be created through AI foundation generation.")
            return
        campaign = self.repository.create_campaign(name, system=system_name)
        try:
            build_result = self.campaign_builder.generate_campaign_foundation(
                campaign.slug,
                brief=brief,
                require_ai=True,
            )
        except Exception as exc:
            self.repository.delete_campaign(campaign.slug)
            self.active_campaign_slug = None
            self.active_module_slug = None
            self.refresh_campaigns()
            self.refresh_browsers()
            self.refresh_status()
            self.log_system(f"Campaign creation failed because AI generation is required: {exc}")
            return
        self.active_campaign_slug = campaign.slug
        self.active_module_slug = None
        self.repository.rebuild_active_rules(campaign.slug)
        self.refresh_campaigns()
        self.refresh_browsers()
        self.query_one("#campaign-system", Input).value = campaign.system
        self.query_one("#world-overview", TextArea).text = self.repository.read_world_overview(campaign.slug)
        self.query_one("#campaign-notes", TextArea).text = self.repository.read_campaign_notes(campaign.slug)
        self.refresh_status()
        self.log_system(
            f"Created campaign '{campaign.name}' with AI foundation "
            f"({build_result.get('mode', 'unknown')}): lore {build_result.get('lore', 0)}, "
            f"locations {build_result.get('locations', 0)}, factions {build_result.get('factions', 0)}, "
            f"npcs {build_result.get('npcs', 0)}."
        )

    def create_system_pack(self) -> None:
        system_name = self.query_one("#new-system-pack", Input).value.strip()
        if not system_name:
            self.log_system("System pack name is empty.")
            return
        base_pack = self.query_one("#new-system-base", Input).value.strip() or "_template"
        target = scaffold_system_pack(system_name, base_pack=base_pack)
        self.available_systems = list_systems()
        self.query_one("#campaign-system", Input).value = target.name
        self.refresh_status()
        self.log_system(f"Created system pack scaffold at '{target}'.")

    def save_campaign_meta(self) -> None:
        if not self.active_campaign_slug:
            self.log_system("Select or create a campaign before saving metadata.")
            return
        name = self.query_one("#campaign-name", Input).value.strip() or None
        system_name = self.query_one("#campaign-system", Input).value.strip() or None
        campaign = self.repository.update_campaign(self.active_campaign_slug, name=name, system=system_name)
        if campaign:
            self.query_one("#campaign-name", Input).value = campaign.name
            self.query_one("#campaign-system", Input).value = campaign.system
            self.refresh_campaigns()
            self.refresh_status()
            self.log_system("Saved campaign metadata.")

    def save_world_and_notes(self) -> None:
        if not self.active_campaign_slug:
            self.log_system("Select or create a campaign before saving world notes.")
            return
        world_input = self.query_one("#world-overview", TextArea).text.strip()
        notes_input = self.query_one("#campaign-notes", TextArea).text.strip()
        world_output, notes_output, mode = self.authoring_service.improve_world_and_notes(
            self.active_campaign_slug,
            world_input,
            notes_input,
        )
        self.repository.save_world_overview(self.active_campaign_slug, world_output)
        self.repository.save_campaign_notes(self.active_campaign_slug, notes_output)
        self.query_one("#world-overview", TextArea).text = world_output
        self.query_one("#campaign-notes", TextArea).text = notes_output
        self.refresh_status()
        self.log_system(f"Saved world overview and campaign notes ({mode}).")
        if mode != "ai":
            self._log_authoring_fallback(self.authoring_service.provider_error)

    def ai_build_campaign(self) -> None:
        if not self.active_campaign_slug:
            self.log_system("Select or create a campaign before AI campaign build.")
            return
        brief = self.query_one("#ai-campaign-brief", TextArea).text.strip()
        if not brief:
            self.log_system("Enter a campaign brief before running AI campaign build.")
            return
        self.log_system("Generating campaign foundation with active provider...")
        try:
            result = self.campaign_builder.generate_campaign_foundation(
                self.active_campaign_slug,
                brief=brief,
                require_ai=True,
            )
        except Exception as exc:
            self.log_system(f"AI campaign build failed: {exc}")
            return
        self.query_one("#world-overview", TextArea).text = self.repository.read_world_overview(self.active_campaign_slug)
        self.query_one("#campaign-notes", TextArea).text = self.repository.read_campaign_notes(self.active_campaign_slug)
        self.refresh_browsers()
        self.refresh_status()
        self.log_system(
            "Campaign foundation built "
            f"({result.get('mode', 'unknown')}): lore {result.get('lore', 0)}, "
            f"locations {result.get('locations', 0)}, factions {result.get('factions', 0)}, "
            f"npcs {result.get('npcs', 0)}."
        )

    def ingest_sample_rulebook(self) -> None:
        self._ingest_rulebook(bundled_path("data", "rulebooks", "sample_rulebook.txt"))

    def ingest_rulebook_path(self) -> None:
        raw_path = self.query_one("#rulebook-path", Input).value.strip()
        if not raw_path:
            self.log_system("Rulebook path is empty.")
            self.log_ingest("ERROR Rulebook path is empty.")
            return
        self._ingest_rulebook(Path(raw_path).expanduser())

    def ingest_rulebook_folder(self) -> None:
        raw_path = self.query_one("#rulebook-dir", Input).value.strip()
        if not raw_path:
            self.log_system("Rulebook folder path is empty.")
            self.log_ingest("ERROR Rulebook folder path is empty.")
            return
        folder = Path(raw_path).expanduser()
        self.log_ingest(f"START Rulebook folder ingest: {folder}")
        try:
            results = self.ingest_service.ingest_rulebook_directory(folder, campaign_slug=self.active_campaign_slug)
        except Exception as exc:
            self.log_system(f"Rulebook folder ingestion failed: {exc}")
            self.log_ingest(f"ERROR Rulebook folder ingest failed: {exc}")
            return
        ingested = [item for item in results if item.get("status") == "ingested"]
        failed = [item for item in results if item.get("status") == "failed"]
        skipped = [item for item in results if item.get("status") == "skipped"]
        self.log_system(
            f"Rulebook folder processed: {len(ingested)} ingested, {len(skipped)} skipped, {len(failed)} failed."
        )
        self.log_ingest(
            f"DONE Rulebook folder processed: {len(ingested)} ingested, {len(skipped)} skipped, {len(failed)} failed."
        )
        for item in results:
            source = Path(item.get("file", "")).name
            status = item.get("status")
            if status == "ingested":
                mode = item.get("mode", "heuristic")
                self.log_ingest(f"OK {source} -> {item.get('name', 'unknown')} [{mode}]")
            elif status == "skipped":
                self.log_ingest(f"SKIP {source} -> {item.get('reason', 'skipped')}")
            else:
                reason = item.get("reason", "unknown failure")
                self.log_ingest(f"FAIL {source} -> {reason}")
                self.log_system(f"Failed: {item.get('file')} -> {reason}")
        if self.ingest_service.provider_error:
            self.log_system(f"AI provider fallback reason: {self.ingest_service.provider_error}")
        self.refresh_status()

    def _ingest_rulebook(self, path: Path) -> None:
        if not path.exists():
            self.log_system(f"Rulebook path not found: {path}")
            self.log_ingest(f"ERROR Rulebook path not found: {path}")
            return
        self.log_ingest(f"START Rulebook ingest: {path}")
        try:
            name = self.ingest_service.ingest_rulebook(path, campaign_slug=self.active_campaign_slug)
        except Exception as exc:
            self.log_system(f"Rulebook ingest failed: {exc}")
            self.log_ingest(f"FAIL {path.name} -> {exc}")
            return
        if self.ingest_service.last_rulebook_slug:
            self.selected_rulebook_slug = self.ingest_service.last_rulebook_slug
        self.refresh_status()
        mode = self.ingest_service.last_mode
        self.log_system(
            f"Ingested rulebook '{name}' as '{self.ingest_service.last_rulebook_slug or slugify(name)}' ({mode})."
        )
        self.log_ingest(
            f"OK {path.name} -> {name} ({self.ingest_service.last_rulebook_slug or slugify(name)}) [{mode}]"
        )
        if mode != "ai" and self.ingest_service.provider_error:
            self.log_system(f"AI provider fallback reason: {self.ingest_service.provider_error}")
        self.refresh_browsers()

    def attach_selected_rulebook(self) -> None:
        if not self.active_campaign_slug:
            self.log_system("Select a campaign before attaching rulebooks.")
            return
        if not self.selected_rulebook_slug:
            self.log_system("Select a rulebook from the browser first.")
            return
        self.repository.attach_rulebook(self.active_campaign_slug, self.selected_rulebook_slug)
        self.repository.rebuild_active_rules(self.active_campaign_slug)
        try:
            compendium_result = self.ingest_service.refresh_campaign_ruleset_compendium(
                self.active_campaign_slug,
                require_ai=True,
            )
            self.log_system(
                "Updated campaign ruleset compendium "
                f"({compendium_result.get('mode', 'unknown')}, {compendium_result.get('sources', 0)} sources)."
            )
        except Exception as exc:
            self.log_system(f"Ruleset compendium update failed: {exc}")
        self.refresh_browsers()
        self.refresh_status()
        self.log_system(f"Attached rulebook '{self.selected_rulebook_slug}' to active rules.")

    def detach_selected_rulebook(self) -> None:
        if not self.active_campaign_slug:
            self.log_system("Select a campaign before detaching rulebooks.")
            return
        if not self.selected_rulebook_slug:
            self.log_system("Select a rulebook from the browser first.")
            return
        self.repository.detach_rulebook(self.active_campaign_slug, self.selected_rulebook_slug)
        self.repository.rebuild_active_rules(self.active_campaign_slug)
        try:
            compendium_result = self.ingest_service.refresh_campaign_ruleset_compendium(
                self.active_campaign_slug,
                require_ai=True,
            )
            self.log_system(
                "Updated campaign ruleset compendium "
                f"({compendium_result.get('mode', 'unknown')}, {compendium_result.get('sources', 0)} sources)."
            )
        except Exception as exc:
            self.log_system(f"Ruleset compendium update failed: {exc}")
        self.refresh_browsers()
        self.refresh_status()
        self.log_system(f"Detached rulebook '{self.selected_rulebook_slug}' from active rules.")

    def ingest_sample_module(self) -> None:
        self._ingest_module(bundled_path("data", "modules", "sample_module.txt"))

    def ingest_module_path(self) -> None:
        raw_path = self.query_one("#module-path", Input).value.strip()
        if not raw_path:
            self.log_system("Module path is empty.")
            self.log_ingest("ERROR Module path is empty.")
            return
        self._ingest_module(Path(raw_path).expanduser())

    def _ingest_module(self, path: Path) -> None:
        if not path.exists():
            self.log_system(f"Module path not found: {path}")
            self.log_ingest(f"ERROR Module path not found: {path}")
            return
        self.log_ingest(f"START Module ingest: {path}")
        try:
            name = self.ingest_service.ingest_module(path, campaign_slug=self.active_campaign_slug)
        except Exception as exc:
            self.log_system(f"Module ingest failed: {exc}")
            self.log_ingest(f"FAIL {path.name} -> {exc}")
            return
        self.active_module_slug = slugify(name)
        self.refresh_status()
        mode = self.ingest_service.last_mode
        self.log_system(f"Ingested module '{name}' ({mode}).")
        self.log_ingest(f"OK {path.name} -> {name} [{mode}]")
        if mode != "ai" and self.ingest_service.provider_error:
            self.log_system(f"AI provider fallback reason: {self.ingest_service.provider_error}")
        self.refresh_browsers()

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
        self.log_system("Cleared the active module for this campaign.")

    def reveal_module_fact(self) -> None:
        if not self.active_campaign_slug or not self.active_module_slug:
            self.log_system("Select a campaign with an active module before revealing facts.")
            return
        fact = self.query_one("#module-reveal", Input).value.strip()
        if not fact:
            self.log_system("Module reveal text is empty.")
            return
        self.repository.reveal_module_fact(self.active_campaign_slug, self.active_module_slug, fact)
        self.query_one("#module-reveal", Input).value = ""
        self.refresh_status()
        self.log_system("Revealed a module fact.")

    def save_house_rule(self) -> None:
        if not self.active_campaign_slug:
            self.log_system("Select or create a campaign before saving house rules.")
            return
        title = self.query_one("#house-rule-title", Input).value.strip() or "House Rule"
        rationale = self.query_one("#house-rule-rationale", Input).value.strip()
        text = self.query_one("#house-rule-text", TextArea).text.strip()
        if not text:
            self.log_system("House rule text is empty.")
            return
        house_rule, mode = self.authoring_service.refine_house_rule(
            self.active_campaign_slug,
            title=title,
            text=text,
            rationale=rationale,
        )
        if self.selected_house_rule_id:
            existing = self.repository.get_house_rule(self.active_campaign_slug, self.selected_house_rule_id)
            if existing:
                house_rule.id = existing.get("id", house_rule.id)
                house_rule.created_at = existing.get("created_at", house_rule.created_at)
                self.repository.update_house_rule(self.active_campaign_slug, house_rule)
                self.log_system(f"Updated house rule '{house_rule.title}' ({mode}).")
            else:
                self.repository.save_house_rule(self.active_campaign_slug, house_rule)
                self.log_system(f"Saved house rule '{house_rule.title}' ({mode}).")
        else:
            self.repository.save_house_rule(self.active_campaign_slug, house_rule)
            self.selected_house_rule_id = house_rule.id
            self.log_system(f"Saved house rule '{house_rule.title}' ({mode}).")
        self.query_one("#house-rule-title", Input).value = house_rule.title
        self.query_one("#house-rule-rationale", Input).value = house_rule.rationale
        self.query_one("#house-rule-text", TextArea).text = house_rule.text
        self.repository.rebuild_active_rules(self.active_campaign_slug)
        self.refresh_browsers()
        self.refresh_status()
        if mode != "ai":
            self._log_authoring_fallback(self.authoring_service.provider_error)

    def clear_house_rule_form(self) -> None:
        self.query_one("#house-rule-title", Input).value = ""
        self.query_one("#house-rule-rationale", Input).value = ""
        self.query_one("#house-rule-text", TextArea).text = ""
        self.selected_house_rule_id = None
        self.refresh_status()

    def delete_house_rule(self) -> None:
        if not self.active_campaign_slug or not self.selected_house_rule_id:
            self.log_system("Select a house rule before deleting it.")
            return
        self.repository.delete_house_rule(self.active_campaign_slug, self.selected_house_rule_id)
        self.repository.rebuild_active_rules(self.active_campaign_slug)
        self.clear_house_rule_form()
        self.refresh_browsers()
        self.refresh_status()
        self.log_system("Deleted the selected house rule.")

    def load_house_rule_into_form(self, house_rule_id: str) -> None:
        if not self.active_campaign_slug:
            return
        house_rule = self.repository.get_house_rule(self.active_campaign_slug, house_rule_id)
        if not house_rule:
            return
        self.selected_house_rule_id = house_rule_id
        self.query_one("#house-rule-title", Input).value = house_rule.get("title", "")
        self.query_one("#house-rule-rationale", Input).value = house_rule.get("rationale", "")
        self.query_one("#house-rule-text", TextArea).text = house_rule.get("text", "")
        self.refresh_status()

    def save_runtime_settings(self) -> None:
        provider_name = self.query_one("#provider-name", Input).value.strip() or "offline"
        provider_model = self.query_one("#provider-model", Input).value.strip() or "local-fallback"
        provider_env = self.query_one("#provider-env", Input).value.strip() or "OPENAI_API_KEY"
        try:
            retrieval_max = int(self.query_one("#retrieval-max", Input).value.strip() or str(self.settings.retrieval_max_chunks))
        except ValueError:
            self.log_system("Retrieval max chunks must be an integer.")
            return
        try:
            story_interval = int(self.query_one("#story-interval", Input).value.strip() or str(self.settings.story_update_interval_turns))
        except ValueError:
            self.log_system("Major story update interval must be an integer.")
            return
        story_interval = max(1, story_interval)
        new_settings = AppSettings(
            data_dir=self.settings.data_dir,
            provider=ProviderSettings(name=provider_name, model=provider_model, api_key_env=provider_env),
            retrieval_max_chunks=retrieval_max,
            story_update_interval_turns=story_interval,
        )
        save_settings(new_settings)
        self.settings = new_settings
        self.ingest_service = IngestService(self.repository, root=ROOT, settings=self.settings)
        self.session_service = SessionService(ROOT, self.settings, self.repository)
        self.campaign_builder = CampaignBuilderService(ROOT, self.settings, self.repository)
        self.authoring_service = AuthoringService(ROOT, self.settings, self.repository)
        self.load_settings_form()
        self.log_system("Saved runtime settings.")

    def read_character_payload(self) -> dict[str, object]:
        return {
            "name": self.query_one("#character-name", Input).value,
            "concept": self.query_one("#character-concept", Input).value,
            "role": self.query_one("#character-role", Input).value,
            "ancestry": self.query_one("#character-ancestry", Input).value,
            "background": self.query_one("#character-background", Input).value,
            "drive": self.query_one("#character-drive", Input).value,
            "flaw": self.query_one("#character-flaw", Input).value,
            "bonds": parse_list(self.query_one("#character-bonds", Input).value),
            "notes": self.query_one("#character-notes", TextArea).text.strip(),
            "stats": parse_mapping(self.query_one("#character-stats", Input).value),
            "system_fields": parse_mapping(self.query_one("#character-system", Input).value),
        }

    def read_character_form(self) -> Character:
        system_name = self.active_campaign_system()
        payload = self.read_character_payload()
        return build_guided_character(
            name=str(payload["name"]),
            concept=str(payload["concept"]),
            role=str(payload["role"]),
            ancestry=str(payload["ancestry"]),
            background=str(payload["background"]),
            drive=str(payload["drive"]),
            flaw=str(payload["flaw"]),
            bonds=list(payload["bonds"]),
            notes=str(payload["notes"]),
            stats=dict(payload["stats"]),
            system_fields=dict(payload["system_fields"]),
            system_name=system_name,
        )

    def draft_character(self) -> None:
        system_name = self.active_campaign_system()
        payload = self.read_character_payload()
        draft, mode = self.authoring_service.draft_character(self.active_campaign_slug, system_name, payload)
        self.query_one("#character-role", Input).value = draft.role
        stats = ",".join(f"{key}={value}" for key, value in draft.stats.items())
        self.query_one("#character-stats", Input).value = stats
        if not self.query_one("#character-name", Input).value.strip() and draft.concept:
            self.query_one("#character-name", Input).value = draft.concept.split()[0].title()
        if not self.query_one("#character-role", Input).value.strip():
            self.query_one("#character-role", Input).value = recommend_role(draft.concept, system_name=system_name)
        fields = parse_mapping(self.query_one("#character-system", Input).value)
        for field_name in suggested_system_fields(system_name):
            fields.setdefault(field_name, "")
        self.query_one("#character-system", Input).value = ",".join(f"{key}={value}" for key, value in fields.items())
        if draft.notes:
            self.query_one("#character-notes", TextArea).text = draft.notes
        self.query_one("#character-name", Input).value = draft.name
        self.query_one("#character-concept", Input).value = draft.concept
        self.query_one("#character-ancestry", Input).value = draft.ancestry
        self.query_one("#character-background", Input).value = draft.background
        self.query_one("#character-drive", Input).value = draft.drive
        self.query_one("#character-flaw", Input).value = draft.flaw
        self.query_one("#character-bonds", Input).value = ",".join(draft.bonds)
        role_preview = ", ".join(system_role_names(system_name)[:6]) or "custom"
        self.log_system(f"Drafted a guided character profile for '{system_name}' ({mode}). Roles: {role_preview}.")
        if mode != "ai":
            self._log_authoring_fallback(self.authoring_service.provider_error)

    def save_character(self) -> None:
        if not self.active_campaign_slug:
            self.log_system("Select or create a campaign before saving a character.")
            return
        system_name = self.active_campaign_system()
        payload = self.read_character_payload()
        character, mode = self.authoring_service.draft_character(self.active_campaign_slug, system_name, payload)
        if self.selected_character_id:
            existing = self.repository.get_character(self.active_campaign_slug, self.selected_character_id)
            if existing:
                character.id = existing.get("id", character.id)
                character.created_at = existing.get("created_at", character.created_at)
                self.repository.update_character(self.active_campaign_slug, character)
                self.log_system(f"Updated character '{character.name}' ({mode}).")
            else:
                self.repository.save_character(self.active_campaign_slug, character)
                self.log_system(f"Saved character '{character.name}' ({mode}).")
        else:
            self.repository.save_character(self.active_campaign_slug, character)
            self.selected_character_id = character.id
            self.log_system(f"Saved character '{character.name}' ({mode}).")
        self.refresh_browsers()
        self.refresh_status()
        if mode != "ai":
            self._log_authoring_fallback(self.authoring_service.provider_error)

    def clear_character_form(self) -> None:
        for widget_id in [
            "#character-name",
            "#character-concept",
            "#character-role",
            "#character-ancestry",
            "#character-background",
            "#character-drive",
            "#character-flaw",
            "#character-bonds",
            "#character-stats",
            "#character-system",
        ]:
            self.query_one(widget_id, Input).value = ""
        self.query_one("#character-notes", TextArea).text = ""
        self.selected_character_id = None
        self.refresh_status()

    def load_character_into_form(self, character_id: str) -> None:
        if not self.active_campaign_slug:
            return
        record = self.repository.get_character(self.active_campaign_slug, character_id)
        if not record:
            return
        self.selected_character_id = character_id
        self.query_one("#character-name", Input).value = record.get("name", "")
        self.query_one("#character-concept", Input).value = record.get("concept", "")
        self.query_one("#character-role", Input).value = record.get("role", "")
        self.query_one("#character-ancestry", Input).value = record.get("ancestry", "")
        self.query_one("#character-background", Input).value = record.get("background", "")
        self.query_one("#character-drive", Input).value = record.get("drive", "")
        self.query_one("#character-flaw", Input).value = record.get("flaw", "")
        self.query_one("#character-bonds", Input).value = ",".join(record.get("bonds", []))
        self.query_one("#character-stats", Input).value = ",".join(f"{key}={value}" for key, value in record.get("stats", {}).items())
        self.query_one("#character-system", Input).value = ",".join(
            f"{key}={value}" for key, value in record.get("system_fields", {}).items()
        )
        self.query_one("#character-notes", TextArea).text = record.get("notes", "")
        self.refresh_status()

    def save_record(self) -> None:
        if not self.active_campaign_slug:
            self.log_system("Select or create a campaign before saving records.")
            return
        record_type = self.query_one("#record-type", Input).value.strip().lower()
        title = self.query_one("#record-title", Input).value.strip() or "Untitled Record"
        tags = parse_list(self.query_one("#record-tags", Input).value)
        hidden_raw = self.query_one("#record-hidden", Input).value.strip().lower()
        hidden = hidden_raw in {"yes", "true", "1", "hidden"}
        body = self.query_one("#record-body", TextArea).text.strip()
        if record_type not in Repository.RECORD_FOLDERS:
            self.log_system("Record type must be one of: lore, locations, factions, npcs.")
            return
        if not body:
            self.log_system("Record body is empty.")
            return
        record, mode = self.authoring_service.refine_record(
            self.active_campaign_slug,
            record_type=record_type,
            title=title,
            body=body,
            tags=tags,
            hidden=hidden,
        )
        if self.selected_record_ref and self.selected_record_ref[0] == record_type:
            existing = self.repository.get_record(self.active_campaign_slug, record_type, self.selected_record_ref[1])
            if existing:
                record.id = existing.get("id", record.id)
                record.created_at = existing.get("created_at", record.created_at)
                self.repository.update_record(self.active_campaign_slug, record)
                self.log_system(f"Updated {record_type} record '{record.title}' ({mode}).")
            else:
                self.repository.save_record(self.active_campaign_slug, record)
                self.log_system(f"Saved {record_type} record '{record.title}' ({mode}).")
        else:
            self.repository.save_record(self.active_campaign_slug, record)
            self.selected_record_ref = (record_type, record.id)
            self.log_system(f"Saved {record_type} record '{record.title}' ({mode}).")
        self.query_one("#record-title", Input).value = record.title
        self.query_one("#record-tags", Input).value = ",".join(record.tags)
        self.query_one("#record-hidden", Input).value = "yes" if record.hidden else "no"
        self.query_one("#record-body", TextArea).text = record.body
        self.refresh_browsers()
        self.refresh_status()
        if mode != "ai":
            self._log_authoring_fallback(self.authoring_service.provider_error)

    def clear_record_form(self) -> None:
        for widget_id in ["#record-type", "#record-title", "#record-tags", "#record-hidden"]:
            self.query_one(widget_id, Input).value = ""
        self.query_one("#record-body", TextArea).text = ""
        self.selected_record_ref = None
        self.refresh_status()

    def clear_current_selection(self) -> None:
        self.selected_record_ref = None
        self.selected_character_id = None
        self.selected_house_rule_id = None
        self.selected_rulebook_slug = None
        self.selected_module_browser_slug = None
        self.refresh_status()
        self.log_system("Cleared selected item.")

    def load_record_into_form(self, record_type: str, record_id: str) -> None:
        if not self.active_campaign_slug:
            return
        record = self.repository.get_record(self.active_campaign_slug, record_type, record_id)
        if not record:
            return
        self.selected_record_ref = (record_type, record_id)
        self.query_one("#record-type", Input).value = record_type
        self.query_one("#record-title", Input).value = record.get("title", "")
        self.query_one("#record-tags", Input).value = ",".join(record.get("tags", []))
        self.query_one("#record-hidden", Input).value = "yes" if record.get("hidden") else "no"
        self.query_one("#record-body", TextArea).text = record.get("body", "")
        self.refresh_status()

    def send_turn(self) -> None:
        if not self.active_campaign_slug:
            self.log_system("Select or create a campaign before starting a session.")
            return
        message_widget = self.query_one("#message", TextArea)
        user_message = message_widget.text.strip()
        if not user_message:
            return
        response, labels = self.session_service.run_turn(
            self.active_campaign_slug,
            user_message,
            module_slug=self.active_module_slug,
        )
        log = self.query_one("#chat-log", RichLog)
        log.write(f"Player: {user_message}")
        log.write(f"GM: {response}")
        log.write(f"Context: {', '.join(labels) or 'none'}")
        message_widget.text = ""
        self.refresh_status()

    def refresh_status(self) -> None:
        status = self.query_one("#status", Static)
        system_preview = self.query_one("#system-preview", Static)
        chronicle = self.query_one("#chronicle", Static)
        session_preview = self.query_one("#session-preview", Static)
        module_preview = self.query_one("#module-preview", Static)
        selection_preview = self.query_one("#selection-preview", Static)
        if not self.active_campaign_slug:
            status.update("No campaign selected.")
            system_preview.update("")
            chronicle.update("")
            session_preview.update("")
            module_preview.update("")
            selection_preview.update("")
            return
        campaign = self.repository.get_campaign(self.active_campaign_slug)
        system_name = campaign.system if campaign else "generic"
        system_pack = load_system_pack(system_name)
        state = self.repository.load_campaign_state(self.active_campaign_slug)
        configured_active_rulebooks = self.repository.get_active_rulebooks(self.active_campaign_slug)
        effective_active_rulebooks = configured_active_rulebooks or self.repository.list_rulebooks()
        revealed = self.repository.get_revealed_module_facts(self.active_campaign_slug, self.active_module_slug) if self.active_module_slug else []
        conflicts = self.repository.load_house_rule_conflicts(self.active_campaign_slug)
        manifest = self.repository.get_module_manifest(self.active_module_slug) if self.active_module_slug else {}
        record_counts = []
        for record_type in sorted(Repository.RECORD_FOLDERS):
            record_counts.append(f"{record_type}: {len(self.repository.list_records(self.active_campaign_slug, record_type))}")
        record_counts.append(f"characters: {len(self.repository.list_characters(self.active_campaign_slug))}")
        record_counts.append(f"house_rules: {len(self.repository.list_house_rules(self.active_campaign_slug))}")
        status.update(
            f"Campaign: {self.active_campaign_slug}\n"
            f"System: {system_name}\n"
            f"User data: {user_root()}\n"
            f"Major story interval: {self.settings.story_update_interval_turns} turns\n"
            f"Rulebooks: {', '.join(self.repository.list_rulebooks()) or 'none'}\n"
            f"Active rulebooks: {', '.join(effective_active_rulebooks) or 'none'}\n"
            f"Modules: {', '.join(self.repository.list_modules()) or 'none'}\n"
            f"Active module: {self.active_module_slug or 'none'}\n"
            f"Revealed module facts: {len(revealed)}\n"
            f"Quest threads: {len(state.get('quest_threads', []))}\n"
            f"Treasure log: {len(state.get('treasure_log', []))}\n"
            f"Location: {state.get('current_location') or 'unknown'}\n"
            f"Scene: {state.get('current_scene') or 'none'}\n"
            f"Time: day {state.get('timekeeping', {}).get('current_day', 1)}, {state.get('timekeeping', {}).get('current_watch', 'Morning')}\n"
            + "\n".join(record_counts)
        )
        guidance_lines = [
            f"Available systems: {', '.join(self.available_systems) or 'generic'}",
            f"Active system: {system_name}",
        ]
        if system_pack.get("character_guide"):
            guidance_lines.append(system_pack["character_guide"][:260])
        system_preview.update("\n".join(guidance_lines))
        chronicle.update(self.repository.read_chronicle(self.active_campaign_slug)[-900:])
        session_preview.update(self.repository.read_session_summaries(self.active_campaign_slug)[-700:])
        module_lines = []
        if manifest:
            module_lines.append(f"Module: {manifest.get('title', self.active_module_slug)}")
            hooks = manifest.get("hooks", [])
            if hooks:
                module_lines.append(f"Hook: {hooks[0]}")
            locations = manifest.get("locations", [])
            if locations:
                module_lines.append(f"Location: {locations[0]}")
            room_keys = manifest.get("room_keys", [])
            if room_keys:
                module_lines.append(f"Room key: {room_keys[0]}")
            npcs = manifest.get("npcs", [])
            if npcs:
                module_lines.append(f"NPC: {npcs[0]}")
            encounters = manifest.get("encounters", [])
            if encounters:
                module_lines.append(f"Encounter: {encounters[0]}")
        for conflict in conflicts[:3]:
            module_lines.append(f"Conflict: {conflict.get('title', 'rule')} -> {conflict.get('message', '')}")
        for fact in revealed[:3]:
            module_lines.append(f"Revealed: {fact}")
        if not module_lines:
            module_lines.append("No module manifest or conflicts in view.")
        module_preview.update("\n".join(module_lines))

        preview_lines = []
        if self.selected_character_id:
            character = self.repository.get_character(self.active_campaign_slug, self.selected_character_id)
            if character:
                preview_lines.extend(
                    [
                        f"Character: {character.get('name', 'unknown')}",
                        f"Role: {character.get('role', 'adventurer')}",
                        f"Concept: {character.get('concept', 'n/a')}",
                        f"Drive: {character.get('drive', 'n/a')}",
                    ]
                )
        elif self.selected_house_rule_id:
            house_rule = self.repository.get_house_rule(self.active_campaign_slug, self.selected_house_rule_id)
            if house_rule:
                preview_lines.extend(
                    [
                        f"House Rule: {house_rule.get('title', 'house rule')}",
                        f"Rationale: {house_rule.get('rationale', 'n/a') or 'n/a'}",
                        "",
                        house_rule.get("text", "")[:320],
                    ]
                )
        elif self.selected_record_ref:
            record = self.repository.get_record(self.active_campaign_slug, self.selected_record_ref[0], self.selected_record_ref[1])
            if record:
                preview_lines.extend(
                    [
                        f"Record: {record.get('title', 'untitled')}",
                        f"Type: {record.get('record_type', self.selected_record_ref[0])}",
                        f"Tags: {', '.join(record.get('tags', [])) or 'none'}",
                        f"Visibility: {'hidden' if record.get('hidden') else 'public'}",
                        "",
                        record.get("body", "")[:320],
                    ]
                )
        else:
            if self.selected_rulebook_slug:
                preview_lines.append(f"Rulebook selected: {self.selected_rulebook_slug}")
                if self.active_campaign_slug:
                    active_rulebooks = set(self.repository.get_active_rulebooks(self.active_campaign_slug) or self.repository.list_rulebooks())
                    preview_lines.append(f"Attached: {'yes' if self.selected_rulebook_slug in active_rulebooks else 'no'}")
            elif self.selected_module_browser_slug:
                preview_lines.append(f"Module selected: {self.selected_module_browser_slug}")
                preview_lines.append(f"Active: {'yes' if self.selected_module_browser_slug == self.active_module_slug else 'no'}")
            for fact in revealed[:3]:
                preview_lines.append(f"Revealed: {fact}")
            if not preview_lines:
                preview_lines.append("No selected record or character.")
        selection_preview.update("\n".join(preview_lines))

    def log_system(self, message: str) -> None:
        self.query_one("#chat-log", RichLog).write(f"System: {message}")

    def log_ingest(self, message: str) -> None:
        timestamp = utc_now().replace("T", " ").split("+", 1)[0]
        self.query_one("#ingest-results", RichLog).write(f"[{timestamp}] {message}")

    def active_campaign_system(self) -> str:
        if self.active_campaign_slug:
            campaign = self.repository.get_campaign(self.active_campaign_slug)
            if campaign:
                return campaign.system or "generic"
        return self.query_one("#campaign-system", Input).value.strip() or "generic"

    def _log_authoring_fallback(self, reason: str | None) -> None:
        if reason:
            self.log_system(f"AI authoring fallback reason: {reason}")


def run() -> None:
    TabletopMasterApp().run()
