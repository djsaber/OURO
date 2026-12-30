import asyncio
import logging
from collections.abc import Awaitable, Callable, Coroutine
from contextlib import ExitStack
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path

from textual import events
from textual.worker import Worker

from ouro.kernel.cancellation import run_blocking
from ouro.kernel.errors import ConfigError, OuroError
from ouro.kernel.session import INPUT_REFERENCE_LIMIT, SessionInputMode
from ouro.kernel.values import new_id
from ouro.serialization.input import InputContent
from ouro.tui.runtime.client import HostClient, NoInputModels
from ouro.tui.runtime.session_gateway import InputDeliveryUnknown
from ouro.tui.terminal.presentation import ContextElement
from ouro.tui.ui.widgets import ActivityIndicator, StatusLine
from ouro.tui.workspace.composer.attachment_paths import (
    PASTED_TEXT_ATTACHMENT_THRESHOLD,
    pasted_files,
    pasted_text_file,
)
from ouro.tui.workspace.composer.draft_persistence import InputDraftPersistence
from ouro.tui.workspace.composer.drafts import (
    MessageEditContext,
    TuiInputDrafts,
    TuiInputDraftStore,
    TuiPendingInput,
)
from ouro.tui.workspace.composer.input import Composer
from ouro.tui.workspace.composer.queue import QueuedInputPanel
from ouro.tui.workspace.conversation.view import ConversationView
from ouro.tui.workspace.interaction import InteractionFlow
from ouro.tui.workspace.interactions.bar import InteractionBar
from ouro.tui.workspace.interactions.plan import PlanConfirmationPanel
from ouro.tui.workspace.interactions.questions import AskUserPanel
from ouro.tui.workspace.window import Window

_INPUT_DRAFT_MEMORY_OPTIONS: dict[str, bool] = {"enable": True, "disable": False}
_LOG = logging.getLogger(__name__)


async def recover_input_drafts(
    host: HostClient, drafts: TuiInputDrafts
) -> tuple[TuiInputDrafts, str | None]:
    resume = None
    for pending in drafts.pending:
        accepted = await host.sessions.input_accepted(pending.session_id, pending.input_id)
        if accepted:
            if pending.origin_session_id is None:
                resume = pending.session_id
            drafts = drafts.accept_submission(pending, following_draft=drafts.welcome)
        else:
            drafts = drafts.restore_input(pending.origin_session_id, pending)
    return drafts, resume


async def release_unused_draft_resources(
    host: HostClient, drafts: TuiInputDrafts, *, remember: bool
) -> TuiInputDrafts:
    identity = drafts.welcome_resource_id
    if identity is None:
        return drafts
    pending = tuple(item for item in drafts.pending if remember and item.session_id == identity)
    retained = list(drafts.welcome.resource_refs) if remember else []
    for item in pending:
        retained.extend(item.resource_refs)
    retain = tuple(dict.fromkeys(retained))
    await host.sessions.release_input_resources(identity, retain)
    if retain or pending:
        return drafts
    return drafts.model_copy(update={"welcome_resource_id": None})


@dataclass(eq=False, repr=False)
class InputFlow:
    win: Window
    interactions: InteractionFlow
    add_provider: Callable[[], Awaitable[None]]
    observe_accepted: Callable[[str, int, int], Coroutine[None, None, None]]
    store: TuiInputDraftStore
    error: str | None = field(init=False, default=None)
    error_notified: bool = field(init=False, default=False)
    drafts: TuiInputDrafts = field(init=False)
    persistence: InputDraftPersistence = field(init=False)

    def __post_init__(self) -> None:
        try:
            self.drafts = (
                self.store.load()
                if self.win.state.display.preferences.input_draft_memory_enabled
                else TuiInputDrafts()
            )
        except OuroError:
            self.drafts = TuiInputDrafts()
            self.error = (
                f"Could not load saved drafts from {self.store.path}. "
                "Draft changes will not be saved to disk."
            )
        self.persistence = InputDraftPersistence(
            self.store,
            snapshot=lambda: (
                self.drafts
                if self.win.state.display.preferences.input_draft_memory_enabled
                else TuiInputDrafts()
            ),
            on_error=self.report_input_draft_error,
        )

    def edit_command(self, value: str, *, draft: str = "") -> None:
        self.win.close_attachment_menu()
        composer = self.win.app.query_one(Composer)
        composer.load_command(value, draft=draft)
        composer.focus()

    def edit_draft(self, content: InputContent) -> None:
        self.win.close_attachment_menu()
        composer = self.win.app.query_one(Composer)
        composer.load_input(
            content,
            context_element=self.drafts.context_for(self.win.client.selection.session_id),
        )
        composer.focus()

    async def restore_input_draft(self, session_id: str | None, *, retain: bool = False) -> None:
        self.win.close_attachment_menu()
        self.win.app.query_one(Composer).bind_history(session_id)
        command = (
            self.win.state.interaction.interrupted_commands.pop(session_id, None)
            if session_id
            else None
        )
        retain = retain or command is not None
        draft = (
            self.drafts.content_for(session_id)
            if self.win.state.display.preferences.input_draft_memory_enabled or retain
            else InputContent()
        )
        if not self.win.state.display.preferences.input_draft_memory_enabled and not retain:
            if session_id is None:
                self.remember_input_draft(None, InputContent())
            else:
                self.set_input_drafts(
                    self.drafts.remember_composer(session_id, InputContent(), None)
                )
        context = self.drafts.context_for(session_id)
        composer = self.win.app.query_one(Composer)

        def display(content: InputContent) -> None:
            composer.load_input(content, context_element=context)
            if command is not None:
                composer.load_command(command, draft=content.text)

        display(draft)
        if all(ref.package is not None for ref in draft.skills):
            return
        revision = self.win.client.selection.revision
        try:
            bound, problems = await self.win.client.config.resolve_draft_skills(draft)
        except Exception as exc:  # noqa: BLE001 - preserve the draft if discovery fails.
            bound, problems = draft, [str(exc)]
        if (
            revision != self.win.client.selection.revision
            or composer.draft_content != draft
            or composer.attachment_menu_open
        ):
            return
        if bound != draft:
            self.remember_composer(session_id, bound, context)
            display(bound)
        if problems:
            self.win.app.notify(
                "\n".join(problems), title="Skill references", severity="warning", markup=False
            )

    def remember_composer(
        self, session_id: str | None, content: InputContent, context: ContextElement | None
    ) -> None:
        if session_id is None:
            self.remember_input_draft(None, content)
        else:
            self.set_input_drafts(self.drafts.remember_composer(session_id, content, context))

    def remember_input_draft(self, session_id: str | None, content: InputContent) -> None:
        drafts = self.drafts.remember(session_id, content)
        if session_id is None and self.win.client.selection.session_id is None:
            drafts = drafts.model_copy(
                update={"welcome_workspace": self.win.client.selection.workspace}
            )
        self.set_input_drafts(drafts)

    def remember_draft_configuration(self) -> None:
        if (
            self.win.client.selection.session_id is None
            and self.win.state.display.preferences.input_draft_memory_enabled
        ):
            self.set_input_drafts(
                self.drafts.model_copy(
                    update={
                        "welcome_configuration": self.win.client.draft_configuration,
                    }
                )
            )

    async def forget_input_drafts(self, session_ids: set[str]) -> None:
        if not session_ids:
            return
        for session_id in session_ids:
            self.win.state.interaction.interrupted_commands.pop(session_id, None)
        self.set_input_drafts(self.drafts.forget_sessions(session_ids))
        try:
            if self.win.state.display.preferences.input_draft_memory_enabled and self.error is None:
                await self.persistence.flush()
            else:
                await self.persistence.remove_saved_sessions(session_ids)
        except OuroError as exc:
            self.win.notify_error("Could not clear saved drafts for deleted conversations", exc)

    def set_input_drafts(
        self,
        drafts: TuiInputDrafts,
        *,
        force_persist: bool = False,
    ) -> None:
        if drafts == self.drafts and not force_persist:
            return
        self.drafts = drafts
        if self.error is not None:
            return
        if not self.win.state.display.preferences.input_draft_memory_enabled and not force_persist:
            return
        self.persistence.changed()

    def report_input_draft_error(self, exc: OuroError) -> None:
        _LOG.warning("Could not persist TUI input drafts: %s", exc)
        if not self.error_notified and not self.win.state.closing:
            self.error_notified = True
            self.win.app.notify("Could not save your draft to disk.", severity="warning")

    async def flush_input_drafts(self) -> None:
        if (
            not self.win.state.display.preferences.input_draft_memory_enabled
            or self.error is not None
        ):
            return
        await self.persistence.flush()

    async def close(self) -> None:
        await self.persistence.wait()
        if not self.win.client.started:
            return
        try:
            drafts = await release_unused_draft_resources(
                self.win.client,
                self.drafts,
                remember=self.win.state.display.preferences.input_draft_memory_enabled,
            )
            self.set_input_drafts(drafts)
            await self.flush_input_drafts()
        except (OuroError, OSError) as exc:
            _LOG.warning("Could not release unused draft resources: %s", exc)

    async def set_input_draft_memory(self, value: str) -> bool:
        display = self.win.state.display
        enabled = _INPUT_DRAFT_MEMORY_OPTIONS.get(value)
        if enabled is None:
            return False
        try:
            if not await display.update_preferences(input_draft_memory_enabled=enabled):
                return True
        except OuroError as exc:
            _LOG.warning("Could not persist TUI input draft preference: %s", exc)
            self.win.notify_error("Could not save draft preferences", exc, severity="warning")
            return False
        drafts = TuiInputDrafts(
            welcome_resource_id=self.drafts.welcome_resource_id,
            welcome_workspace=self.drafts.welcome_workspace,
            pending=self.drafts.pending,
            sessions=tuple(
                draft
                for draft in self.drafts.sessions
                if draft.session_id == self.win.client.selection.session_id
                and not self.win.state.session.read_only
            ),
        )
        if not self.win.state.session.read_only and self.win.app.query(Composer):
            drafts = drafts.remember(
                self.win.client.selection.session_id, self.win.app.query_one(Composer).draft_content
            )
        self.set_input_drafts(drafts, force_persist=True)
        self.remember_draft_configuration()
        return True

    def on_composer_submitted(self, message: Composer.Submitted) -> None:
        self.win.close_attachment_menu()
        if self.win.state.session.read_only:
            self.win.app.notify(
                "To send a message, return to the conversation that started this subagent.",
                severity="warning",
            )
            return
        interaction = self.win.state.interaction.pending
        if interaction is not None and interaction.kind == "approval":
            self.win.app.query_one(InteractionBar).focus()
            return
        if interaction is not None and interaction.kind == "question":
            self.answer_question(message.content.text)
            return
        context = message.context_element
        self.submit_run(
            message.content,
            message.mode,
            context=context if isinstance(context, MessageEditContext) else None,
        )

    def answer_question(self, text: str) -> bool:
        plan = self.win.app.query_one(PlanConfirmationPanel)
        if plan.display and plan.awaiting_feedback:
            plan.accept_feedback(text)
            return True
        question = self.win.app.query_one(AskUserPanel)
        if question.display and question.awaiting_freeform:
            question.accept_freeform(text)
            return True
        return False

    async def prompt_provider_setup(self) -> None:
        await self.add_provider()
        models = await self.win.refresh_models()
        if models and not self.win.state.status.model:
            self.win.app.notify("Select a model with /model before sending your draft")

    def submit_run(
        self,
        content: InputContent,
        queue_mode: SessionInputMode,
        *,
        context: MessageEditContext | None = None,
    ) -> None:
        if self.win.state.session.read_only:
            return
        origin = self.win.client.selection.session_id
        if context is not None and context.previous_draft.session_id != origin:
            self.win.app.notify(
                "Conversation history changed. Select the message again.", severity="warning"
            )
            return
        drafts, pending = self.drafts.begin_submission(
            content,
            session_id=origin,
            workspace=self.win.client.selection.workspace,
            context=context,
        )
        self.set_input_drafts(drafts)
        if pending.edit is not None:
            self.edit_draft(drafts.content_for(origin))
        self.interactions.sync_input_state(self.win.state.interaction.pending)
        self.win.start(
            partial(self.run_prompt, pending, queue_mode, self.win.client.selection.revision),
            group="run",
        )

    async def run_prompt(
        self, pending: TuiPendingInput, queue_mode: SessionInputMode, revision: int
    ) -> None:
        # Commands serialize changes of model or destination. Waiting for the Run must
        # leave this lock free so the user can queue or steer another input.
        session_state = self.win.state.session
        selection = self.win.client.selection
        with self.win.app.query_one(ActivityIndicator).pending_operation():
            async with self.win.state.interaction.submission_lock:
                if not self.drafts.has_pending(pending.input_id):
                    return
                if revision != selection.revision or session_state.read_only:
                    await self.restore_unsent_input(pending, pending.origin_session_id)
                    self.win.app.notify(
                        "The conversation changed before sending. Your draft was restored."
                    )
                    return
                view_revision = session_state.revision
                welcome_on_failure = self.win.app.query_one(ConversationView).showing_welcome
                self.win.set_welcome_mode(False)
                if not self.win.has_active_run():
                    self.win.app.query_one(StatusLine).indicator.set_activity("queued")
        accepted = False

        def input_accepted() -> None:
            nonlocal accepted
            accepted = True
            following_draft = None
            if (
                pending.origin_session_id is None
                and revision == selection.revision
                and view_revision == session_state.revision
                and not self.win.state.closing
            ):
                following_draft = self.win.app.query_one(Composer).draft_content
            self.set_input_drafts(
                self.drafts.accept_submission(pending, following_draft=following_draft)
            )
            self.interactions.sync_input_state(self.win.state.interaction.pending)
            if revision == selection.revision:
                _worker: Worker[None] = self.win.app.run_worker(
                    partial(
                        self.observe_accepted,
                        pending.session_id,
                        revision,
                        view_revision,
                    ),
                    group="input-observation",
                )

        try:
            await self.flush_input_drafts()
            if revision != selection.revision:
                raise ConfigError(
                    "The conversation changed before sending. Your message is still a draft."
                )
            result = await self.win.client.submit(
                pending.text,
                queue_mode=queue_mode,
                on_input_accepted=input_accepted,
                skill_invocations=pending.skills,
                attachments=pending.attachments,
                session_refs=pending.sessions,
                input_id=pending.input_id,
                edit=pending.edit,
                new_session_id=pending.session_id if pending.origin_session_id is None else None,
            )
            await self.win.refresh_welcome_status()
            await self.sync_queued_inputs(result.run.session_id)
        except InputDeliveryUnknown as exc:
            self.win.notify_error("Delivery status unknown", exc)
        except Exception as exc:  # noqa: BLE001 - providers and tools fail across this boundary.
            session_id = pending.session_id if accepted else pending.origin_session_id
            if not accepted:
                if not self.drafts.has_pending(pending.input_id):
                    return
                await self.restore_unsent_input(pending, session_id)
            if (
                revision == selection.revision
                and view_revision == session_state.revision
                and selection.session_id == session_id
            ):
                if not accepted and welcome_on_failure:
                    self.win.set_welcome_mode(True)
                self.win.app.query_one(StatusLine).indicator.set_activity("failed")
                if isinstance(exc, NoInputModels):
                    self.win.start(
                        self.prompt_provider_setup, exclusive=True, group="provider-onboarding"
                    )
            self.win.notify_error("Error after sending" if accepted else "Message not sent", exc)

    async def restore_unsent_input(self, content: InputContent, session_id: str | None) -> bool:
        async with self.win.state.session.surface_lock:
            editable = (
                self.win.client.selection.session_id == session_id
                and not self.win.state.session.read_only
            )
            current = (
                self.win.app.query_one(Composer).draft_content
                if editable
                else self.drafts.content_for(session_id)
            )
            drafts = self.drafts.restore_input(session_id, content, current=current)
            self.set_input_drafts(drafts)
            if editable:
                self.edit_draft(drafts.content_for(session_id))
                self.interactions.sync_input_state(self.win.state.interaction.pending)
            return not current.is_empty

    async def sync_queued_inputs(self, session_id: str | None = None) -> None:
        """Serialize queue reads and publication for the surface that requested them."""

        session_state = self.win.state.session
        if not self.win.surface_available() or not self.win.app.query(QueuedInputPanel):
            return
        session_id = session_id or self.win.client.selection.session_id
        if session_id is None:
            self.win.app.query_one(QueuedInputPanel).set_inputs(())
            return
        if not self.win.owns_session_surface(session_id):
            return
        view_revision = session_state.revision
        projection = session_state.projection

        def owns_view() -> bool:
            return (
                self.win.surface_available()
                and view_revision == session_state.revision
                and projection is session_state.projection
                and self.win.owns_session_surface(session_id)
            )

        # Thread scheduling does not preserve request order. Keep the actual
        # read and publication together; snapshot replacement invalidates both.
        async with self.win.state.interaction.queue_lock:
            if not owns_view():
                return
            inputs = await self.win.client.sessions.queued_user_inputs(session_id)
            if not owns_view():
                return
            self.win.app.query_one(QueuedInputPanel).set_inputs(
                inputs,
                waiting=bool(
                    projection
                    and projection.activity.status
                    in {
                        "queued",
                        "running",
                        "waiting_user",
                        "waiting_approval",
                        "waiting_child",
                        "cancelling",
                    }
                ),
            )
            if session_state.projection is not None:
                self.win.sync_activity(session_state.projection.activity)

    async def handle_paste(self, event: events.Paste) -> bool:
        # Paste can arrive before FocusIn after a terminal confirmation dialog.
        # Restore the pre-blur target just as Textual does for keys and mouse input.
        if not event.is_forwarded:
            self.win.app.app_focus = True
        if (
            not event.is_forwarded
            and self.win.surface_available()
            and len(self.win.app.screen_stack) == 1
        ):
            composer = self.win.app.query_one(Composer)
            if (
                composer.attachments_enabled
                and not composer.disabled
                and not composer.read_only
                and not composer.import_pending
            ):
                revision = self.win.client.selection.revision
                paths = await asyncio.to_thread(pasted_files, event.text)
                if paths:
                    if not composer.consume_paste(event):
                        return True
                    if (
                        revision != self.win.client.selection.revision
                        or not self.win.surface_available()
                        or len(self.win.app.screen_stack) != 1
                        or self.win.state.session.read_only
                        or self.win.state.interaction.pending is not None
                        or composer.import_pending
                    ):
                        self.win.app.notify(
                            "The files were not attached. Drop them again in the current draft."
                        )
                        return True
                    self.win.close_attachment_menu()
                    composer.import_pending = True
                    self.win.start(
                        partial(self.attach_files, paths), exclusive=True, group="attachment-import"
                    )
                    return True
        return False

    async def reference_files(self, paths: tuple[Path, ...]) -> None:
        selection = self.win.client.selection
        composer = self.win.app.query_one(Composer)
        if self.win.app.app_focus:
            composer.focus()
        revision = selection.revision
        original_session = selection.session_id
        insert_into_original = composer.prepare_element_insertion()
        if original_session is None:
            self.set_input_drafts(
                self.drafts.model_copy(update={"welcome_workspace": selection.workspace})
            )
        composer.import_pending = True
        try:
            items = await self.win.client.config.reference_files(paths)
            if revision != selection.revision:
                content, context = insert_into_original(items)
                self.remember_composer(original_session, content, context)
                await self.flush_input_drafts()
                return
            composer.insert_attachments(items)
            self.remember_composer(
                selection.session_id,
                composer.input_content,
                composer.context_element,
            )
            await self.flush_input_drafts()
        except (OuroError, OSError, ValueError) as exc:
            self.win.notify_error("Could not finish adding file references", exc)
        finally:
            composer.import_pending = False
            if self.win.surface_available():
                self.interactions.sync_input_state(self.win.state.interaction.pending)

    async def attach_files(self, paste: str | tuple[Path, ...]) -> None:
        composer = self.win.app.query_one(Composer)
        if self.win.app.app_focus:
            composer.focus()
        revision = self.win.client.selection.revision
        original_session = self.win.client.selection.session_id
        original = composer.input_content
        selection = composer.selection
        insert_into_original = composer.prepare_element_insertion()
        composer.import_pending = True
        temporary: ExitStack | None = None
        try:
            if isinstance(paste, str):
                paths = await asyncio.to_thread(pasted_files, paste)
                if not paths and len(paste) > PASTED_TEXT_ATTACHMENT_THRESHOLD:
                    temporary = ExitStack()
                    paths = (await run_blocking(temporary.enter_context, pasted_text_file(paste)),)
                elif not paths:
                    if revision == self.win.client.selection.revision:
                        composer.insert_plain_paste(paste)
                    return
            else:
                paths = paste
            if revision != self.win.client.selection.revision:
                return
            if len(original.attachments) + len(paths) > INPUT_REFERENCE_LIMIT:
                self.win.app.notify(
                    f"A message can contain at most {INPUT_REFERENCE_LIMIT} attachments",
                    severity="warning",
                )
                return
            identity = original_session or self.drafts.welcome_resource_id or new_id("ses")
            if original_session is None:
                self.set_input_drafts(
                    self.drafts.model_copy(
                        update={
                            "welcome_resource_id": identity,
                            "welcome_workspace": self.win.client.selection.workspace,
                        }
                    )
                )
                await self.flush_input_drafts()
            imported = await self.win.client.sessions.import_attachments(
                paths,
                target_id=identity,
                welcome_draft=original_session is None,
                on_error=partial(self.win.app.notify, severity="error", markup=False),
            )
            if revision != self.win.client.selection.revision:
                content, context = insert_into_original(imported)
                self.remember_composer(original_session, content, context)
                await self.flush_input_drafts()
                return
            composer.load_input(original, context_element=composer.context_element)
            composer.selection = selection
            composer.insert_attachments(imported)
            self.remember_composer(
                original_session, composer.input_content, composer.context_element
            )
            await self.flush_input_drafts()
        except Exception as exc:  # noqa: BLE001 - keep the unsent draft on import failures.
            self.win.notify_error("Could not finish attaching files", exc)
        finally:
            try:
                if temporary is not None:
                    await run_blocking(temporary.close)
            except OSError as exc:
                self.win.notify_error("Could not remove the temporary file", exc)
            finally:
                composer.import_pending = False
                if self.win.surface_available():
                    self.interactions.sync_input_state(self.win.state.interaction.pending)
