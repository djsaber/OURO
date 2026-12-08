from __future__ import annotations

from ouro.core.messages import MessageRecord
from ouro.core.session_queries import (
    UNREADABLE_SESSION_HEALTHS,
    PendingInteraction,
    SessionCatalogStatus,
    SessionHealth,
    SessionIndexEntry,
)
from ouro.core.state import ACTIVE_RUN_STATUSES, RunRecord, SessionRecord


def catalog_entry_from_session(
    session: SessionRecord,
    *,
    latest_run: RunRecord | None = None,
    latest_message: MessageRecord | None = None,
    health: SessionHealth = "ok",
    error_detail: str | None = None,
) -> SessionIndexEntry:
    status = _catalog_status(session, latest_run)
    history_readable = health not in UNREADABLE_SESSION_HEALTHS
    pending_interaction: PendingInteraction | None = None
    if session.status == "waiting_approval":
        pending_interaction = "approval"
    elif session.status == "waiting_user":
        pending_interaction = "user"
    return SessionIndexEntry(
        session_id=session.session_id,
        namespace=session.namespace,
        session_kind=session.session_kind,
        root_session_id=session.root_session_id or session.session_id,
        parent_session_id=session.parent_session_id,
        context_source_session_id=session.context_source_session_id,
        title=session.title,
        title_source=session.title_source,
        created_at=session.created_at,
        updated_at=session.updated_at,
        last_activity_at=session.last_activity_at,
        status=status,
        active_run_id=(_active_run_id(latest_run) or session.active_run_id)
        if history_readable
        else None,
        pending_interaction=pending_interaction,
        current_model=session.current_model,
        approval_mode=session.approval_mode,
        interaction_mode=session.interaction_mode,
        workspace=session.workspace,
        archived=session.archived,
        pinned=session.pinned,
        tags=list(session.tags),
        message_count=session.message_count,
        run_count=session.run_count if history_readable else 0,
        resource_count=session.resource_count if history_readable else 0,
        last_message_preview=message_preview(latest_message),
        health="recoverable" if status == "recoverable" and health == "ok" else health,
        error_detail=error_detail,
    )


def sort_catalog_entries(entries: list[SessionIndexEntry]) -> list[SessionIndexEntry]:
    return sorted(
        entries,
        key=lambda entry: (entry.last_activity_at, entry.session_id),
        reverse=True,
    )


def _catalog_status(
    session: SessionRecord,
    latest_run: RunRecord | None,
) -> SessionCatalogStatus:
    if latest_run is not None:
        if latest_run.status in {"queued", "running", "waiting_child"}:
            return "active"
        if latest_run.status == "waiting_approval":
            return "waiting_approval"
        if latest_run.status == "waiting_user":
            return "waiting_user"
        if latest_run.status == "recoverable":
            return "recoverable"
        if latest_run.status == "paused":
            return "paused"
        if latest_run.status == "failed" and latest_run.kind == "agent":
            return "failed"
        return "completed"
    if session.status == "failed":
        return "failed"
    if session.message_count > 0:
        return "completed"
    return "idle"


def _active_run_id(latest_run: RunRecord | None) -> str | None:
    if latest_run is not None and latest_run.status in ACTIVE_RUN_STATUSES:
        return latest_run.run_id
    return None


def message_preview(message: MessageRecord | None, *, limit: int = 160) -> str:
    if message is None or message.role not in {"user", "assistant"}:
        return ""
    text = " ".join(message.text_content.split())
    return text if len(text) <= limit else f"{text[: limit - 1].rstrip()}…"
