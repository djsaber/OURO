"""Engine settings, session archives and available capabilities."""

from collections.abc import AsyncGenerator, Callable
from contextlib import closing
from typing import Protocol

from ouro.kernel.context import ModelRequestHeader, PreparedRequest
from ouro.kernel.errors import ConfigError
from ouro.kernel.message import AtomicFrame, MessageRecord
from ouro.kernel.model_completion import model_completion_failure
from ouro.kernel.ports.extensions import ExtensionHostPort, SkillPackage
from ouro.kernel.ports.provider import collect_stream
from ouro.kernel.ports.storage import SessionBundle, SessionQueryPort
from ouro.kernel.session import SessionMeta
from ouro.kernel.values import JsonObject, new_id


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


class Settings:
    def __init__(
        self,
        store: SettingsStore,
        query: SessionQueryPort,
        host: ExtensionHostPort,
        workspace_skills: Callable[
            [str | None, tuple[SkillPackage, ...]], tuple[SkillPackage, ...]
        ],
        invocation_route: Callable[[str, JsonObject, str | None], str],
        mcp: MCPControl,
    ) -> None:
        self.mcp = mcp
        self.store = store
        self.query = query
        self.host = host
        self.workspace_skills = workspace_skills
        self.select_invocation = invocation_route

    def invocation_route(self, route: str, options: JsonObject, prompt: str | None) -> str:
        try:
            selected = self.select_invocation(route, options, prompt)
            with closing(self.host.snapshot()) as snapshot:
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
        with closing(self.host.snapshot()) as snapshot:
            async with collect_stream(
                snapshot.get_provider(route)({}).stream(request)
            ) as collected:
                if collected.error is not None:
                    return {
                        "ok": False,
                        "message": collected.error,
                        "error_code": collected.error_code,
                    }
                if not collected.completed:
                    return {
                        "ok": False,
                        "message": "provider stream ended without a completion event",
                    }
                failure = model_completion_failure(
                    str(collected.detail.get("finish_reason") or "unknown"),
                    has_text=bool(collected.text.strip()),
                    has_tool_calls=collected.has_tool_calls,
                    has_reasoning=collected.has_reasoning,
                )
                if failure and failure.code not in {"model_output_limit", "model_reasoning_only"}:
                    return {"ok": False, "message": failure.message, "error_code": failure.code}
                return {"ok": True, "message": "ok"}

    def read(self) -> JsonObject:
        return self.store.read()

    def update(self, values: JsonObject) -> JsonObject:
        return self.store.update(values)

    def skills(self, workspace: str | None = None) -> tuple[SkillPackage, ...]:
        with closing(self.host.snapshot()) as snapshot:
            return self.workspace_skills(workspace, snapshot.skills)

    def export(self, session_id: str) -> SessionBundle:
        return self.query.export_session_bundle(session_id)

    def restore(self, bundle: SessionBundle) -> SessionMeta:
        return self.query.import_session_bundle(bundle)
