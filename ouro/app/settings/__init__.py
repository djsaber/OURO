"""Engine settings, session archives and available capabilities."""

from collections.abc import AsyncGenerator, Callable, Mapping
from contextlib import closing
from typing import Protocol

from ouro.kernel.context import ModelRequestHeader, PreparedRequest
from ouro.kernel.errors import ConfigError
from ouro.kernel.message import AtomicFrame, MessageRecord
from ouro.kernel.permissions import ToolPolicyEntry
from ouro.kernel.ports.extensions import Capabilities, SkillPackage
from ouro.kernel.ports.provider import collect_stream
from ouro.kernel.ports.storage import SessionBundle, SessionQueryPort
from ouro.kernel.session import SessionMeta
from ouro.kernel.skill import SkillPackageId
from ouro.kernel.tool import ToolDefinition
from ouro.kernel.values import Json, JsonObject, new_id


class SettingsStore(Protocol):
    def read(self) -> JsonObject: ...
    def update(self, values: JsonObject) -> JsonObject: ...


class MCPControl(Protocol):
    async def save(
        self, server_id: str | None, update: JsonObject, *, by_name: bool = False
    ) -> JsonObject: ...
    async def remove(self, server_id: str, *, by_name: bool = False) -> None: ...
    def statuses(self) -> list[JsonObject]: ...
    def status_changes(self) -> AsyncGenerator[list[JsonObject]]: ...
    async def control(self, server_id: str, action: str) -> JsonObject: ...


class SkillControl(Protocol):
    def available(
        self, workspace: str | None, declared: tuple[SkillPackage, ...]
    ) -> tuple[SkillPackage, ...]: ...
    def catalog(
        self,
        workspace: str | None,
        declared: tuple[SkillPackage, ...],
        scope: str | None,
        include_disabled: bool,
    ) -> JsonObject: ...
    def set_enabled(
        self,
        workspace: str | None,
        declared: tuple[SkillPackage, ...],
        identity: SkillPackageId,
        enabled: bool,
    ) -> JsonObject: ...
    def resolve(
        self, workspace: str | None, declared: tuple[SkillPackage, ...], skills: list[Json]
    ) -> JsonObject: ...


class Settings:
    def __init__(
        self,
        store: SettingsStore,
        query: SessionQueryPort,
        capabilities: Capabilities,
        invocation_route: Callable[[str, JsonObject, str | None], str],
        mcp: MCPControl,
        tool_policies: Callable[[Mapping[str, ToolDefinition]], tuple[ToolPolicyEntry, ...]],
        skill_control: SkillControl,
    ) -> None:
        self.mcp = mcp
        self.tool_policies = tool_policies
        self.skill_control = skill_control
        self.store = store
        self.query = query
        self.capabilities = capabilities
        self.select_invocation = invocation_route

    def invocation_route(self, route: str, options: JsonObject, prompt: str | None) -> str:
        try:
            selected = self.select_invocation(route, options, prompt)
            with closing(self.capabilities()) as snapshot:
                snapshot.get_provider(selected)
            return selected
        except ValueError as exc:
            raise ConfigError(str(exc)) from exc

    async def check_provider(self, route: str, options: JsonObject) -> JsonObject:
        route = self.select_invocation(route, options, None)
        header = ModelRequestHeader(
            new_id(), route, {"session_id": new_id("check"), "purpose": "connection_check"}
        )
        request = PreparedRequest(header, "", (AtomicFrame((MessageRecord("user", "Reply OK."),)),))
        with closing(self.capabilities()) as snapshot:
            async with collect_stream(
                snapshot.get_provider(route)({}).stream(request)
            ) as collected:
                error, code = collected.check()
                if error:
                    return {"ok": False, "message": error, "error_code": code}
                return {"ok": True, "message": "ok"}

    def read(self) -> JsonObject:
        return self.store.read()

    def update(self, values: JsonObject) -> JsonObject:
        return self.store.update(values)

    def skills(self, workspace: str | None = None) -> tuple[SkillPackage, ...]:
        with closing(self.capabilities()) as snapshot:
            return self.skill_control.available(workspace, snapshot.skills)

    def export(self, session_id: str) -> SessionBundle:
        return self.query.export_session_bundle(session_id)

    def restore(self, bundle: SessionBundle) -> SessionMeta:
        return self.query.import_session_bundle(bundle)
