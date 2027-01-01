import logging
from collections.abc import Awaitable, Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace

from ouro.app.events import EventBus, Subscription, tool_activity
from ouro.app.extensions import HookRunner
from ouro.kernel.cancellation import run_blocking
from ouro.kernel.errors import ConflictError, MissingRecordError
from ouro.kernel.message import MessageRecord
from ouro.kernel.ports.extensions import Capabilities, SkillPackage
from ouro.kernel.ports.storage import SessionLedgerPort, SessionQueryPort
from ouro.kernel.session import (
    CatalogEntry,
    HistoryEdit,
    InputReceipt,
    QueuedInput,
    SessionFork,
    SessionListQuery,
    SessionMeta,
    SessionMetaPatch,
    SessionModeState,
    SessionSnapshot,
    SessionState,
    SessionTreeQuery,
    SessionUiMeta,
    SessionUiMetaPatch,
    TruncationResult,
)

from .attachments import InputFiles
from .inputs import admit_references


@dataclass(frozen=True, slots=True)
class TitleResult:
    session: SessionSnapshot
    diagnostic: str | None = None
    detail: str = ""


class Sessions:
    def __init__(
        self,
        ledger: SessionLedgerPort,
        query: SessionQueryPort,
        events: EventBus,
        capabilities: Capabilities,
        wake: Callable[[str], None],
        files: InputFiles,
        release_prepared: Callable[[str, tuple[str, ...]], None],
        activate_skills: Callable[[str | None, tuple[SkillPackage, ...], QueuedInput], QueuedInput],
    ) -> None:
        self.ledger = ledger
        self.query = query
        self.events = events
        self.capabilities = capabilities
        self.wake = wake
        self.files = files
        self.resources = files.resources
        self.activate_skills = activate_skills
        self.release_prepared = release_prepared

    def create(self, meta: SessionMeta, ui: SessionUiMeta) -> SessionSnapshot:
        return self.ledger.create_session(meta, ui)

    async def create_with_input(
        self, meta: SessionMeta, ui: SessionUiMeta, item: QueuedInput
    ) -> SessionSnapshot:
        initial = SessionSnapshot(
            meta, ui, SessionState("idle", None, 0, None, None, meta.created_at), SessionModeState()
        )
        accepted = await self._admit(initial, item, prepared=True)
        session = self.ledger.create_session(meta, ui, accepted)
        self.wake(meta.session_id)
        return session

    def get(self, session_id: str) -> SessionSnapshot:
        return self.query.get_session(session_id)

    def list(self, query: SessionListQuery) -> list[CatalogEntry]:
        return self.query.list_sessions(query)

    def fork(self, request: SessionFork) -> tuple[SessionSnapshot, dict[str, str]]:
        branch = self.ledger.create_session(SessionMeta(), SessionUiMeta(), fork=request)
        sid = branch.meta.session_id
        if branch.side_owner:
            with self.events.session(branch.side_owner) as channel:
                channel.publish("agents", {})
        mapping = {}
        page = self.query.list_messages(sid, after_seq=0)
        while True:
            for msg in page.messages:
                if isinstance(original := msg.meta.source_message_id, str):
                    mapping[original] = msg.message_id
            if page.next_after_seq is None:
                return branch, mapping
            page = self.query.list_messages(sid, after_seq=page.next_after_seq)

    def tree_scope(
        self, session_id: str, *, from_catalog: bool = False
    ) -> tuple[str, tuple[str, ...]]:
        rows = self.query.list_sessions(SessionTreeQuery(session_id, from_catalog))
        selected = next((row for row in rows if row.session_id == session_id), None)
        if selected is None:
            raise MissingRecordError(session_id)
        members = tuple(row.session_id for row in rows)
        root = selected.root_session_id
        return (session_id if from_catalog or root not in members else root), members

    def update_meta(self, session_id: str, patch: SessionMetaPatch) -> SessionMeta:
        was_archived = bool(patch) and self.get(session_id).ui.archived
        updated = self.ledger.update_metadata(
            session_id, meta=patch, ui={"archived": False} if patch else None
        )
        self._metadata_changed(
            session_id, settings=bool(patch.keys() - {"approval_mode", "unattended"})
        )
        if was_archived and (owner := updated.side_owner):
            with self.events.session(owner) as channel:
                channel.publish("agents", {})
        return updated.meta

    def revoke_tool_grant(self, session_id: str, identity: str) -> bool:
        if self.get(session_id).meta.kind != "primary":
            raise ConflictError("subagent approval settings are fixed at creation")
        revoked = self.ledger.revoke_tool_grant(session_id, identity)
        if revoked:
            self._metadata_changed(session_id)
        return revoked

    def update_ui(self, session_id: str, patch: SessionUiMetaPatch) -> SessionUiMeta:
        updated = self.ledger.update_metadata(session_id, ui=patch)
        self._ui_changed(updated)
        return updated.ui

    def _ui_changed(self, updated: SessionSnapshot) -> None:
        self._metadata_changed(updated.meta.session_id)
        if owner := updated.side_owner:
            with self.events.session(owner) as channel:
                channel.publish("agents", {})

    def _metadata_changed(self, session_id: str, *, settings: bool = False) -> None:
        with self.events.session(session_id) as channel:
            channel.publish("settings" if settings else "metadata", {})

    def resources_changed(self, session_id: str) -> None:
        with self.events.session(session_id) as channel:
            channel.publish("resources", {})

    async def generate_title(
        self,
        session_id: str,
        generator: Callable[[SessionSnapshot, tuple[MessageRecord, ...]], Awaitable[str]],
    ) -> TitleResult:
        session = self.get(session_id)
        if session.ui.title_source == "user":
            return TitleResult(session)
        if session.state.active_run_id:
            return TitleResult(session, "session_title_update_deferred")
        page = self.query.list_messages(session_id, after_seq=0, limit=20)
        try:
            title = await generator(session, page.messages)
        except Exception as exc:
            return TitleResult(self.get(session_id), "session_title_generation_failed", str(exc))
        try:
            updated = self.ledger.update_metadata(
                session_id,
                ui={"title": title, "title_source": "generated"},
                generated_for_epoch=session.state.history_epoch,
            )
        except ValueError as exc:
            return TitleResult(self.get(session_id), "session_title_generation_failed", str(exc))
        if updated.ui.title_source != "user" and (
            updated.state.history_epoch != session.state.history_epoch
            or updated.state.active_run_id
        ):
            return TitleResult(updated, "session_title_update_deferred")
        if updated.ui.title_source == "generated":
            self._ui_changed(updated)
        return TitleResult(updated)

    def archive(self, session_id: str, archived: bool = True) -> SessionUiMeta:
        return self.update_ui(session_id, {"archived": archived})

    async def _admit(
        self, session: SessionSnapshot, item: QueuedInput, *, prepared: bool = False
    ) -> QueuedInput:
        with closing(self.capabilities()) as snapshot:
            policy_input = item.payload.copy()
            async for _, decision in HookRunner().decisions(
                snapshot, "on_input", session, policy_input
            ):
                if decision.get("deny"):
                    raise ConflictError(str(decision["deny"]))
                payload = decision.get("payload")
                if isinstance(payload, dict):
                    item = replace(item, payload=payload)
                    policy_input.clear()
                    policy_input.update(payload)
            content = item.payload.get("content")
            if isinstance(content, list) and any(
                isinstance(b, dict) and b.get("type") == "skill_activation" for b in content
            ):
                raise ValueError("skill_activation blocks are generated by the engine")
            if item.payload.get("skills", []) != []:
                item = await run_blocking(
                    self.activate_skills, session.meta.workspace, snapshot.skills, item
                )
        if item.mode == "steer" and "driver_id" in item.payload:
            raise ConflictError("steering input belongs to the active driver")
        item = admit_references(self.query, session, item)
        self.files.admit(session.meta.session_id, session.meta.workspace, item, prepared=prepared)
        return item

    async def enqueue(
        self,
        session_id: str,
        item: QueuedInput,
        *,
        coalesce_key: str | None = None,
        edit: HistoryEdit | None = None,
    ) -> InputReceipt:
        session = self.query.get_session(session_id)
        item = await self._admit(session, item)
        receipt = self.ledger.enqueue_input(session_id, item, coalesce_key=coalesce_key, edit=edit)
        if (
            receipt.status == "pending"
            and self.query.get_session(session_id).state.active_run_id is None
        ):
            self.wake(session_id)
        with self.events.session(session_id) as channel:
            channel.publish(
                "input",
                {
                    "input_id": receipt.input_id,
                    "status": receipt.status,
                    "source": item.source,
                    **(
                        {"host_source_id": item.payload["host_source_id"]}
                        if item.source == "host"
                        else {}
                    ),
                },
            )
        return receipt

    def cancel_input(self, session_id: str, input_id: str) -> bool:
        cancelled = self.ledger.cancel_queued_input(session_id, input_id)
        if cancelled:
            with self.events.session(session_id) as channel:
                channel.publish("input", {"input_id": input_id, "status": "cancelled"})
        return cancelled

    def truncate(
        self, session_id: str, before_message_id: str, expected_last_id: str
    ) -> TruncationResult:
        result = self.ledger.truncate_history(
            session_id, before_message_id=before_message_id, expected_last_id=expected_last_id
        )
        with self.events.session(session_id) as channel:
            channel.run_id = None
            channel.set_state(
                {
                    "status": "idle",
                    "active_run_id": None,
                    "last_message_id": result.last_retained_id,
                    "history_epoch": result.history_epoch,
                    "reason": None,
                    "tools": [],
                }
            )
        return result

    @contextmanager
    def observe(
        self, session_id: str, *, capacity: int = 64, include_deltas: bool = True
    ) -> Iterator[Subscription]:
        session = self.query.get_session(session_id)
        state = session.state
        batch = None
        active = None
        if state.active_run_id:
            batch = self.query.get_active_tool_batch(
                session_id, state.active_run_id, include_outcomes=False
            )
            if batch or state.status == "suspended":
                active = self.query.get_run(session_id, state.active_run_id)
        with self.events.subscribe(
            session_id,
            {
                "status": state.status,
                "active_run_id": state.active_run_id,
                "last_message_id": state.last_message_id,
                "history_epoch": state.history_epoch,
                "tools": tool_activity(batch, active.checkpoint if active else None),
                "reason": active.suspend_reason if active else None,
            },
            capacity=capacity,
            include_deltas=include_deltas,
        ) as updates:
            yield updates

    async def observe_hooks(self, session_id: str | None = None) -> None:
        """Deliver durable event observations through a bounded independent subscriber."""
        source = (
            self.events.observations()
            if session_id is None
            else self.events.subscribe(session_id, {}, include_deltas=False)
        )
        with source as updates:
            while True:
                event = await updates.get()
                try:
                    with closing(self.capabilities()) as snapshot:
                        if not snapshot.hooks_for("on_event", active_modes=None):
                            continue
                        async for _ in HookRunner().decisions(
                            snapshot,
                            "on_event",
                            self.query.get_session(event.session_id),
                            {"kind": event.kind, "run_id": event.run_id, "payload": event.payload},
                        ):
                            pass
                except Exception:
                    logging.getLogger(__name__).exception("Session event observer failed")
