import asyncio
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path

from textual.css.query import NoMatches
from textual.widgets import TextArea

from ouro.config.models import ModelReasoningState
from ouro.tui.runtime.models import (
    QueuedInput,
)
from ouro.tui.runtime.status import model_display_label
from ouro.tui.terminal.presentation import (
    APPROVAL_DESCRIPTIONS,
    APPROVAL_MODE_LABELS,
    PRESENCE_DESCRIPTIONS,
    THINKING_LABELS,
)
from ouro.tui.terminal.theme import DEFAULT_TUI_THEME
from ouro.tui.ui.menu_parts import Choice
from ouro.tui.ui.widgets import HelpView
from ouro.tui.workflows.model_choices import (
    reasoning_choices,
    sorted_models,
)
from ouro.tui.workspace.composer.attachment_picker import AttachmentPicker
from ouro.tui.workspace.composer.catalog import (
    HELP_SHORTCUTS,
    REFERENCE_COMMANDS,
    TUI_COMMANDS,
    TuiCommand,
    TuiCommandArgument,
    argument_suggestion,
    command_named,
    matching_arguments,
    matching_commands,
    plugin_command_options,
    resolve_command,
)
from ouro.tui.workspace.composer.input import Composer
from ouro.tui.workspace.composer.popup import CommandPopup, PopupFooterToggle
from ouro.tui.workspace.composer.queue import QueuedInputPanel, queued_badge
from ouro.tui.workspace.composer.session_picker import SessionPicker
from ouro.tui.workspace.composer.skill_picker import SkillPicker
from ouro.tui.workspace.conversation.history import ConversationHistory
from ouro.tui.workspace.history_flow import HistoryFlow
from ouro.tui.workspace.input_flow import InputFlow
from ouro.tui.workspace.interactions.plan import PlanConfirmationPanel
from ouro.tui.workspace.interactions.questions import AskUserPanel
from ouro.tui.workspace.window import Window

_CLEAR_WORKSPACE_HISTORY_ARGUMENT = "clear"


@dataclass(eq=False, repr=False)
class CommandCompletion:
    win: Window
    inputs: InputFlow
    history: HistoryFlow
    dismissed: str | None = field(default=None, init=False)
    loading_models: bool = field(default=False, init=False)
    plugin_error: str | None = field(default=None, init=False)

    def command_title(self, name: str) -> str:
        return next(c.title for c in TUI_COMMANDS if c.name == name)

    def help_rows(self) -> tuple[Choice, ...]:
        return HelpView(
            HELP_SHORTCUTS,
            tuple((c.name, c.title) for c in REFERENCE_COMMANDS),
            tuple((c.name, c.description) for c in TUI_COMMANDS),
            tuple((c.name, c.title) for c in self.plugin_commands() or ()),
        ).choices()

    def on_text_area_changed(self, message: TextArea.Changed) -> None:
        if not self.win.surface_available():
            return
        if message.text_area is not self.win.app.query_one(Composer):
            return
        composer = message.text_area
        value = composer.text
        command_context = composer.observe_command_change()
        if not self.win.state.session.read_only:
            self.inputs.remember_composer(
                self.win.client.selection.session_id,
                composer.draft_content,
                composer.context_element,
            )
        popup = self.win.app.query_one(CommandPopup)
        ask_user = self.win.app.query_one(AskUserPanel)
        plan_panel = self.win.app.query_one(PlanConfirmationPanel)
        if composer.attachment_menu_open:
            self.show_attachment_menu()
            return
        if (ask_user.display and ask_user.awaiting_freeform) or (
            plan_panel.display and plan_panel.awaiting_feedback
        ):
            popup.hide()
            composer.suggestion = ""
            return
        if value == self.dismissed:
            return
        self.dismissed = None
        if command_context is None:
            popup.hide()
            composer.suggestion = ""
            return
        command_value, _draft = command_context
        name, separator, argument = command_value.partition(" ")
        if not separator:
            commands = matching_commands(name, self.command_catalog())
            popup.show_commands(tuple(sorted(commands, key=lambda item: item.name)))
            composer.suggestion = ""
            return
        static_command = command_named(name)
        if (
            static_command is not None
            and static_command.name == "/model"
            and (
                self.loading_models
                or not argument.strip()
                or popup.argument_command is None
                or popup.argument_command.name != "/model"
            )
        ):
            if not popup.display:
                self.show_command_arguments(command_value)
            popup.set_loading(True)
            if not self.loading_models:
                self.loading_models = True
                self.win.start(self.load_model_menu, exclusive=True, group="model-menu")
            return
        self.show_command_arguments(command_value)

    async def load_model_menu(self) -> None:
        error: Exception | None = None
        try:
            await self.win.refresh_models()
        except Exception as exc:  # noqa: BLE001 - catalog errors are user-visible.
            error = exc
        finally:
            self.loading_models = False
        if not self.win.surface_available():
            return
        composer = self.win.app.query_one(Composer)
        context = composer.command_context()
        if context is None or composer.attachment_menu_open:
            return
        command_value, _draft = context
        command, _argument = resolve_command(command_value, TUI_COMMANDS)
        if (
            command is None
            or command.name != "/model"
            or " " not in command_value
            or composer.text == self.dismissed
        ):
            return
        if error is not None:
            popup = self.win.app.query_one(CommandPopup)
            popup.hide()
            composer.suggestion = ""
            self.win.app.notify(
                f"Could not refresh models: {error}", severity="error", markup=False
            )
            return
        self.show_command_arguments(command_value)

    def show_command_arguments(self, command_value: str) -> None:
        composer = self.win.app.query_one(Composer)
        popup = self.win.app.query_one(CommandPopup)
        name, _, argument = command_value.partition(" ")
        command = self.argument_command(name)
        if command is None or not command.takes_arguments:
            popup.hide()
            composer.suggestion = ""
            return
        arguments = matching_arguments(command, argument)
        if command.name == "/approval":
            unattended = self.win.state.status.unattended
            popup.show_arguments(
                command,
                arguments,
                query=argument,
                footer_toggle=PopupFooterToggle(
                    "here",
                    "away",
                    unattended,
                    description=PRESENCE_DESCRIPTIONS[unattended],
                    key_hint="Tab switch",
                ),
                initial_value=APPROVAL_MODE_LABELS.get(
                    self.win.state.status.approval_mode, self.win.state.status.approval_mode
                ),
            )
            composer.update_suggestion()
            return
        popup.show_arguments(command, arguments, query=argument)
        composer.update_suggestion()

    def on_text_area_selection_changed(self, message: TextArea.SelectionChanged) -> None:
        if not self.win.surface_available():
            return
        composer = self.win.app.query_one(Composer)
        if message.text_area is composer:
            composer.update_suggestion()

    def command_suggestion(
        self,
        composer: Composer,
        popup: CommandPopup,
    ) -> str:
        command_text = composer.command_at_cursor()
        if command_text is None or composer.attachment_menu_open or command_text == self.dismissed:
            return ""
        name, separator, argument = command_text.partition(" ")
        if not separator:
            return ""
        ask_user = self.win.app.query_one(AskUserPanel)
        plan_panel = self.win.app.query_one(PlanConfirmationPanel)
        if (ask_user.display and ask_user.awaiting_freeform) or (
            plan_panel.display and plan_panel.awaiting_feedback
        ):
            return ""
        if (suggestion := popup.suggestion_for(command_text)) is not None:
            return suggestion
        command = self.argument_command(name)
        if command is None or not command.takes_arguments:
            return ""
        arguments = matching_arguments(command, argument)
        selected_value = (
            popup.selected_argument.value if popup.selected_argument is not None else None
        )
        selected = next(
            (item for item in arguments if item.value == selected_value),
            arguments[0] if arguments else None,
        )
        return argument_suggestion(command, argument, selected)

    def matches_command(self, composer: Composer, value: str) -> bool | None:
        if (
            self.win.state.interaction.pending is not None
            and self.win.state.interaction.pending.kind == "question"
        ):
            return False
        name, separator, argument = value.partition(" ")
        if composer.attachment_menu_open:
            if not separator:
                return bool(matching_commands(name, REFERENCE_COMMANDS))
            if name in {"@skill", "@session"}:
                choices = self.win.session_picker if name == "@session" else self.win.skill_picker
                return choices is not None and bool(
                    choices.loading
                    or choices.selected
                    or choices.arguments(argument, self.win.theme)
                )
            picker = self.win.attachment_picker
            return name == "@file" and (
                picker is None
                or picker.loading
                or bool(picker.selected or picker.arguments(argument, self.win.theme))
            )
        if self.model_arguments_loading(composer):
            return True
        if not separator and matching_commands(name):
            return True
        builtin = command_named(name)
        if builtin is None:
            plugins = self.plugin_commands()
            if plugins is None:
                return None
            if not separator:
                return bool(matching_commands(name, plugins))
            command = command_named(name, plugins)
        else:
            command = self.with_argument_options(builtin)
        return command is not None and command.accepts_argument(argument)

    def on_composer_command_navigated(self, message: Composer.CommandNavigated) -> None:
        if self.win.attachment_picker is not None and self.win.attachment_picker.loading:
            return
        composer = self.win.app.query_one(Composer)
        if self.model_arguments_loading(composer):
            return
        popup = self.win.app.query_one(CommandPopup)
        popup.navigate(message.offset)
        composer.update_suggestion()

    def on_composer_command_dismissed(self, _message: Composer.CommandDismissed) -> None:
        composer = self.win.app.query_one(Composer)
        if composer.attachment_menu_open:
            self.win.close_attachment_menu()
            return
        context = composer.command_context()
        session_id = self.win.client.selection.session_id
        if context is None and session_id is not None and composer.context_element is not None:
            self.inputs.set_input_drafts(self.inputs.drafts.finish_edit(session_id))
            self.inputs.interactions.sync_input_state(self.win.state.interaction.pending)
            self.inputs.edit_draft(self.inputs.drafts.content_for(session_id))
            return
        if context is not None and (context[1] or composer.element_spans):
            composer.restore_command_draft(context[1])
            self.dismissed = None
            composer.suggestion = ""
            self.win.app.query_one(CommandPopup).hide()
            return
        self.dismissed = composer.text
        composer.suggestion = ""
        self.win.app.query_one(CommandPopup).hide()

    def command_catalog(self) -> tuple[TuiCommand, ...]:
        return (*TUI_COMMANDS, *(self.plugin_commands() or ()))

    def argument_command(self, name: str) -> TuiCommand | None:
        """Resolve the named command and load only its current choices."""
        command = command_named(name)
        if command is None:
            return command_named(name, self.plugin_commands() or ())
        return self.with_argument_options(command)

    def with_argument_options(self, command: TuiCommand) -> TuiCommand:
        match command.name:
            case "/workspace":
                welcome = self.win.client.selection.session_id is None
                return replace(
                    command,
                    argument_hint=command.argument_hint if welcome else None,
                    argument_options=self.workspace_arguments(),
                    freeform_arguments=welcome,
                )
            case "/navigate":
                options = self.navigate_options()
            case "/fork":
                options = self.fork_arguments()
            case "/edit":
                options = self.user_message_arguments(direct_only=True)
            case "/approval":
                options = self.approval_arguments()
            case "/thinking" if self.win.state.status.reasoning is not None:
                options = _reasoning_arguments(self.win.state.status.reasoning)
                hint = "[" + "|".join(option.value for option in options) + "]" if options else None
                return replace(command, argument_hint=hint, argument_options=options)
            case "/model":
                options = tuple(
                    TuiCommandArgument(
                        value=model.key,
                        description=model.provider_display_name or "Other models",
                        label=model_display_label(model),
                    )
                    for model in sorted_models(self.win.state.status.models)
                )
            case "/unqueue":
                options = self.queued_input_arguments()
            case _:
                return command
        return replace(command, argument_options=options)

    def model_arguments_loading(self, composer: Composer) -> bool:
        if not self.loading_models:
            return False
        context = composer.command_context()
        if context is None:
            return False
        name, separator, _ = context[0].partition(" ")
        command = command_named(name)
        return bool(separator) and command is not None and command.name == "/model"

    def approval_arguments(self) -> tuple[TuiCommandArgument, ...]:
        mode = self.win.state.status.approval_mode
        return tuple(
            TuiCommandArgument(
                APPROVAL_MODE_LABELS[value],
                description,
                trailing="current" if value == mode else "",
            )
            for value, description in APPROVAL_DESCRIPTIONS.items()
        )

    def workspace_arguments(self) -> tuple[TuiCommandArgument, ...]:
        recent_workspaces = (
            self.win.state.display.preferences.recent_workspaces
            if self.win.client.selection.session_id is None
            else ()
        )
        return (
            *(
                TuiCommandArgument(workspace, "", is_suggestion=True)
                for workspace in recent_workspaces
            ),
            TuiCommandArgument(
                _CLEAR_WORKSPACE_HISTORY_ARGUMENT,
                "",
                label="clear",
                accent=self.win.theme.danger,
            ),
        )

    def queued_input_arguments(self) -> tuple[TuiCommandArgument, ...]:
        inputs = self.win.app.query_one(QueuedInputPanel).inputs
        return tuple(
            TuiCommandArgument(
                value=item.input_id,
                description=(
                    "Accepted input awaiting dispatch"
                    if not self.win.app.query_one(QueuedInputPanel).waiting
                    else "Follow-up message"
                    if item.mode == "follow_up"
                    else "Active-run guidance"
                ),
                label=f"{index}. {_queued_input_preview(item)}",
                trailing_badge=queued_badge(item),
            )
            for index, item in enumerate(inputs, start=1)
        )

    def navigate_options(self) -> tuple[TuiCommandArgument, ...]:
        """Build /navigate argument options from the live dialogue state."""
        return (
            TuiCommandArgument("top", "Jump to the first message"),
            TuiCommandArgument("bottom", "Jump to the latest message"),
            *self.user_message_arguments(),
        )

    def fork_arguments(self) -> tuple[TuiCommandArgument, ...]:
        """Build /fork targets through the same numbered user-message projection."""

        if self.win.client.selection.session_id is None:
            return ()
        return (
            TuiCommandArgument(
                "full",
                "Fork the complete current session",
                label="Full",
            ),
            *self.user_message_arguments(),
        )

    def user_message_arguments(
        self, *, direct_only: bool = False
    ) -> tuple[TuiCommandArgument, ...]:
        """Project visible user turns as stable numbered command options."""

        if self.win.state.history.next_before_seq is not None:
            if not self.history.history_loading and not self.win.state.history.load_failed:
                self.history.request_earlier_history(all_pages=True)
            return ()
        try:
            history = self.win.app.query_one(ConversationHistory)
        except NoMatches:
            return ()
        return tuple(
            TuiCommandArgument(f"#{index}", _summarize(entry.text), is_suggestion=direct_only)
            for index, entry in enumerate(history.buffer.user_entries, start=1)
            if not direct_only or entry.direct_user_input
        )

    def plugin_commands(self) -> tuple[TuiCommand, ...] | None:
        if not self.win.client.started:
            return ()
        try:
            commands = self.win.client.sessions.plugin_commands()
        except Exception as exc:  # noqa: BLE001 - keep builtin commands available on catalog failure.
            if str(exc) != self.plugin_error:
                self.plugin_error = str(exc)
                self.win.notify_error("Could not load plugin commands", exc)
            return None
        self.plugin_error = None
        return plugin_command_options(commands, separator=self.win.theme.inline_separator)

    def on_composer_attachment_requested(self, message: Composer.AttachmentRequested) -> None:
        if self.win.state.session.read_only or self.win.state.interaction.pending is not None:
            self.win.app.query_one(Composer).import_pending = False
            self.win.close_attachment_menu()
            return
        if message.paste is None:
            composer = self.win.app.query_one(Composer)
            composer.begin_attachment_menu()
            self.show_attachment_menu()
        else:
            self.win.start(
                partial(self.inputs.attach_files, message.paste),
                exclusive=True,
                group="attachment-import",
            )

    async def load_attachment_directory(self, directory: Path) -> None:
        picker = self.win.attachment_picker
        if picker is None:
            return
        revision = self.win.client.selection.revision
        composer = self.win.app.query_one(Composer)
        query = composer.text
        picker.loading = True
        self.win.app.query_one(CommandPopup).set_loading(True)
        try:
            entries = await asyncio.to_thread(picker.read_directory, directory)
        except OSError as exc:
            if (
                picker is self.win.attachment_picker
                and revision == self.win.client.selection.revision
            ):
                picker.loading = False
                self.show_attachment_menu()
                self.win.notify_error("Could not list files", exc)
            return
        if picker is self.win.attachment_picker and revision == self.win.client.selection.revision:
            with self.win.app.batch_update():
                if picker.loaded and composer.text == query:
                    composer.set_attachment_query("")
                picker.directory, picker.entries = directory, entries
                picker.loading, picker.loaded = False, True
                self.show_attachment_menu()

    async def load_skill_options(self, picker: SkillPicker) -> None:
        revision = self.win.client.selection.revision
        self.win.app.query_one(CommandPopup).set_loading(True)
        try:
            skills = await self.win.client.config.skill_invocation_options()
        except Exception as exc:  # noqa: BLE001 - report discovery failures at the UI boundary.
            if picker is self.win.skill_picker:
                self.win.close_attachment_menu()
                if revision == self.win.client.selection.revision:
                    self.win.notify_error("Could not list skills", exc)
            return
        if picker is self.win.skill_picker and revision != self.win.client.selection.revision:
            self.win.close_attachment_menu()
            return
        if picker is self.win.skill_picker:
            picker.load(skills, self.win.app.query_one(Composer).draft_content.skills)
            self.show_attachment_menu()

    async def load_session_options(self, picker: SessionPicker) -> None:
        sid = self.win.client.selection.session_id
        revision = self.win.client.selection.revision
        self.win.app.query_one(CommandPopup).set_loading(True)
        try:
            rows = await self.win.client.sessions.list_sessions(related_to=sid) if sid else ()
        except Exception as exc:
            if picker is self.win.session_picker:
                self.win.close_attachment_menu()
                if revision == self.win.client.selection.revision:
                    self.win.notify_error("Could not list related sessions", exc)
            return
        if picker is self.win.session_picker:
            if revision != self.win.client.selection.revision:
                self.win.close_attachment_menu()
                return
            picker.load(rows, self.win.app.query_one(Composer).draft_content.sessions)
            self.show_attachment_menu()

    def show_attachment_menu(self) -> None:
        if not self.win.surface_available():
            return
        composer = self.win.app.query_one(Composer)
        context = composer.command_context()
        if not composer.attachment_menu_open:
            return
        if context is None or not context[0].startswith("@"):
            self.win.close_attachment_menu()
            return
        name, separator, query = context[0].partition(" ")
        popup = self.win.app.query_one(CommandPopup)
        composer.suggestion = ""
        if name != "@session" or not separator:
            self.win.session_picker = None
        if not separator:
            self.win.attachment_picker = None
            self.win.skill_picker = None
            popup.show_commands(matching_commands(name, REFERENCE_COMMANDS))
            return
        if name not in {command.name for command in REFERENCE_COMMANDS}:
            popup.hide()
            return
        composer.reference_command = name
        if name == "@session":
            self.win.attachment_picker = None
            self.win.skill_picker = None
            if self.win.session_picker is None:
                self.win.session_picker = SessionPicker()
                self.win.start(
                    partial(self.load_session_options, self.win.session_picker),
                    exclusive=True,
                    group="session-options",
                )
            if self.win.session_picker.loading:
                return
            arguments = self.win.session_picker.arguments(query, self.win.theme)
            selection_count = len(self.win.session_picker.selected)
            title, heading = "No matching related sessions", "Related sessions"
        elif name == "@skill":
            self.win.attachment_picker = None
            if self.win.skill_picker is None:
                self.win.skill_picker = SkillPicker()
                self.win.start(
                    partial(self.load_skill_options, self.win.skill_picker),
                    exclusive=True,
                    group="skill-options",
                )
            if self.win.skill_picker.loading:
                return
            arguments = self.win.skill_picker.arguments(query, self.win.theme)
            selection_count = len(self.win.skill_picker.selected)
            title, heading = "No matching skills", "Skills"
        else:
            self.win.skill_picker = None
            if self.win.attachment_picker is None:
                directory = Path(
                    self.win.state.status.workspace
                    or self.win.client.selection.workspace
                    or Path.cwd()
                )
                self.win.attachment_picker = AttachmentPicker(
                    directory, limit=max(0, 16 - len(composer.draft_content.attachments))
                )
                self.win.attachment_picker.loading = True
                self.win.start(
                    partial(self.load_attachment_directory, directory),
                    exclusive=True,
                    group="attachment-directory",
                )
            picker = self.win.attachment_picker
            if picker.loading:
                return
            arguments = picker.arguments(query, self.win.theme)
            title = "No matching files"
            heading = str(picker.directory)
            selection_count = len(picker.selected)
        popup.show_arguments(
            TuiCommand(name, title, "Reference files, skills or sessions"),
            arguments,
            query=query,
            heading=heading,
            selection_count=selection_count,
            hint=self.win.theme.inline_separator.join(
                ("↑/↓ move", "Space select", "Enter open / reference", "Esc close")
            ),
        )

    def on_composer_attachment_toggled(self, _message: Composer.AttachmentToggled) -> None:
        choices = self.win.session_picker or self.win.skill_picker
        if choices is not None:
            argument = self.win.app.query_one(CommandPopup).selected_argument
            if argument is not None:
                choices.toggle(argument)
                self.show_attachment_menu()
            return
        picker = self.win.attachment_picker
        argument = self.win.app.query_one(CommandPopup).selected_argument
        if picker is not None and not picker.loading and argument is not None:
            try:
                picker.toggle(argument.value)
            except ValueError as exc:
                self.win.app.notify(str(exc), severity="warning", markup=False)
            self.show_attachment_menu()

    def choose_attachment(self) -> None:
        picker = self.win.attachment_picker
        if picker is not None and picker.loading:
            return
        choices = self.win.session_picker or self.win.skill_picker
        if choices and choices.loading:
            return
        popup = self.win.app.query_one(CommandPopup)
        composer = self.win.app.query_one(Composer)
        if popup.selected_command is not None:
            composer.select_reference_command(popup.selected_command.name)
            self.show_attachment_menu()
            return
        if self.win.session_picker is not None:
            refs = self.win.session_picker.references(popup.selected_argument)
            if refs:
                if len(refs) + len(composer.draft_content.sessions) > 16:
                    self.win.app.notify("Choose up to 16 sessions", severity="warning")
                    return
                self.win.close_attachment_menu()
                composer.insert_elements(refs)
            return
        if self.win.skill_picker is not None:
            argument = popup.selected_argument
            skills = self.win.skill_picker.skills_for(argument)
            if skills:
                self.win.close_attachment_menu()
                composer.insert_skills(skills)
            return
        argument = self.win.app.query_one(CommandPopup).selected_argument
        if picker is None:
            return
        value = argument.value if argument is not None else ""
        directory = picker.directory_for(value)
        if directory is not None:
            self.win.start(
                partial(self.load_attachment_directory, directory),
                exclusive=True,
                group="attachment-directory",
            )
            return
        paths = picker.files_for(value)
        if paths:
            self.win.close_attachment_menu()
            self.win.app.query_one(Composer).import_pending = True
            self.win.start(
                partial(self.inputs.reference_files, paths),
                exclusive=True,
                group="attachment-reference",
            )


def _queued_input_draft(item: QueuedInput) -> str:
    return " ".join(
        (
            *["@" + ref["title"] for ref in item.payload.get("sessions", ())],
            *["@" + skill["name"] for skill in item.payload.get("skills", ())],
            item.payload.get("text", ""),
        )
    ).strip()


def _queued_input_preview(item: QueuedInput) -> str:
    return _summarize(_queued_input_draft(item), limit=64) or "(empty message)"


def _summarize(text: str, limit: int = 60) -> str:
    """Collapse whitespace and truncate so user messages fit a single menu line."""
    flat = " ".join(text.split())
    if len(flat) <= limit:
        return flat
    return flat[: limit - 1] + "…"


def _reasoning_arguments(state: ModelReasoningState) -> tuple[TuiCommandArgument, ...]:
    return tuple(
        TuiCommandArgument(
            choice.value,
            "Choose a thinking summary mode"
            if choice.group == "SUMMARY"
            else _reasoning_description(choice.value),
            label=f"Summary: {choice.label}" if choice.group == "SUMMARY" else choice.label,
        )
        for choice in reasoning_choices(
            state.capability,
            selected=state.effective.effort or state.effective.mode,
            requested=state.requested,
            theme=DEFAULT_TUI_THEME,
        )
    )


def _reasoning_description(value: str) -> str:
    if value == "default":
        return "Use the model's default thinking level"
    if value == "enabled":
        return "Enable model thinking"
    if value == "disabled":
        return "Turn off thinking for future replies"
    return f"Use {THINKING_LABELS[value].lower()} thinking effort"
