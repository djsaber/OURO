"""Package administration and atomic session commands."""

from contextlib import closing
from functools import partial
from pathlib import Path
from typing import Protocol

from ouro.app.events import EventBus
from ouro.app.execution.engine import RunEngine
from ouro.app.extensions import SessionMode
from ouro.kernel.ports.extensions import StandaloneCommandSpec
from ouro.kernel.ports.storage import SessionLedgerPort, SessionQueryPort, UsageLedgerPort
from ouro.kernel.session import (
    InputDisposition,
    QueuedInput,
    SessionCatalogIssue,
    SessionListQuery,
    SessionModeState,
)
from ouro.kernel.values import JsonObject, new_id

from .generation import generate


class PackageAdmin(Protocol):
    async def start(self) -> set[str]: ...
    async def close(self) -> None: ...
    @property
    def startup_diagnostics(self) -> tuple[JsonObject, ...]: ...
    def installed(self) -> list[JsonObject]: ...
    def describe_owner(self, owner: str) -> JsonObject: ...
    def configuration(self, owner: str) -> JsonObject: ...
    def preview(self, owner: str, config: JsonObject, credentials: JsonObject) -> JsonObject: ...
    async def update(self, owner: str, path: Path) -> None: ...
    async def restart(self, owner: str) -> None: ...
    async def collect(self) -> list[str]: ...
    async def publish_source(
        self,
        source: str,
        owner: str | None,
        ref: str | None,
        subdirectory: str | None,
        *,
        update: bool,
        preview: bool,
    ) -> JsonObject: ...
    async def remove(self, owner: str) -> None: ...
    async def install(self, path: Path, owner: str) -> None: ...
    async def configure(
        self,
        owner: str,
        *,
        enabled: bool | None = None,
        config: JsonObject | None = None,
        credentials: JsonObject | None = None,
    ) -> bool: ...


class Plugins:
    def __init__(
        self,
        host: PackageAdmin,
        ledger: SessionLedgerPort,
        query: SessionQueryPort,
        runs: RunEngine,
        events: EventBus,
        usage: UsageLedgerPort,
    ) -> None:
        self.host = host
        self.ledger = ledger
        self.query = query
        self.runs = runs
        self.events = events
        self.usage = usage

    async def start(self) -> None:
        disabled = await self.host.start()
        self.release_disabled(disabled)

    async def install(self, path: Path, owner: str) -> None:
        await self.host.install(path, owner)

    def installed(self) -> list[JsonObject]:
        return self.host.installed()

    def describe(self, owner: str) -> JsonObject:
        return self.host.describe_owner(owner)

    async def configure(
        self,
        owner: str,
        *,
        enabled: bool | None = None,
        config: JsonObject | None = None,
        credentials: JsonObject | None = None,
    ) -> bool:
        changed = await self.host.configure(
            owner,
            enabled=enabled,
            config=config,
            credentials=credentials,
        )
        if changed and enabled is False:
            self.release_disabled({owner})
        return changed

    async def remove(self, owner: str) -> None:
        await self.host.remove(owner)
        self.release_disabled({owner})

    def release_disabled(self, owners: set[str]) -> None:
        if not owners:
            return
        # Releasing a mode removes its session from this query. Finish paging before writing.
        affected: list[str] = []
        offset = 0
        while rows := self.query.list_sessions(
            SessionListQuery(archived=None, mode_owners=tuple(owners), offset=offset)
        ):
            affected.extend(r.session_id for r in rows if not isinstance(r, SessionCatalogIssue))
            offset += len(rows)

        for sid in affected:
            session = self.query.get_session(sid)
            for owner in {m.owner_id for m in session.modes.modes} & owners:
                modes, aborted = SessionMode.release_owner(self.ledger, self.query, session, owner)
                self._publish_modes(sid, modes, aborted)
                session = self.query.get_session(sid)
            if self.query.list_queued_inputs(sid):
                self.runs.scheduler.wake(sid)

    def _publish_modes(self, session_id: str, modes: SessionModeState, aborted: str | None) -> None:
        with self.events.session(session_id) as channel:
            if aborted:
                channel.run_id = None
                channel.set_state(
                    {
                        "status": "idle",
                        "active_run_id": None,
                        "reason": None,
                        "tools": [],
                        "last_message_id": self.query.get_session(session_id).state.last_message_id,
                    }
                )
            channel.publish("modes", {"active": [m.mode_id for m in modes.modes]})

    def commands(self) -> list[JsonObject]:
        with closing(self.runs.capabilities()) as snapshot:
            return [
                {
                    "name": cmd.name,
                    "plugin_id": cmd.owner_id,
                    "command_id": f"{cmd.owner_id}:{cmd.name}",
                    "description": cmd.description,
                    "usage": cmd.usage,
                    "argument_options": [{"value": v, "description": d} for v, d in cmd.options],
                    "requires_session": not isinstance(cmd, StandaloneCommandSpec),
                }
                for cmd in snapshot.commands.values()
            ]

    async def command(
        self, session_id: str | None, name: str, argument: str = "", *, workspace: str | None = None
    ) -> JsonObject:
        with closing(self.runs.capabilities()) as snapshot:
            command = snapshot.commands[name.removeprefix("/")]
            if isinstance(command, StandaloneCommandSpec):
                request = partial(generate, snapshot, self.usage, command.owner_id)
                if session_id is not None:
                    workspace = self.query.get_session(session_id).meta.workspace
                return await command.invoke(request, workspace, argument)
            if session_id is None:
                raise ValueError("The command requires a session")
            session = self.query.get_session(session_id)
            result = await command.invoke(session, argument)
            if result.get("is_error"):
                return result
            edits = SessionMode.edits(snapshot, session, command.owner_id, result.get("edits"))
            group = new_id()
            queued = []
            inputs = result.get("inputs")
            for item in inputs if isinstance(inputs, (tuple, list)) else ():
                if isinstance(item, dict):
                    queued.append(
                        QueuedInput(
                            {
                                "text": item["text"],
                                "role": item["role"],
                                "semantic_tag": item.get("tag"),
                                "session_input_batch_id": group,
                                "command_owner": command.owner_id,
                                "command": command.name,
                                **(
                                    {"driver_id": item["driver_id"]}
                                    if item.get("driver_id")
                                    else {}
                                ),
                            },
                            source="plugin",
                            mode="steer" if item.get("mode") == "steer" else "follow_up",
                            history_epoch=session.state.history_epoch,
                        )
                    )
            action = result.get("run_action")
            disposition = None
            input_action = result.get("input_action")
            if input_action is not None:
                disposition = InputDisposition(
                    command.owner_id,
                    "held"
                    if input_action == "hold"
                    else "pending"
                    if input_action == "resume"
                    else "cancelled",
                    command.name,
                )
            stop = session.state.active_run_id if action == "stop" else None
            if edits or queued or disposition or stop:
                modes, aborted = SessionMode.commit(
                    self.ledger,
                    self.query,
                    session,
                    edits,
                    tuple(queued),
                    disposition,
                    request_abort=stop,
                )
                self._publish_modes(session_id, modes, aborted)
        if stop:
            await self.runs.abort(session_id, stop)
        if action == "continue" and not self.query.list_queued_inputs(session_id):
            self.runs.schedule_continuation(session_id)
        if queued or action == "continue" or input_action == "resume":
            self.runs.scheduler.wake(session_id)
        return result | {"input_ids": [item.input_id for item in queued]}
