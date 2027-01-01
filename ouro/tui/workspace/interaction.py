import logging
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from functools import partial

from pydantic import JsonValue
from textual.widget import Widget

from ouro.tui.runtime.models import PendingInteraction
from ouro.tui.runtime.state import LatestRunner
from ouro.tui.workspace.interactions import ReplyChanged
from ouro.tui.workspace.interactions.bar import InteractionBar
from ouro.tui.workspace.interactions.forms import project_question_form
from ouro.tui.workspace.interactions.questions import AskUserPanel
from ouro.tui.workspace.interactions.review import ReviewPanel, project_review
from ouro.tui.workspace.window import Window

_LOG = logging.getLogger(__name__)


@dataclass(eq=False, repr=False)
class InteractionFlow:
    win: Window
    blocks_submission: Callable[[str | None], bool]
    runner: LatestRunner[tuple[PendingInteraction, ...] | None] = field(init=False)

    def __post_init__(self) -> None:
        self.runner = LatestRunner(self.read_agent_interactions, self.apply_agent_interactions)

    async def respond(
        self,
        interaction: PendingInteraction,
        answer: JsonValue,
        *,
        for_session: bool = False,
        reason: str | None = None,
    ) -> None:
        session = self.win.state.session
        if not session.allows("respond"):
            return
        revision = session.revision
        surface = self.win.surface
        approval = interaction.kind == "approval"
        surface.composer.disabled = True
        try:
            sessions = self.win.client.sessions
            if approval:
                if not isinstance(answer, bool):
                    raise ValueError("Approval requires a yes or no decision")
                result = await sessions.resolve_approval(
                    interaction=interaction, approved=answer, for_session=for_session, reason=reason
                )
            else:
                result = await sessions.answer(interaction=interaction, answer=answer)
            if result is not None:
                await self.win.refresh_welcome_status()
            if revision == session.revision:
                self.refresh_interaction()
        except Exception as exc:  # noqa: BLE001 - application validation is user-visible.
            self.win.notify_error(
                "Could not record your approval decision"
                if approval
                else "Could not submit your response",
                exc,
            )
            state = self.win.state.interaction
            if state.pending == interaction:
                if approval:
                    surface.interaction_bar.resume()
                elif state.panel == "review":
                    surface.review.resume()
                else:
                    surface.questions.resume()
        finally:
            if revision == session.revision:
                self.sync_input_state(self.win.state.interaction.pending, focus=True)

    def on_interaction_bar_decision(self, message: InteractionBar.Decision) -> None:
        if message.interaction != self.win.state.interaction.pending:
            return
        self.win.start(
            partial(
                self.respond,
                message.interaction,
                message.approved,
                for_session=message.for_session,
                reason=message.reason,
            ),
            group="interaction",
        )

    def submit_answer(self, message: AskUserPanel.Completed | ReviewPanel.Completed) -> None:
        if message.interaction and message.interaction == self.win.state.interaction.pending:
            self.win.start(
                partial(self.respond, message.interaction, message.answer), group="interaction"
            )

    def request_reply(self, message: ReplyChanged) -> None:
        state = self.win.state.interaction
        if state.pending is None or message.interaction != state.pending:
            return
        if state.reply and message.reply is None:
            self.win.surface.composer.clear()
        state.reply = message.reply
        self.win.sync_composer_placeholder()
        self.sync_input_state(self.win.state.interaction.pending, focus=True)

    def refresh_interaction(
        self,
        *,
        refresh_agents: bool = False,
    ) -> PendingInteraction | None:
        if not self.win.surface_available():
            return None
        if not self.win.state.session.allows("respond"):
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
        agent_interactions = self.win.state.interaction.agents
        interaction = primary or (agent_interactions[0] if agent_interactions else None)
        if interaction != self.win.state.interaction.pending:
            self.win.state.interaction.pending = interaction
            self.sync_interaction(interaction)
        else:
            if interaction is not None and interaction.kind == "approval":
                self.win.surface.interaction_bar.update_pending_count(
                    self.pending_approval_count(interaction)
                )
            self.sync_input_state(interaction)
        return interaction

    def request_agent_interactions(self) -> None:
        if not self.win.state.closing and self.win.state.session.allows("respond"):
            self.runner.request()

    async def read_agent_interactions(self) -> tuple[PendingInteraction, ...] | None:
        projection = self.win.state.session.projection
        revision = self.win.state.session.revision
        try:
            interactions = await self.win.client.sessions.agent_interactions()
        except Exception:
            _LOG.exception("Could not refresh agent interactions")
            return None
        if (
            self.win.state.closing
            or not self.win.state.session.allows("respond")
            or projection is not self.win.state.session.projection
            or revision != self.win.state.session.revision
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
        self.refresh_interaction()

    def pending_approval_count(self, interaction: PendingInteraction) -> int:
        projection = self.win.state.session.projection
        pending = (
            self.win.state.interaction.agents
            if interaction.is_subagent
            else projection.pending_interactions
            if projection
            else ()
        )
        return sum(
            item.kind == "approval"
            and item.session_id == interaction.session_id
            and item.run_id == interaction.run_id
            and item.batch_id == interaction.batch_id
            for item in pending
        )

    def sync_interaction(self, interaction: PendingInteraction | None) -> None:
        if not self.win.surface_available():
            return
        with self.win.app.batch_update():
            interaction_bar = self.win.surface.interaction_bar
            ask_user = self.win.surface.questions
            review_panel = self.win.surface.review
            state = self.win.state.interaction
            if interaction is None and state.panel is not None:
                self.win.conversation.preserve_interaction_tail()
            state.panel = "approval" if interaction else None
            state.reply = None
            pending_count = 1
            if interaction is not None and interaction.kind == "approval":
                pending_count = self.pending_approval_count(interaction)
            interaction_bar.show_interaction(interaction, pending_count=pending_count)
            if interaction is not None and interaction.kind == "question":
                review_request = project_review(interaction)
                state.panel = "review" if review_request is not None else "question"
                if review_request is not None:
                    ask_user.hide_panel()
                    review_panel.show_request(review_request, interaction)
                else:
                    review_panel.hide_panel()
                    ask_user.show_request(
                        project_question_form(interaction.tool_name, interaction.request),
                        interaction,
                    )
            else:
                ask_user.hide_panel()
                review_panel.hide_panel()
            if state.panel in {"approval", "question"}:
                self.win.close_attachment_menu()
            self.win.surface.sync_reply()
            self.win.sync_composer_placeholder()
            self.sync_input_state(interaction, focus=True)

    def sync_input_state(
        self, interaction: PendingInteraction | None, *, focus: bool = False
    ) -> None:
        """Update input availability; transfer focus only for an explicit transition."""

        if not self.win.surface_available():
            return
        composer = self.win.surface.composer
        session_id = self.win.state.session.session_id
        editable = self.win.state.session.allows("submit") and interaction is None
        selecting_edit = session_id is not None and self.win.state.interaction.editing == session_id
        compacting = self.win.activity_override == "compacting"
        composer.submission_pending = (
            compacting
            or not self.win.state.session.allows("submit")
            or selecting_edit
            or self.blocks_submission(session_id)
        )
        composer.attachments_enabled = editable and not composer.submission_pending
        if not composer.attachments_enabled:
            self.win.close_attachment_menu()
        target: Widget = composer
        disabled = False
        if interaction is not None and interaction.kind == "approval":
            bar = self.win.surface.interaction_bar
            disabled = bar.disabled
            target = composer if bar.editing_reason else bar
        elif interaction is not None and interaction.kind == "question":
            state = self.win.state.interaction
            if state.panel == "review":
                disabled = state.reply is None
                if disabled:
                    target = self.win.surface.review
            else:
                questions = self.win.surface.questions
                disabled = questions.disabled
                target = composer if questions.awaiting_freeform else questions
        composer.disabled = disabled or compacting
        if focus and self.win.app.app_focus and not compacting:
            target.focus()
