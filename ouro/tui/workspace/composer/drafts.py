"""Durable input drafts owned exclusively by the TUI."""

import json
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import Field, ValidationError, field_validator

from ouro.kernel.errors import ConfigError, MissingRecordError
from ouro.kernel.values import new_id
from ouro.local.home import resolve_home
from ouro.local.io import read_text_atomic, write_json_atomic, write_model_atomic
from ouro.serialization import OuroModel
from ouro.serialization.input import InputContent, UserMessageEdit
from ouro.tui.runtime.models import TuiDraftConfiguration
from ouro.tui.terminal.presentation import ContextElement

MAX_SESSION_DRAFTS = 20


def _authored(content: InputContent) -> dict[str, Any]:
    return content.model_dump(include=set(InputContent.model_fields))


class TuiEditDraft(InputContent):
    target: UserMessageEdit


class TuiSessionDraft(InputContent):
    session_id: str
    edit: TuiEditDraft | None = None

    def with_edit(self, target: UserMessageEdit, content: InputContent) -> TuiSessionDraft:
        edit = TuiEditDraft(target=target, **_authored(content))
        return self.model_copy(update={"edit": edit})

    @field_validator("session_id")
    @classmethod
    def validate_session_id(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("session_id must not be empty")
        return value


@dataclass(frozen=True, kw_only=True, slots=True)
class MessageEditContext(ContextElement):
    target: UserMessageEdit
    previous_draft: TuiSessionDraft


class TuiPendingInput(InputContent):
    """A submission retained until its durable acceptance can be established."""

    input_id: str = Field(min_length=1)
    session_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
    origin_session_id: str | None = None
    edit: UserMessageEdit | None = None


class TuiInputDrafts(OuroModel):
    """Welcome draft plus an MRU window of Session-owned drafts."""

    welcome: InputContent = Field(default_factory=InputContent)
    sessions: tuple[TuiSessionDraft, ...] = ()
    welcome_resource_id: str | None = Field(default=None, pattern=r"^ses_[0-9a-f]{32}$")
    welcome_workspace: str | None = None
    welcome_configuration: TuiDraftConfiguration | None = None
    pending: tuple[TuiPendingInput, ...] = ()

    @field_validator("sessions")
    @classmethod
    def validate_sessions(
        cls,
        value: tuple[TuiSessionDraft, ...],
    ) -> tuple[TuiSessionDraft, ...]:
        if len(value) > MAX_SESSION_DRAFTS:
            raise ValueError(f"sessions must contain at most {MAX_SESSION_DRAFTS} entries")
        session_ids = tuple(draft.session_id for draft in value)
        if len(set(session_ids)) != len(session_ids):
            raise ValueError("sessions must contain unique session IDs")
        if any(not (draft.text or draft.elements or draft.edit) for draft in value):
            raise ValueError("session drafts must not be empty")
        return value

    def draft_for(self, session_id: str | None) -> str:
        return self.content_for(session_id).text

    def resources_for(self, session_id: str | None) -> tuple[str, ...]:
        return self.content_for(session_id).resource_refs

    def content_for(self, session_id: str | None) -> InputContent:
        if session_id is None:
            return self.welcome
        draft = self._session_draft(session_id)
        if draft is None:
            return InputContent()
        content = draft.edit or draft
        return InputContent(**_authored(content))

    def _session_draft(self, session_id: str | None) -> TuiSessionDraft | None:
        return next((draft for draft in self.sessions if draft.session_id == session_id), None)

    def context_for(self, session_id: str | None) -> MessageEditContext | None:
        draft = self._session_draft(session_id)
        if draft is None or draft.edit is None:
            return None
        return MessageEditContext(
            label="Edit Message",
            preview="",
            target=draft.edit.target,
            previous_draft=draft.model_copy(update={"edit": None}),
        )

    def remember_composer(
        self, session_id: str, content: InputContent, context: ContextElement | None
    ) -> TuiInputDrafts:
        """Store the visible content and its destination as a single session draft."""
        if isinstance(context, MessageEditContext):
            draft = context.previous_draft.with_edit(context.target, content)
        else:
            draft = TuiSessionDraft(session_id=session_id, **_authored(content))
        return self._save_session(draft)

    def edit_message(
        self, session_id: str, target: UserMessageEdit, content: InputContent
    ) -> TuiInputDrafts:
        draft = self._session_draft(session_id) or TuiSessionDraft(session_id=session_id)
        return self._save_session(draft.with_edit(target, content))

    def finish_edit(self, session_id: str) -> TuiInputDrafts:
        draft = self._session_draft(session_id)
        return self._save_session(draft.model_copy(update={"edit": None})) if draft else self

    def remember(self, session_id: str | None, content: InputContent | str) -> TuiInputDrafts:
        """Store plain text or structured input, keeping any active edit target."""
        if isinstance(content, str):
            content = InputContent(text=content)
        if content == self.content_for(session_id):
            return self
        if session_id is None:
            return self.model_copy(update={"welcome": content})
        draft = self._session_draft(session_id)
        if draft is not None and draft.edit is not None:
            return self._save_session(draft.with_edit(draft.edit.target, content))
        return self.remember_composer(session_id, content, None)

    def _save_session(self, draft: TuiSessionDraft) -> TuiInputDrafts:
        remaining = tuple(item for item in self.sessions if item.session_id != draft.session_id)
        sessions = (
            (draft, *remaining)[:MAX_SESSION_DRAFTS]
            if draft.text or draft.elements or draft.edit
            else remaining
        )
        return self.model_copy(update={"sessions": sessions})

    def forget_sessions(self, session_ids: Iterable[str]) -> TuiInputDrafts:
        forgotten = frozenset(session_ids)
        if not forgotten:
            return self
        sessions = tuple(draft for draft in self.sessions if draft.session_id not in forgotten)
        pending = tuple(item for item in self.pending if item.session_id not in forgotten)
        updates: dict[str, object] = {"sessions": sessions, "pending": pending}
        if self.welcome_resource_id in forgotten:
            updates.update(welcome=InputContent(), welcome_resource_id=None)
        return self.model_copy(update=updates)

    def begin_submission(
        self,
        content: InputContent,
        *,
        session_id: str | None,
        workspace: str | None,
        context: MessageEditContext | None = None,
    ) -> tuple[TuiInputDrafts, TuiPendingInput]:
        identity = session_id or self.welcome_resource_id or new_id("ses")
        pending = TuiPendingInput(
            input_id=new_id("queued"),
            session_id=identity,
            origin_session_id=session_id,
            edit=context.target if context else None,
            **_authored(content),
        )
        if session_id is None:
            drafts = self.model_copy(
                update={
                    "welcome": InputContent(),
                    "welcome_resource_id": identity,
                    "welcome_workspace": workspace,
                    "pending": (*self.pending, pending),
                }
            )
        else:
            drafts = (
                self._save_session(context.previous_draft)
                if context is not None
                else self._save_session(TuiSessionDraft(session_id=session_id))
            )
            drafts = drafts.model_copy(update={"pending": (*self.pending, pending)})
        return drafts, pending

    def has_pending(self, input_id: str) -> bool:
        return any(item.input_id == input_id for item in self.pending)

    def blocks_submission(self, session_id: str | None) -> bool:
        """Wait for a first input to bind its session, or an edit to replace its history."""
        return any(
            item.origin_session_id == session_id and (session_id is None or item.edit is not None)
            for item in self.pending
        )

    def _without_pending(self, input_id: str) -> TuiInputDrafts:
        return self.model_copy(
            update={"pending": tuple(item for item in self.pending if item.input_id != input_id)}
        )

    def accept_submission(
        self, pending: TuiPendingInput, *, following_draft: InputContent | None = None
    ) -> TuiInputDrafts:
        """Release the accepted input and bind subsequent welcome edits to its session."""
        drafts = self._without_pending(pending.input_id)
        if pending.origin_session_id is not None or self.welcome_resource_id != pending.session_id:
            return drafts
        drafts = drafts.model_copy(update={"welcome_resource_id": None})
        if following_draft is not None and self._session_draft(pending.session_id) is None:
            drafts = drafts.remember(None, "").remember(pending.session_id, following_draft)
        return drafts

    def restore_input(
        self, session_id: str | None, content: InputContent, *, current: InputContent | None = None
    ) -> TuiInputDrafts:
        """Return a rejected submission or withdrawn queue item to its owning draft."""
        drafts = self
        if isinstance(content, TuiPendingInput):
            drafts = drafts._without_pending(content.input_id)
            if content.edit is not None:
                return drafts.edit_message(content.session_id, content.edit, content)
            content = InputContent(**_authored(content))
        if current is None:
            current = drafts.content_for(session_id)
        return drafts.remember(session_id, current.followed_by(content))


class TuiInputDraftStore:
    """Read and atomically replace the TUI input-draft artifact."""

    def __init__(self, root: str | Path | None = None) -> None:
        self.path = resolve_home(root) / "config" / "tui-input-drafts.json"

    def _read(self) -> dict[str, object]:
        try:
            raw = json.loads(read_text_atomic(self.path))
            if not isinstance(raw, dict):
                raise ValueError("expected a JSON object")
            return raw
        except FileNotFoundError:
            return {}
        except ValueError as exc:
            raise ConfigError(f"invalid TUI input drafts {self.path}: {exc}") from exc
        except OSError as exc:
            raise ConfigError(f"could not read TUI input drafts {self.path}: {exc}") from exc

    def load(self) -> TuiInputDrafts:
        try:
            return TuiInputDrafts.model_validate(self._read())
        except ValidationError as exc:
            raise ConfigError(f"invalid TUI input drafts {self.path}: {exc}") from exc

    async def recover_stale_sessions(
        self, lookup: Callable[[str], Awaitable[object]]
    ) -> TuiInputDrafts:
        """Discard drafts and pending submissions only for confirmed missing sessions."""
        raw = self._read()
        owners: set[str] = set()
        for key in ("sessions", "pending"):
            items = raw.get(key)
            if isinstance(items, list):
                owners.update(
                    sid
                    for item in items
                    if isinstance(item, dict)
                    and isinstance(sid := item.get("session_id"), str)
                    and (key == "sessions" or item.get("origin_session_id") == sid)
                )
        missing = set()
        for sid in owners:
            try:
                await lookup(sid)
            except MissingRecordError:
                missing.add(sid)
        if missing:
            self.forget_sessions(missing)
        return self.load()

    def save(self, drafts: TuiInputDrafts) -> None:
        write_model_atomic(self.path, drafts)

    def forget_sessions(self, session_ids: Iterable[str]) -> None:
        """Remove owned entries by ID even when their editor content is unreadable."""
        forgotten = set(session_ids)
        raw = self._read()
        changes: dict[str, object] = {}

        def removed(identity: object) -> bool:
            return isinstance(identity, str) and identity in forgotten

        for key in ("sessions", "pending"):
            items = raw.get(key)
            if isinstance(items, list):
                kept = [
                    item
                    for item in items
                    if not (isinstance(item, dict) and removed(item.get("session_id")))
                ]
                if len(kept) != len(items):
                    changes[key] = kept
        if removed(raw.get("welcome_resource_id")):
            changes.update(welcome={}, welcome_resource_id=None)
        if changes:
            write_json_atomic(self.path, raw | changes)


__all__ = [
    "MAX_SESSION_DRAFTS",
    "TuiInputDrafts",
    "TuiInputDraftStore",
    "TuiPendingInput",
    "TuiSessionDraft",
]
