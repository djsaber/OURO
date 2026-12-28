import asyncio
import json
import logging
from dataclasses import dataclass, replace
from functools import partial
from typing import cast

from textual.widgets import Input, TextArea
from textual.worker import Worker

from ouro.kernel.errors import OuroError
from ouro.kernel.message import MessageRecord
from ouro.serialization.input import InputContent, UserMessageEdit
from ouro.tui.runtime.models import SessionSummary
from ouro.tui.runtime.status import describe_run_pause
from ouro.tui.terminal.rendering import HostScreen
from ouro.tui.ui.widgets import ActivityIndicator, BrandHeader, StatusLine
from ouro.tui.workflows.actions import ActionMenus
from ouro.tui.workflows.model_choices import ModelControls
from ouro.tui.workspace.completion import _CLEAR_WORKSPACE_HISTORY_ARGUMENT, CommandCompletion
from ouro.tui.workspace.composer.catalog import (
    resolve_command,
)
from ouro.tui.workspace.composer.input import Composer
from ouro.tui.workspace.composer.popup import CommandPopup
from ouro.tui.workspace.composer.queue import QueuedInputPanel
from ouro.tui.workspace.conversation.history import ConversationHistory
from ouro.tui.workspace.conversation.history_models import TranscriptEntry
from ouro.tui.workspace.conversation.transcript import attachments_for, editable_input_content
from ouro.tui.workspace.conversation.view import ConversationView
from ouro.tui.workspace.input_flow import InputFlow
from ouro.tui.workspace.session_flow import SessionFlow
from ouro.tui.workspace.window import Window

_LOG = logging.getLogger(__name__)
_PERMISSION_COMMANDS = {"/approval"}


@dataclass(eq=False, repr=False)
class Commands:
    win: Window
    sessions: SessionFlow
    inputs: InputFlow
    completion: CommandCompletion
    actions: ActionMenus
    models: ModelControls

    def on_composer_command_submitted(self, message: Composer.CommandSubmitted) -> None:
        if self.command_interrupted(message.command_text, message.session_id):
            return
        if self.win.state.session.read_only:
            self.win.app.notify(
                "To send a message, return to the conversation that started this subagent.",
                severity="warning",
            )
            return
        if self.win.app.query_one(Composer).attachment_menu_open:
            self.completion.choose_attachment()
            return
        popup = self.win.app.query_one(CommandPopup)
        composer = self.win.app.query_one(Composer)
        interaction = self.win.state.interaction.pending
        if (
            interaction is not None
            and interaction.kind == "question"
            and self.inputs.answer_question(message.text)
        ):
            composer.clear()
            popup.hide()
            self.completion.dismissed = None
            return
        value = message.command_text
        if self.completion.model_arguments_loading(composer):
            return
        selected = popup.selected_command
        if selected is not None and selected.takes_arguments and selected.name != "/context":
            self.inputs.edit_command(f"{selected.name} ", draft=message.draft)
            return
        argument_command = popup.argument_command
        selected_argument = popup.selected_argument
        if argument_command is not None and selected_argument is not None:
            _command_text, _separator, argument = message.command_text.partition(" ")
            head, head_separator, remainder = argument.strip().partition(" ")
            option_is_complete = head.casefold() == selected_argument.value.casefold()
            if not option_is_complete or (
                selected_argument.requires_value and (not head_separator or not remainder.strip())
            ):
                selected_value = f"{argument_command.name} {selected_argument.value}"
                if selected_argument.requires_value:
                    self.inputs.edit_command(f"{selected_value} ", draft=message.draft)
                    return
                value = selected_value
        value = selected.name if selected is not None else value
        composer.restore_command_draft(message.draft)
        self.inputs.remember_composer(
            self.win.client.selection.session_id, composer.input_content, composer.context_element
        )
        popup.hide()
        self.completion.dismissed = None
        self.win.start(
            partial(
                self.execute_composer_command, value, self.win.visible_history(), message.session_id
            ),
            group="composer-command",
        )

    def command_interrupted(self, value: str, source_id: str | None) -> bool:
        if (
            source_id == self.win.client.selection.session_id
            and not self.win.state.session.read_only
        ):
            return False
        command, _ = resolve_command(value)
        if command is not None and command.name in _PERMISSION_COMMANDS:
            self.win.app.notify(
                "Conversation changed. Permission settings were not changed.",
                severity="warning",
            )
            return True
        if command is None or command.name != "/btw":
            return False
        if source_id is not None:
            self.win.state.interaction.interrupted_commands[source_id] = value
        self.win.app.notify(
            "Reopen the conversation where you entered /btw to continue.",
            severity="warning",
        )
        return True

    async def execute_composer_command(
        self, value: str, history: tuple[str, int, int] | None, source_id: str | None
    ) -> None:
        with self.win.app.query_one(ActivityIndicator).pending_operation():
            async with self.win.state.interaction.submission_lock:
                if self.command_interrupted(value, source_id):
                    return
                if history != self.win.visible_history():
                    command, _ = resolve_command(value)
                    if command is not None and command.name in {"/edit", "/fork"}:
                        self.win.app.notify(
                            "Conversation history changed. Select the message again.",
                            severity="warning",
                        )
                        return
                await self.dispatch_command(value, source_id=source_id)

    async def dispatch_command(self, value: str, *, source_id: str | None = None) -> None:
        session_state = self.win.state.session
        command, argument = resolve_command(value)
        if command is None:
            self.win.start(partial(self.run_plugin_command, value), group="plugin-command")
            return
        if command.name == "/quit":
            await self.win.app.action_quit()
        elif command.name == "/new":
            await self.sessions.new_session()
        elif command.name == "/btw":
            if argument or self.win.client.selection.session_id is None or session_state.read_only:
                self.win.app.notify(
                    "Type /btw on its own in a conversation where you can send messages.",
                    severity="warning",
                )
                return
            revision = session_state.revision
            try:
                branch = await self.win.client.sessions.create_side_conversation()
                if revision == session_state.revision:
                    await self.sessions.show_observed_session(
                        branch.session.session_id, inherit_progress=False
                    )
            except (OuroError, ValueError) as exc:
                self.win.notify_error("Side conversation unavailable", exc)
        elif command.name == "/workspace":
            if argument.casefold() == _CLEAR_WORKSPACE_HISTORY_ARGUMENT:
                await self.actions.clear_recent_workspaces()
            elif argument:
                await self.select_workspace(argument)
        elif command.name == "/sessions":
            self.actions.request_menu_navigation("sessions")
        elif command.name == "/actions":
            self.actions.request_menu_navigation("actions")
        elif command.name == "/continue":
            if argument:
                self.win.app.notify(
                    "Type /continue on its own to continue this conversation.", severity="warning"
                )
            else:
                self.win.start(partial(self.continue_session, source_id), group="session-history")
        elif command.name == "/edit":
            if argument:
                await self.edit_message(argument)
            elif (
                self.win.state.history.next_before_seq is None
                and not self.completion.user_message_arguments(direct_only=True)
            ):
                self.win.app.notify(
                    "There are no messages here that you can edit.", severity="warning"
                )
            else:
                self.inputs.edit_command(
                    "/edit ", draft=self.win.app.query_one(Composer).input_text
                )
        elif command.name == "/fork":
            if argument:
                self.win.start(
                    partial(self.fork_session, argument.casefold()),
                    exclusive=True,
                    group="session-fork",
                )
        elif command.name == "/model":
            if argument:
                await self.models.select_model(argument)
        elif command.name == "/approval":
            if argument:
                await self.models.apply_approval_command(argument)
            else:
                self.open_approval_command()
        elif command.name == "/thinking":
            if argument:
                await self.models.set_reasoning(argument.casefold())
            else:
                self.models.action_thinking_settings()
        elif command.name == "/thoughts":
            if argument:
                await self.win.set_reasoning_expanded(argument.casefold())
        elif command.name == "/compact":
            if not argument:
                self.win.start(self.compact_session, exclusive=True, group="compaction")
        elif command.name == "/context":
            session_id = argument or session_state.visible_id
            if session_id is None:
                self.win.app.notify(
                    "Open a conversation or enter /context <session_id>.", severity="warning"
                )
            elif len(session_id.split()) != 1:
                self.win.app.notify("Use /context with at most one session ID.", severity="warning")
            else:
                self.win.start(
                    partial(self.show_session_context, session_id, session_state.revision),
                    exclusive=True,
                    group="session-context",
                )
        elif command.name == "/summary":
            if argument:
                self.win.app.notify(
                    "Type /summary on its own to view conversation summaries.", severity="warning"
                )
            else:
                self.win.start(self.show_session_summaries, exclusive=True, group="session-summary")
        elif command.name == "/export":
            if argument:
                self.win.app.notify(
                    "Type /export on its own to export this conversation.", severity="warning"
                )
            else:
                self.actions.data_transfer.export_session(session_state.visible_id)
        elif command.name == "/unqueue":
            if argument:
                await self.unqueue_message(argument)
        elif command.name == "/navigate":
            self.sessions.history.navigate_to(argument)
        elif command.name == "/abort":
            self.action_abort()
        elif command.name == "/help":
            self.actions.request_menu_navigation("help")

    def open_approval_command(self) -> None:
        if self.win.state.session.read_only or self.win.state.interaction.pending is not None:
            return
        composer = self.win.app.query_one(Composer)
        if composer.disabled:
            return
        context = composer.command_context()
        draft = context[1] if context is not None else composer.input_text
        self.completion.dismissed = None
        self.inputs.edit_command("/approval ", draft=draft)
        self.completion.show_command_arguments("/approval ")

    def on_composer_command_toggled(self) -> None:
        if self.win.state.session.read_only or self.win.state.interaction.pending is not None:
            return
        popup = self.win.app.query_one(CommandPopup)
        if (
            not popup.display
            or popup.argument_command is None
            or popup.argument_command.name != "/approval"
        ):
            return
        source_id = self.win.client.selection.session_id
        self.win.start(
            partial(self._toggle_approval_presence, source_id),
            group="composer-command",
        )

    async def _toggle_approval_presence(self, source_id: str | None) -> None:
        with self.win.app.query_one(ActivityIndicator).pending_operation():
            async with self.win.state.interaction.submission_lock:
                if self.command_interrupted("/approval", source_id):
                    return
                if not await self.models.set_unattended("", notify=self.win.has_active_run()):
                    return
                if not self.win.surface_available():
                    return
                self.win.apply_approval_status(
                    self.win.state.status.approval_mode,
                    unattended=self.win.state.status.unattended,
                )
                popup = self.win.app.query_one(CommandPopup)
                composer = self.win.app.query_one(Composer)
                context = composer.command_context()
                if (
                    popup.display
                    and popup.argument_command is not None
                    and popup.argument_command.name == "/approval"
                    and context is not None
                    and " " in context[0]
                ):
                    self.completion.show_command_arguments(context[0])

    async def select_workspace(self, value: str) -> None:
        status = self.win.state.status
        try:
            workspace = await self.win.client.selection.set_workspace(value)
        except Exception as exc:  # noqa: BLE001 - validation errors are user-visible.
            self.win.notify_error("Could not change workspace", exc)
            return
        status.workspace = workspace
        status.system = replace(status.system, workspace=workspace)
        self.win.app.query_one(BrandHeader).set_context(workspace=workspace)
        self.win.set_welcome_system_status(status.system)
        self.inputs.set_input_drafts(
            self.inputs.drafts.model_copy(update={"welcome_workspace": workspace})
        )
        await self.actions.remember_workspace(workspace)

    async def unqueue_message(self, queue_id: str) -> None:
        session_id = self.win.client.selection.session_id
        items = self.win.app.query_one(QueuedInputPanel).inputs
        cancelled = next((item for item in items if item.input_id == queue_id), None)
        try:
            if cancelled and not await self.win.client.sessions.cancel_queued_user_input(queue_id):
                cancelled = None
        except Exception as exc:  # noqa: BLE001 - surface application boundary failures.
            self.win.notify_error("Could not remove the queued message", exc)
            return
        if cancelled is None:
            self.win.app.notify(
                "That message is no longer queued",
                severity="warning",
                markup=False,
            )
            return
        body = cancelled.payload
        attachments = body.get("attachments") or await self.win.client.sessions.input_attachments(
            session_id or "", tuple(body.get("resource_ids", ()))
        )
        content = InputContent(
            text=body.get("text", ""), attachments=attachments, skills=body.get("skills", ())
        )
        try:
            await self.inputs.sync_queued_inputs()
        except Exception as exc:  # noqa: BLE001 - cancellation already committed.
            self.win.app.notify(
                f"Could not refresh the list of queued messages: {exc}",
                severity="warning",
                markup=False,
            )
        if await self.inputs.restore_unsent_input(content, session_id):
            self.win.app.notify("Added the queued message to the end of your draft.")

    async def run_plugin_command(self, value: str) -> None:
        selection = self.win.client.selection
        revision = selection.revision
        view_revision = self.win.state.session.revision
        command_text, _, argument = value.strip().partition(" ")
        selector = command_text.removeprefix("/")
        creating_projection = self.win.state.session.projection is None
        if creating_projection:
            self.win.app.query_one(Composer).disabled = True

        def submitted() -> None:
            if revision == selection.revision:
                self.win.schedule_session_status_refresh()
                session_id = selection.session_id
                if session_id is not None:
                    _worker: Worker[None] = self.win.app.run_worker(
                        partial(
                            self.sessions.observe_accepted_input,
                            session_id,
                            revision,
                            view_revision,
                        ),
                        group="input-observation",
                    )

        try:
            result = await self.win.client.sessions.execute_plugin_command(
                selector, argument.strip(), on_submitted=submitted
            )
            if revision != selection.revision:
                await self.win.refresh_welcome_status()
                return
            if result is None:
                self.win.app.notify(
                    f"Unknown command: {command_text}. Use /help to see available commands.",
                    severity="warning",
                    markup=False,
                )
                return
            command_output = (
                result.content if result.command_notice is None else result.command_notice
            )
            command_data = result.data if result.command_notice is None else None
            has_command_presentation = bool(command_output or command_data)
            if (
                has_command_presentation
                and not result.run_results
                and self.win.state.session.projection is None
                and selection.session_id is not None
            ):
                await self.sessions.open_session(selection.session_id)
            if command_output:
                await self.win.app.query_one(ConversationView).add_command_output(command_output)
            elif command_data:
                await self.win.app.query_one(ConversationView).add_command_output(
                    json.dumps(command_data, ensure_ascii=False, indent=2)
                )
            if result.run_results:
                await self.inputs.sync_queued_inputs(result.run_results[-1].run.session_id)
        except Exception as exc:  # noqa: BLE001 - plugin failures are user-visible.
            self.win.notify_error("Plugin command failed", exc)
        finally:
            if creating_projection and revision == selection.revision:
                self.inputs.interactions.sync_input_state(
                    self.win.state.interaction.pending, focus=True
                )

    async def show_session_context(self, session_id: str, view_revision: int) -> None:
        try:
            output = await self.win.client.sessions.session_context_preview(session_id)
        except Exception as exc:  # noqa: BLE001 - query failures are user-visible.
            _LOG.warning("Could not load session context: %s", exc)
            if self.win.surface_available() and self.win.state.session.revision == view_revision:
                self.win.app.notify(
                    "Could not load model context for that conversation.", severity="error"
                )
            return
        async with self.win.state.session.surface_lock:
            if not self.win.surface_available() or self.win.state.session.revision != view_revision:
                return
            entry = (
                TranscriptEntry(
                    kind="command",
                    text=output.plain,
                    text_spans=tuple(output.spans),
                    truncate_lines=True,
                )
                if output is not None
                else TranscriptEntry(
                    kind="notice", text="No model request has been prepared for this conversation."
                )
            )
            await self.win.app.query_one(ConversationView).add_command_output(entry)

    async def show_session_summaries(self) -> None:
        session_id = self.win.state.session.visible_id
        if session_id is None:
            self.win.app.notify("Open a conversation to see its summaries.", severity="warning")
            return
        try:
            summaries = await self.win.client.sessions.session_summaries(session_id)
        except Exception as exc:  # noqa: BLE001 - query errors are user-visible.
            _LOG.warning("Could not load session summaries: %s", exc)
            self.win.app.notify(
                "Could not load the summaries for this conversation.", severity="error"
            )
            return
        async with self.win.state.session.surface_lock:
            if not self.win.surface_available() or self.win.state.session.visible_id != session_id:
                return
            await self.win.app.query_one(ConversationView).add_command_output(
                _format_session_summaries(summaries)
            )

    async def compact_session(self) -> None:
        if self.win.has_active_run():
            self.win.app.notify(
                "Wait for the task to finish or stop it before summarizing the conversation.",
                severity="warning",
            )
            return
        if self.win.client.selection.session_id is None:
            return
        composer = self.win.app.query_one(Composer)
        composer.disabled = True
        self.win.app.query_one(StatusLine).indicator.set_activity("compacting")
        try:
            await self.win.client.sessions.compact()
            await self.win.refresh_welcome_status()
        except Exception as exc:  # noqa: BLE001 - compaction errors are user-visible.
            self.win.app.query_one(StatusLine).indicator.set_activity("failed")
            self.win.notify_error("Could not compact the conversation", exc)
        finally:
            self.inputs.interactions.sync_input_state(
                self.win.state.interaction.pending, focus=True
            )

    async def action_copy_or_abort(self) -> None:
        focused = self.win.app.focused
        selected = focused.selected_text if isinstance(focused, (Input, TextArea)) else ""
        selected = selected or (self.win.app.screen.get_selected_text() or "")
        if selected:
            await cast(HostScreen, self.win.app.screen_stack[0]).copy_text(selected)
            return
        self.action_abort()

    def action_abort(self) -> None:
        if self.win.state.session.read_only:
            return
        if not self.win.has_active_run():
            return
        self.win.start(self.abort_run, exclusive=True, group="abort")

    async def abort_run(self) -> None:
        try:
            await self.win.client.sessions.abort()
        except Exception as exc:  # noqa: BLE001
            self.win.notify_error("Could not stop the task", exc)

    async def continue_session(self, session_id: str | None) -> None:
        session_state = self.win.state.session
        if session_id != self.win.client.selection.session_id:
            self.win.app.notify(
                "The conversation changed before /continue started.", severity="warning"
            )
            return
        if (
            session_state.read_only
            or self.win.has_active_run()
            or self.win.activity_override is not None
            or session_id in session_state.continuing
        ):
            self.win.app.notify(
                "Continue from the main conversation once its current work has finished.",
                severity="warning",
            )
            return
        if session_id is None:
            self.win.app.notify("Open the conversation you want to continue.", severity="warning")
            return
        revision = self.win.client.selection.revision
        session_state.continuing.add(session_id)
        try:
            self.win.app.query_one(StatusLine).indicator.set_activity("preparing_model")
            result = await self.win.client.sessions.continue_session(session_id)
            await self.win.refresh_welcome_status()
            if not self.win.owns_session_surface(session_id):
                return
            if result.run.termination_reason == "paused":
                self.win.app.notify(
                    describe_run_pause(result.run), severity="warning", markup=False
                )
            elif result.run.termination_reason == "failed":
                self.win.app.notify(
                    result.run.error or "The task failed.",
                    title="Could not continue the conversation",
                    severity="warning",
                    markup=False,
                )
        except Exception as exc:  # noqa: BLE001 - command failures are user-visible.
            self.win.notify_error("Could not continue the conversation", exc, severity="warning")
        finally:
            session_state.continuing.remove(session_id)
            if revision == self.win.client.selection.revision:
                self.sessions.restore_projection_activity(session_state.projection)
                self.inputs.interactions.sync_input_state(
                    self.win.state.interaction.pending, focus=True
                )

    async def numbered_user_message(
        self, session_id: str, target: str, *, direct_only: bool = False
    ) -> MessageRecord:
        number = target.removeprefix("#")
        if number == target or not number.isdecimal() or int(number) < 1:
            raise ValueError("Choose a message by its number, such as #1.")
        revision = self.win.state.session.revision
        if page := self.sessions.history.request_earlier_history(all_pages=True):
            await asyncio.shield(page)
        if (
            revision != self.win.state.session.revision
            or self.win.state.history.next_before_seq is not None
        ):
            raise ValueError("Conversation history changed or could not be loaded")
        entries = self.win.app.query_one(ConversationHistory).buffer.user_entries
        index = int(number) - 1
        if index >= len(entries):
            raise ValueError(f"There is no message numbered {target} in this list.")
        entry = entries[index]
        if entry.message_id is None or (direct_only and not entry.direct_user_input):
            raise ValueError(
                f"Choose a message you sent. Message {target} is unavailable for this action."
            )
        return await self.win.client.sessions.message(session_id, entry.message_id)

    async def message_draft(self, session_id: str, message: MessageRecord) -> InputContent:
        attachments = attachments_for(message) or await self.win.client.sessions.input_attachments(
            session_id, tuple(message.resource_ids)
        )
        return editable_input_content(message, attachments)

    async def edit_message(self, target: str) -> None:
        if (
            self.win.state.session.read_only
            or self.win.has_active_run()
            or self.win.client.selection.session_id in self.win.state.session.continuing
            or self.win.app.query_one(Composer).submission_pending
        ):
            self.win.app.notify(
                "Edit messages in the main conversation once its current work has finished.",
                severity="warning",
            )
            return
        history = self.win.visible_history()
        if history is None:
            self.win.app.notify("There are no messages here that you can edit.", severity="warning")
            return
        session_id, history_epoch, message_count = history
        composer = self.win.app.query_one(Composer)
        previous_target = composer.context_element
        self.win.state.interaction.editing = session_id
        self.inputs.interactions.sync_input_state(self.win.state.interaction.pending)
        try:
            selected = await self.numbered_user_message(session_id, target, direct_only=True)
            content = await self.message_draft(session_id, selected)
            if history != self.win.visible_history():
                raise ValueError("Conversation history changed. Select the message again.")
            if composer.context_element is not previous_target:
                return
            edit = UserMessageEdit(
                message_id=selected.message_id,
                history_epoch=history_epoch,
                message_count=message_count,
            )
            self.inputs.set_input_drafts(self.inputs.drafts.edit_message(session_id, edit, content))
            self.inputs.edit_draft(content)
        except Exception as exc:  # noqa: BLE001 - report an unavailable history selection.
            self.win.app.notify(str(exc), severity="warning", markup=False)
        finally:
            self.win.state.interaction.editing = None
            self.inputs.interactions.sync_input_state(self.win.state.interaction.pending)

    async def fork_session(
        self,
        target: str,
    ) -> None:
        session_state = self.win.state.session
        if self.win.has_active_run():
            self.win.app.notify(
                "Stop the current task before copying the conversation", severity="warning"
            )
            return
        session_id = self.win.client.selection.session_id
        if session_id is None:
            return
        content: InputContent | None = None
        revision = session_state.revision
        session_state.forking_revision = revision
        self.win.app.query_one(StatusLine).indicator.set_activity("forking")
        try:
            if target == "full":
                result = await self.win.client.sessions.branch_session()
            else:
                selected_message = await self.numbered_user_message(session_id, target)
                if not self.win.owns_session_surface(session_id):
                    raise ValueError("The conversation changed. Select the message again.")
                result = await self.win.client.sessions.branch_session(selected_message.message_id)
                content = await self.message_draft(result.session.session_id, selected_message)
                if self.inputs.drafts.content_for(result.session.session_id).is_empty:
                    self.inputs.remember_input_draft(result.session.session_id, content)
            if revision == session_state.revision:
                menu = self.win.active_navigation_menu()
                if menu is not None:
                    menu.dismiss(None)
                await self.sessions.open_session(result.session.session_id)
        except Exception as exc:  # noqa: BLE001 - branch validation is user-visible.
            self.win.notify_error("Could not finish copying the conversation", exc)
            return
        finally:
            if session_state.forking_revision == revision:
                session_state.forking_revision = None
                if session_state.revision == revision:
                    self.sessions.restore_projection_activity(session_state.projection)
        if (
            content is not None
            and self.win.owns_session_surface(result.session.session_id)
            and self.win.app.query_one(Composer).draft_content.is_empty
        ):
            self.inputs.edit_draft(content)


def _format_session_summaries(summaries: tuple[SessionSummary, ...]) -> str:
    if not summaries:
        return "No summaries for the current session."
    latest = summaries[-1]
    state = "active" if latest.active else "inactive"
    return (
        f"Latest session summary\n\n"
        f"{latest.compaction_id} [{state}]\n"
        f"Created: {latest.created_at.isoformat()}\n"
        f"Trigger: {latest.trigger}\n\n{latest.summary}"
    )
