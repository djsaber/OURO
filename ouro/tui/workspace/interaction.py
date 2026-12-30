import logging
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from functools import partial

from pydantic import JsonValue
from textual.widget import Widget

from ouro.tui.runtime.models import PendingInteraction
from ouro.tui.runtime.state import LatestRunner
from ouro.tui.workspace.composer.input import Composer
from ouro.tui.workspace.conversation.view import ConversationView
from ouro.tui.workspace.interactions.bar import InteractionBar
from ouro.tui.workspace.interactions.forms import project_question_form
from ouro.tui.workspace.interactions.plan import PlanConfirmationPanel, project_plan_confirmation
from ouro.tui.workspace.interactions.questions import AskUserPanel
from ouro.tui.workspace.window import Window

_LOG = logging.getLogger(__name__)


@dataclass(eq=False, repr=False)
class InteractionFlow:
    win: Window
    blocks_submission: Callable[[str | None], bool]
    runner: LatestRunner[tuple[PendingInteraction, ...] | None] = field(init=False)

    def __post_init__(self) -> None:
        self.runner = LatestRunner(self.read_agent_interactions, self.apply_agent_interactions)

    async def resolve_approval(
        self,
        interaction: PendingInteraction,
        approved: bool,
    ) -> None:
        if self.win.state.session.read_only:
            return
        revision = self.win.client.selection.revision
        try:
            result = await self.win.client.sessions.resolve_approval(
                interaction=interaction,
                approved=approved,
            )
            if result is not None:
                await self.win.refresh_welcome_status()
            if revision == self.win.client.selection.revision:
                self.refresh_interaction()
        except Exception as exc:  # noqa: BLE001 - application validation is user-visible.
            self.win.notify_error("Could not record your approval decision", exc)
            if self.win.state.interaction.pending == interaction:
                self.win.app.query_one(InteractionBar).resume()

    async def answer_input(self, interaction: PendingInteraction, answer: JsonValue) -> None:
        if self.win.state.session.read_only:
            return
        revision = self.win.client.selection.revision
        self.win.app.query_one(Composer).disabled = True
        try:
            result = await self.win.client.sessions.answer(interaction=interaction, answer=answer)
            if result is not None:
                await self.win.refresh_welcome_status()
            if revision == self.win.client.selection.revision:
                self.refresh_interaction()
        except Exception as exc:  # noqa: BLE001 - application validation is user-visible.
            self.win.notify_error("Could not submit your response", exc)
            if self.win.state.interaction.pending != interaction:
                return
            plan_panel = self.win.app.query_one(PlanConfirmationPanel)
            if plan_panel.display:
                plan_panel.resume()
            else:
                self.win.app.query_one(AskUserPanel).resume()
        finally:
            if revision == self.win.client.selection.revision:
                self.sync_input_state(self.win.state.interaction.pending, focus=True)

    def on_interaction_bar_decision(self, message: InteractionBar.Decision) -> None:
        if self.win.state.session.read_only:
            return
        self.win.start(
            partial(self.resolve_approval, message.interaction, message.approved),
            group="interaction",
        )

    def on_ask_user_panel_completed(self, message: AskUserPanel.Completed) -> None:
        if (
            message.interaction is not None
            and message.interaction == self.win.state.interaction.pending
        ):
            self.win.start(
                partial(self.answer_input, message.interaction, message.answer), group="interaction"
            )

    def on_ask_user_panel_freeform_requested(
        self,
        _message: AskUserPanel.FreeformRequested,
    ) -> None:
        self.win.sync_composer_placeholder()
        self.sync_input_state(self.win.state.interaction.pending, focus=True)

    def on_plan_confirmation_panel_completed(
        self,
        message: PlanConfirmationPanel.Completed,
    ) -> None:
        if (
            message.interaction is not None
            and message.interaction == self.win.state.interaction.pending
        ):
            self.win.start(
                partial(self.answer_input, message.interaction, message.answer), group="interaction"
            )

    def on_plan_confirmation_panel_feedback_requested(
        self,
        _message: PlanConfirmationPanel.FeedbackRequested,
    ) -> None:
        self.win.sync_composer_placeholder()
        self.sync_input_state(self.win.state.interaction.pending, focus=True)

    def refresh_interaction(
        self,
        *,
        refresh_agents: bool = False,
    ) -> PendingInteraction | None:
        if self.win.state.closing or not self.win.app.query(Composer):
            return None
        if self.win.state.session.read_only:
            if self.win.state.interaction.pending is not None:
                self.win.state.interaction.pending = None
                self.sync_interaction(None)
            else:
                self.sync_input_state(None)
            return None
        projection = self.win.state.session.projection
        primary = projection.pending_interaction if projection else None
        if refresh_agents:
            self.request_agent_interactions()
        agent_interactions = (
            self.win.state.interaction.agents
            if self.win.state.interaction.projection is projection
            else ()
        )
        interaction = primary or (agent_interactions[0] if agent_interactions else None)
        if interaction != self.win.state.interaction.pending:
            self.win.state.interaction.pending = interaction
            self.sync_interaction(interaction)
        else:
            if interaction is not None and interaction.kind == "approval":
                self.win.app.query_one(InteractionBar).update_pending_count(
                    self.pending_approval_count(interaction)
                )
            self.sync_input_state(interaction)
        return interaction

    def request_agent_interactions(self) -> None:
        if not self.win.state.closing and not self.win.state.session.read_only:
            self.runner.request()

    async def read_agent_interactions(self) -> tuple[PendingInteraction, ...] | None:
        projection = self.win.state.session.projection
        revision = self.win.client.selection.revision
        try:
            interactions = await self.win.client.sessions.agent_interactions()
        except Exception:
            _LOG.exception("Could not refresh agent interactions")
            return None
        if (
            self.win.state.closing
            or self.win.state.session.read_only
            or projection is not self.win.state.session.projection
            or revision != self.win.client.selection.revision
        ):
            return None
        return interactions

    def apply_agent_interactions(self, interactions: tuple[PendingInteraction, ...] | None) -> None:
        if interactions is None:
            return
        self.win.state.interaction.agents = tuple(
            replace(item, agent_name=node.agent_name)
            if item.delegation_id and (node := self.win.state.session.nodes.get(item.delegation_id))
            else item
            for item in interactions
        )
        self.win.state.interaction.projection = self.win.state.session.projection
        self.refresh_interaction()

    def pending_approval_count(self, interaction: PendingInteraction) -> int:
        projection = self.win.state.session.projection
        if projection is None:
            return 1
        pending = tuple(item for item in projection.pending_interactions if item.kind == "approval")
        return len(pending) if interaction in pending else 1

    def sync_interaction(self, interaction: PendingInteraction | None) -> None:
        if self.win.state.closing or not self.win.app.query(InteractionBar):
            return
        with self.win.app.batch_update():
            interaction_bar = self.win.app.query_one(InteractionBar)
            ask_user = self.win.app.query_one(AskUserPanel)
            plan_panel = self.win.app.query_one(PlanConfirmationPanel)
            if interaction is None and (
                interaction_bar.display or ask_user.display or plan_panel.display
            ):
                self.win.app.query_one(ConversationView).preserve_interaction_tail()
            if interaction is not None and interaction.kind == "question":
                interaction_bar.show_interaction(None)
                plan_request = project_plan_confirmation(interaction)
                if plan_request is not None:
                    ask_user.hide_panel()
                    plan_panel.show_request(plan_request, interaction)
                else:
                    plan_panel.hide_panel()
                    ask_user.show_request(
                        project_question_form(interaction.tool_name, interaction.request),
                        interaction,
                    )
                self.win.sync_composer_placeholder()
                self.sync_input_state(interaction, focus=True)
                return
            ask_user.hide_panel()
            plan_panel.hide_panel()
            interaction_bar.show_interaction(
                interaction,
                pending_count=(
                    self.pending_approval_count(interaction)
                    if interaction is not None and interaction.kind == "approval"
                    else 1
                ),
            )
            self.win.sync_composer_placeholder()
            self.sync_input_state(interaction, focus=True)

    def sync_input_state(
        self, interaction: PendingInteraction | None, *, focus: bool = False
    ) -> None:
        """Update input availability; transfer focus only for an explicit transition."""

        if self.win.state.closing or not self.win.app.query(Composer):
            return
        composer = self.win.app.query_one(Composer)
        session_id = self.win.client.selection.session_id
        editable = not self.win.state.session.read_only and interaction is None
        selecting_edit = session_id is not None and self.win.state.interaction.editing == session_id
        composer.submission_pending = selecting_edit or self.blocks_submission(session_id)
        composer.attachments_enabled = editable and not composer.submission_pending
        if not composer.attachments_enabled:
            self.win.close_attachment_menu()
        if self.win.state.session.read_only:
            composer.disabled = True
            return
        target: Widget = composer
        disabled = False
        if interaction is not None and interaction.kind == "approval":
            disabled = True
            target = self.win.app.query_one(InteractionBar)
        elif interaction is not None and interaction.kind == "question":
            plan_panel = self.win.app.query_one(PlanConfirmationPanel)
            ask_user = self.win.app.query_one(AskUserPanel)
            if plan_panel.display:
                disabled = not plan_panel.awaiting_feedback
                target = composer if plan_panel.awaiting_feedback else plan_panel
            elif ask_user.display:
                disabled = not ask_user.awaiting_freeform
                target = composer if ask_user.awaiting_freeform else ask_user
        composer.disabled = disabled
        if focus and self.win.app.app_focus:
            target.focus()
