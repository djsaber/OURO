"""TUI policies for interrupted submissions and retained welcome resources."""

from __future__ import annotations

from typing import TYPE_CHECKING

from ouro.tui.composer.drafts import TuiInputDrafts

if TYPE_CHECKING:
    from ouro.tui.controller import TuiController


async def recover_input_drafts(
    controller: TuiController, drafts: TuiInputDrafts
) -> tuple[TuiInputDrafts, str | None]:
    resume = None
    for pending in drafts.pending:
        accepted = await controller.input_accepted(pending.session_id, pending.input_id)
        if accepted:
            if pending.origin_session_id is None:
                resume = pending.session_id
            drafts = drafts.accept_submission(pending, following_draft=drafts.welcome)
        else:
            drafts = drafts.restore_input(pending.origin_session_id, pending)
    return drafts, resume


async def release_unused_draft_resources(
    controller: TuiController, drafts: TuiInputDrafts, *, remember: bool
) -> TuiInputDrafts:
    identity = drafts.welcome_resource_id
    if identity is None:
        return drafts
    pending = tuple(item for item in drafts.pending if remember and item.session_id == identity)
    retained = list(drafts.welcome.resource_refs) if remember else []
    for item in pending:
        retained.extend(item.resource_refs)
    retain = tuple(dict.fromkeys(retained))
    await controller.release_input_resources(identity, retain)
    if retain or pending:
        return drafts
    return drafts.model_copy(update={"welcome_resource_id": None})
