from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncGenerator
from contextlib import aclosing, asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

import pytest

from ouro.adapters.sqlite import SQLiteStore
from ouro.kernel.session import QueuedInput, SessionMeta, SessionUiMeta
from ouro.kernel.tool import ToolCallRecord
from ouro.mcp import (
    MCPDisconnectedError,
    MCPManager,
    MCPProtocolError,
    MCPRemoteTool,
    MCPRemoteToolResult,
    MCPRequestRejected,
    MCPRuntimeResource,
    MCPServerCapabilities,
    MCPServerConfig,
    MCPServerInfo,
    MCPStateError,
    MCPTimeoutError,
    MCPToolCallError,
)
from ouro.providers import FauxProvider
from ouro.providers.engine import EngineProvider
from ouro.serialization.provider import ModelMetadata, ProviderStreamEvent, RuntimeAdapter
from ouro.tools import Tool, ToolDefinition, ToolInvocation, ToolRegistry, ToolResult
from ouro.tools.base import ToolExecutionContext
from ouro.tools.engine import EngineTools, invoke_native
from tests.app.support import Harness, Host
from tests.concurrency import wait_until


@dataclass
class FakeSession:
    tools: list[MCPRemoteTool] = field(default_factory=list)
    result: MCPRemoteToolResult = field(default_factory=lambda: MCPRemoteToolResult(content="ok"))
    initialize_error: Exception | None = None
    call_error: Exception | None = None
    call_delay: float = 0
    calls: list[tuple[str, dict[str, object]]] = field(default_factory=list)
    ping_count: int = 0
    initialize_gate: asyncio.Event | None = None
    call_started: asyncio.Event = field(default_factory=asyncio.Event)
    call_gate: asyncio.Event | None = None

    async def initialize(self) -> MCPServerInfo:
        if self.initialize_gate is not None:
            await self.initialize_gate.wait()
        if self.initialize_error is not None:
            raise self.initialize_error
        return MCPServerInfo(
            name="Fake MCP",
            version="1.0",
            protocol_version="2025-11-25",
            capabilities=MCPServerCapabilities(tools=True, tools_list_changed=True),
        )

    async def list_tools(self, cursor: str | None = None) -> tuple[list[MCPRemoteTool], str | None]:
        if len(self.tools) > 1 and cursor is None:
            return self.tools[:1], "next"
        if cursor == "next":
            return self.tools[1:], None
        return self.tools, None

    async def call_tool(self, name: str, arguments: dict[str, object]) -> MCPRemoteToolResult:
        self.calls.append((name, arguments))
        self.call_started.set()
        if self.call_gate is not None:
            await self.call_gate.wait()
        if self.call_delay:
            await asyncio.sleep(self.call_delay)
        if self.call_error is not None:
            raise self.call_error
        return self.result

    async def ping(self) -> None:
        self.ping_count += 1


class FakeFactory:
    def __init__(self, *sessions: FakeSession) -> None:
        self.sessions = list(sessions)
        self.open_count = 0
        self.close_count = 0
        self.opened_configs: list[MCPServerConfig] = []
        self.tools_changed = lambda: None
        self.connection_lost = lambda _error: None

    @asynccontextmanager
    async def open(self, config, **callbacks) -> AsyncGenerator[FakeSession]:
        self.open_count += 1
        self.opened_configs.append(config)
        self.tools_changed = callbacks["tools_changed"]
        self.connection_lost = callbacks["connection_lost"]
        session = self.sessions[min(self.open_count - 1, len(self.sessions) - 1)]
        try:
            yield session
        finally:
            self.close_count += 1


def _config(**changes) -> MCPServerConfig:
    values: dict[str, Any] = {
        "server_id": "fs",
        "name": "Filesystem",
        "command": "unused-in-fake",
        "reconnect_backoff_seconds": 0.01,
        "health_check_interval_seconds": 60,
    }
    values.update(changes)
    return MCPServerConfig(**values)


def _remote_tool(name: str = "read") -> MCPRemoteTool:
    return MCPRemoteTool(
        name=name,
        title="Read",
        description="Read through MCP.",
        input_schema={
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
        },
        output_schema={"type": "object"},
        annotations={"readOnlyHint": True},
    )


async def test_default_factory_load_is_lazy_and_off_the_event_loop(monkeypatch):
    factory = FakeFactory(FakeSession())
    loop_thread = threading.get_ident()
    calls = []

    def load_factory():
        calls.append(threading.get_ident())
        assert calls[-1] != loop_thread
        return factory

    monkeypatch.setattr("ouro.mcp.manager._default_client_factory", load_factory)
    manager = MCPManager()
    manager.configure(_config())
    assert calls == []
    try:
        assert (await manager.start("fs")).status == "connected"
        assert len(calls) == 1
    finally:
        await manager.close()
    assert factory.close_count == 1


async def test_server_changes_reach_each_subscriber_until_closed():
    manager = MCPManager()
    async with aclosing(manager.server_changes()) as first:
        async with aclosing(manager.server_changes()) as second:
            await anext(first)
            await anext(second)
            manager.configure(_config())
            manager.configure(_config(name="Renamed"))
            await asyncio.wait_for(asyncio.gather(anext(first), anext(second)), 1)
            assert manager.get("fs").config.name == "Renamed"
        with pytest.raises(StopAsyncIteration):
            await anext(second)
        await manager.remove("fs")
        await asyncio.wait_for(anext(first), 1)
        assert manager.list() == []


async def test_stop_during_default_factory_load_does_not_open_transport(monkeypatch):
    entered = threading.Event()
    release = threading.Event()
    factory = FakeFactory(FakeSession())

    def load_factory():
        entered.set()
        assert release.wait(5)
        return factory

    monkeypatch.setattr("ouro.mcp.manager._default_client_factory", load_factory)
    manager = MCPManager()
    manager.configure(_config())
    try:
        await manager.start_background("fs")
        assert await asyncio.to_thread(entered.wait, 5)
        stopping = asyncio.create_task(manager.stop("fs"))
        while manager.get("fs").status != "stopping":
            await asyncio.sleep(0)
        release.set()
        await stopping
        assert factory.open_count == 0
    finally:
        release.set()
        await manager.close()


@pytest.mark.asyncio
async def test_manager_owns_connection_discovery_invocation_and_cleanup() -> None:
    session = FakeSession(
        tools=[_remote_tool(), _remote_tool("stat")],
        result=MCPRemoteToolResult(
            content="done",
            structured={"size": 3},
            metadata={"blocks": 1},
        ),
    )
    factory = FakeFactory(session)
    registry = ToolRegistry()
    manager = MCPManager(registry=registry, client_factory=factory)
    manager.configure(_config())

    connected = await manager.start("fs")

    assert connected.status == "connected"
    assert connected.server_info is not None
    assert connected.server_info.capabilities.tools_list_changed is True
    assert connected.tool_names == ("fs__read", "fs__stat")
    definition = registry.get("fs__read").definition
    assert definition.source == "mcp"
    assert definition.display_name == "Filesystem: Read"
    assert definition.effect == "read_only"
    assert definition.execution_effect == definition.binding["effect"] == "unknown"
    assert definition.metadata["effect_source"] == "mcp_annotation"
    assert definition.metadata["trust_annotations"] is False
    assert definition.metadata["mcp_server_id"] == "fs"
    assert definition.metadata["mcp_tool_name"] == "read"

    result = await registry.get("fs__read").execute(
        ToolInvocation(
            session_id="session",
            run_id="run",
            tool_name="fs__read",
            arguments={"path": "README.md"},
        )
    )

    assert isinstance(result, ToolResult)
    assert result.content == "done"
    assert result.structured == {"size": 3}
    assert session.calls == [("read", {"path": "README.md"})]

    stopped = await manager.stop("fs")
    assert stopped.status == "stopped"
    assert registry.names() == []
    assert factory.close_count == 1


@pytest.mark.asyncio
async def test_manager_start_is_idempotent_and_configure_rejects_active_server() -> None:
    factory = FakeFactory(FakeSession())
    manager = MCPManager(client_factory=factory)
    manager.configure(_config())

    first = await manager.start("fs")
    second = await manager.start("fs")

    assert first.status == second.status == "connected"
    assert factory.open_count == 1
    with pytest.raises(MCPStateError, match="stop it first"):
        manager.configure(_config(name="Changed"))
    await manager.close()


async def test_cancelling_one_start_waiter_preserves_the_shared_connection():
    gate = asyncio.Event()
    factory = FakeFactory(FakeSession(initialize_gate=gate))
    manager = MCPManager(client_factory=factory)
    manager.configure(_config())
    async with MCPRuntimeResource(manager):
        waiting = asyncio.create_task(manager.start("fs"))
        await wait_until(lambda: factory.open_count == 1, description="MCP connection opened")
        other_waiter = asyncio.create_task(manager.start("fs"), eager_start=True)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        gate.set()
        assert (await other_waiter).status == "connected"
        assert factory.open_count == 1


@pytest.mark.asyncio
async def test_manager_background_start_returns_before_connection_and_projects_tools_later() -> (
    None
):
    initialize_gate = asyncio.Event()
    registry = ToolRegistry()
    manager = MCPManager(
        registry=registry,
        client_factory=FakeFactory(
            FakeSession(tools=[_remote_tool()], initialize_gate=initialize_gate)
        ),
    )
    manager.configure(_config(auto_start=True))

    starting = await asyncio.wait_for(manager.start_background("fs"), timeout=0.1)

    assert starting.status == "starting"
    assert registry.names() == []

    initialize_gate.set()
    connected = await asyncio.wait_for(manager.start("fs"), timeout=1)

    assert connected.status == "connected"
    assert registry.names() == ["fs__read"]
    await manager.close()


@pytest.mark.asyncio
async def test_runtime_resource_auto_start_is_background_and_reports_live_state() -> None:
    initialize_gate = asyncio.Event()
    registry = ToolRegistry()
    manager = MCPManager(
        registry=registry,
        client_factory=FakeFactory(
            FakeSession(tools=[_remote_tool()], initialize_gate=initialize_gate)
        ),
    )
    manager.configure(_config(auto_start=True))
    resource = MCPRuntimeResource(manager)

    await asyncio.wait_for(resource.start(), timeout=0.1)

    assert resource.startup_records[0].status == "starting"
    initialize_gate.set()
    await asyncio.wait_for(manager.start("fs"), timeout=1)
    assert resource.startup_records[0].status == "connected"
    assert resource.startup_records[0].tool_names == ("fs__read",)
    await resource.close()


@pytest.mark.asyncio
async def test_mcp_effect_normalization_prefers_user_override_and_keeps_unknown() -> None:
    session = FakeSession(
        tools=[
            _remote_tool("read"),
            MCPRemoteTool(name="write", annotations={"readOnlyHint": False}),
            MCPRemoteTool(name="mystery", annotations={}),
        ]
    )
    registry = ToolRegistry()
    manager = MCPManager(registry=registry, client_factory=FakeFactory(session))
    manager.configure(
        _config(
            tool_effect_overrides={
                "read": "state_changing",
                "mystery": "read_only",
            }
        )
    )

    await manager.start("fs")

    assert registry.get("fs__read").definition.effect == "state_changing"
    assert registry.get("fs__read").definition.metadata["effect_source"] == "user_override"
    assert registry.get("fs__write").definition.effect == "state_changing"
    assert registry.get("fs__write").definition.metadata["effect_source"] == "mcp_annotation"
    assert registry.get("fs__mystery").definition.effect == "read_only"
    assert registry.get("fs__mystery").definition.execution_effect == "read_only"
    assert registry.get("fs__mystery").definition.metadata["effect_source"] == "user_override"
    await manager.close()


@pytest.mark.asyncio
async def test_tool_policy_update_reprojects_connected_tools_without_restarting(tmp_path) -> None:
    session = FakeSession(tools=[_remote_tool()])
    factory = FakeFactory(session)
    registry = ToolRegistry()
    manager = MCPManager(registry=registry, client_factory=factory)
    manager.configure(_config(policy="allow", trust_annotations=True))
    await manager.start("fs")
    executor = EngineTools(
        registry,
        lambda session, definition: (
            "allow" if manager.get("fs").config.policy == "allow" else "ask"
        ),
    )
    with SQLiteStore(tmp_path) as store:
        durable = store.ledger.create_session(SessionMeta(), SessionUiMeta())
    invocation = ToolCallRecord("batch", "call", 0, "fs__read", {"path": "README.md"})
    resolved = executor.authorize(
        durable, invocation, registry.get(invocation.tool_name).definition
    )
    assert resolved is not None and resolved.requirement == "allow"
    assert registry.get("fs__read").definition.execution_effect == "read_only"

    before_revision = registry.revision
    updated = manager.apply_config(
        _config(
            name="Renamed",
            policy="ask",
            trust_annotations=False,
            tool_effect_overrides={"read": "state_changing"},
        )
    )

    definition = registry.get("fs__read").definition
    assert definition.display_name == "Renamed: Read"
    assert updated.config.server_id == "fs"
    assert updated.config.policy == "ask"
    assert updated.config.trust_annotations is False
    assert updated.config.tool_effect_overrides == {"read": "state_changing"}
    assert definition.effect == "state_changing"
    assert definition.execution_effect == "state_changing"
    assert definition.metadata["effect_source"] == "user_override"
    assert registry.revision == before_revision + 1
    resolved = executor.authorize(
        durable, invocation, registry.get(invocation.tool_name).definition
    )
    assert resolved is not None and resolved.requirement == "ask"
    assert manager.get("fs").status == "connected"
    assert factory.open_count == 1
    assert factory.opened_configs[0].name == "Filesystem"

    restarted = await manager.restart("fs")

    assert restarted.status == "connected"
    assert factory.open_count == 2
    assert factory.opened_configs[1].policy == "ask"
    assert factory.opened_configs[1].name == "Renamed"
    assert factory.opened_configs[1].tool_effect_overrides == {"read": "state_changing"}
    await manager.close()


@pytest.mark.asyncio
async def test_reconcile_enabled_state_withdraws_and_restores_live_tools() -> None:
    session = FakeSession(tools=[_remote_tool()])
    factory = FakeFactory(session)
    registry = ToolRegistry()
    manager = MCPManager(registry=registry, client_factory=factory)
    manager.configure(_config(auto_start=True))
    await manager.start("fs")
    assert "fs__read" in registry.names()

    disabled = await manager.reconcile_config(_config(enabled=False, auto_start=True))

    assert disabled.status == "disabled"
    assert disabled.config.enabled is False
    assert "fs__read" not in registry.names()

    enabled = await manager.reconcile_config(_config(enabled=True, auto_start=True))

    assert enabled.status == "starting"
    assert enabled.config.enabled is True
    enabled = await manager.start("fs")
    assert enabled.status == "connected"
    assert "fs__read" in registry.names()
    assert factory.open_count == 2
    await manager.close()


@pytest.mark.asyncio
async def test_mcp_effect_without_annotation_or_override_is_unknown() -> None:
    session = FakeSession(tools=[MCPRemoteTool(name="mystery", annotations={})])
    registry = ToolRegistry()
    manager = MCPManager(registry=registry, client_factory=FakeFactory(session))
    manager.configure(_config())

    await manager.start("fs")

    definition = registry.get("fs__mystery").definition
    assert definition.effect == "unknown"
    assert definition.metadata["effect_source"] == "default"
    await manager.close()


@pytest.mark.asyncio
async def test_manager_reconnects_with_bounded_backoff() -> None:
    factory = FakeFactory(
        FakeSession(initialize_error=ConnectionError("not ready")),
        FakeSession(tools=[_remote_tool()]),
    )
    manager = MCPManager(client_factory=factory)
    manager.configure(_config(max_reconnect_attempts=1))

    record = await manager.start("fs")

    assert record.status == "connected"
    assert record.reconnect_count == 1
    assert factory.open_count == 2
    assert manager.diagnostics("fs")[0].level == "error"
    await manager.close()


@pytest.mark.asyncio
async def test_remote_disconnect_recycles_session_and_restores_tools() -> None:
    failing = FakeSession(tools=[_remote_tool()], call_error=ConnectionError("connection closed"))
    recovered = FakeSession(tools=[_remote_tool()])
    factory = FakeFactory(failing, recovered)
    registry = ToolRegistry()
    manager = MCPManager(registry=registry, client_factory=factory)
    manager.configure(_config())
    await manager.start("fs")
    invocation = ToolInvocation(
        session_id="session",
        run_id="run",
        tool_name="fs__read",
        arguments={"path": "README.md"},
    )

    with pytest.raises(MCPToolCallError, match="connection closed.*remote outcome is unknown"):
        await registry.get("fs__read").execute(invocation)
    await wait_until(
        lambda: factory.open_count == 2 and manager.get("fs").status == "connected",
        description="MCP reconnect after a failed tool call",
    )

    assert factory.open_count == 2
    assert len(failing.calls) == 1 and recovered.calls == []
    assert registry.names() == ["fs__read"]
    result = await registry.get("fs__read").execute(invocation)
    assert isinstance(result, ToolResult)
    assert result.content == "ok"
    await manager.close()


@pytest.mark.parametrize(
    ("error", "unknown"),
    [
        (MCPRequestRejected("invalid params"), False),
        (MCPProtocolError("bad frame"), True),
        (MCPTimeoutError("timed out"), True),
    ],
)
async def test_remote_request_error_keeps_connection_and_never_replays(tmp_path, error, unknown):
    session = FakeSession(tools=[_remote_tool()], call_error=error)
    factory = FakeFactory(session)
    registry = ToolRegistry()
    manager = MCPManager(registry=registry, client_factory=factory)
    manager.configure(_config(policy="allow"))
    await manager.start("fs")
    try:
        tool = registry.get("fs__read")
        invocation = ToolInvocation(
            session_id="session",
            run_id="run",
            tool_name="fs__read",
            arguments={"path": "README.md"},
        )
        provider = FauxProvider(
            event_batches=[
                [
                    ProviderStreamEvent.from_tool_call(
                        {
                            "id": "remote",
                            "name": tool.definition.name,
                            "arguments": invocation.arguments,
                        }
                    ),
                    ProviderStreamEvent(type="done"),
                ],
                [
                    ProviderStreamEvent(type="text_delta", text="done"),
                    ProviderStreamEvent(type="done"),
                ],
            ]
        )
        model = ModelMetadata(model_id="test", provider_id="test")
        with SQLiteStore(tmp_path) as store:
            runtime = EngineTools(registry, lambda session, definition: "allow")
            host = Host(EngineProvider(RuntimeAdapter(provider, model)))
            host.tools = runtime.definitions()
            harness = Harness(store, host, runtime)
            sid = harness.create()
            await harness.sessions.enqueue(sid, QueuedInput({"text": "Read the file."}))
            run = await harness.engine.serve_one()
            assert run.status == "completed", run.error
            [feedback] = [
                m for m in store.query.list_messages(sid).messages if m.role == "tool_result"
            ]
            [block] = feedback.content
            assert ("outcome is unknown" in block["result"]["content"]) == unknown
            with store._db.transaction() as db:
                assert db.execute("SELECT status FROM tool_calls").fetchone()[0] == (
                    "unknown_outcome" if unknown else "failed"
                )
                assert (
                    db.execute(
                        "SELECT count(*) FROM tool_calls WHERE started_at IS NOT NULL"
                    ).fetchone()[0]
                    == len(session.calls)
                    == 1
                )
                assert db.execute("SELECT count(*) FROM tool_outcomes").fetchone()[0] == 0
        assert any(str(error) in entry.message for entry in manager.diagnostics("fs"))
        session.call_error = None
        assert (await tool.execute(invocation)).content == "ok"
        assert len(session.calls) == 2 and factory.open_count == 1
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_idle_transport_disconnect_reconnects_without_waiting_for_health_ping() -> None:
    factory = FakeFactory(
        FakeSession(tools=[_remote_tool()]),
        FakeSession(tools=[_remote_tool()]),
    )
    registry = ToolRegistry()
    manager = MCPManager(registry=registry, client_factory=factory)
    manager.configure(_config(health_check_interval_seconds=3600))
    await manager.start("fs")

    factory.connection_lost("MCP session transport failed: connection closed")
    await wait_until(
        lambda: factory.open_count == 2 and manager.get("fs").status == "connected",
        description="MCP reconnect after idle transport loss",
    )

    assert factory.open_count == 2
    assert manager.get("fs").status == "connected"
    assert registry.names() == ["fs__read"]
    assert any("connection closed" in item.message for item in manager.diagnostics("fs"))
    await manager.close()


@pytest.mark.asyncio
async def test_failures_and_diagnostics_redact_resolved_credentials() -> None:
    secret = "top-secret-token"
    manager = MCPManager(
        client_factory=FakeFactory(
            FakeSession(initialize_error=ConnectionError(f"rejected {secret}"))
        )
    )
    manager.configure(
        _config(
            auto_reconnect=False,
            credential_refs={"TOKEN": f"inline:{secret}"},
        )
    )

    record = await manager.start("fs")

    assert secret not in (record.error or "")
    assert "***" in (record.error or "")
    assert all(secret not in item.message for item in manager.diagnostics("fs"))


@pytest.mark.asyncio
async def test_tool_list_change_notification_atomically_refreshes_registry() -> None:
    session = FakeSession(tools=[_remote_tool()])
    factory = FakeFactory(session)
    registry = ToolRegistry()
    manager = MCPManager(registry=registry, client_factory=factory)
    manager.configure(_config())
    await manager.start("fs")

    session.tools = [_remote_tool("write")]
    factory.tools_changed()
    await wait_until(
        lambda: registry.names() == ["fs__write"], description="MCP tool registry refresh"
    )

    assert registry.names() == ["fs__write"]
    assert manager.get("fs").tool_names == ("fs__write",)
    await manager.close()


@pytest.mark.parametrize("restart", ["manual", "connection_lost"])
async def test_refresh_from_a_stopped_connection_cannot_replace_restarted_tools(
    monkeypatch, restart
):
    first = FakeSession(tools=[_remote_tool()])
    second = FakeSession(tools=[_remote_tool("new")])
    registry = ToolRegistry()
    factory = FakeFactory(first, second)
    manager = MCPManager(registry=registry, client_factory=factory)
    manager.configure(_config())
    release = asyncio.Event()

    async def delayed_page(cursor):
        await release.wait()
        return [_remote_tool("stale")], None

    async with MCPRuntimeResource(manager) as resource:
        await resource.start_server("fs")
        monkeypatch.setattr(first, "list_tools", delayed_page)
        # Start one refresh in discovery and a second waiting to use the same connection.
        refreshes = [
            asyncio.create_task(resource.refresh_server_tools("fs"), eager_start=True)
            for _ in range(2)
        ]
        try:
            if restart == "manual":
                await resource.restart_server("fs")
            else:
                factory.connection_lost("connection closed")
                await wait_until(
                    lambda: manager.get("fs").tool_names == ("fs__new",),
                    description="MCP reconnected with the new tools",
                )
        finally:
            release.set()
        results = await asyncio.gather(*refreshes, return_exceptions=True)
        assert all(isinstance(result, MCPDisconnectedError) for result in results)
        assert manager.get("fs").tool_names == ("fs__new",)
        assert registry.names() == ["fs__new"]


async def test_overlapping_refreshes_publish_the_latest_tool_list(monkeypatch):
    session = FakeSession()
    registry = ToolRegistry()
    manager = MCPManager(registry=registry, client_factory=FakeFactory(session))
    manager.configure(_config())
    release = asyncio.Event()

    async def list_tools(cursor):
        tools = session.tools
        if tools[0].name == "old":
            await release.wait()
        return tools, None

    async with MCPRuntimeResource(manager) as resource:
        await resource.start_server("fs")
        monkeypatch.setattr(session, "list_tools", list_tools)
        session.tools = [_remote_tool("old")]
        first = asyncio.create_task(resource.refresh_server_tools("fs"), eager_start=True)
        session.tools = [_remote_tool("new")]
        second = asyncio.create_task(resource.refresh_server_tools("fs"), eager_start=True)
        release.set()
        _, refreshed = await asyncio.gather(first, second)
        assert refreshed.tool_names == ("fs__new",)
        assert registry.names() == ["fs__new"]
        assert manager.get("fs").tool_names == refreshed.tool_names
    assert registry.names() == []


@pytest.mark.asyncio
async def test_remote_tool_call_cooperates_with_cancellation() -> None:
    session = FakeSession(tools=[_remote_tool()], call_gate=asyncio.Event())
    registry = ToolRegistry()
    manager = MCPManager(registry=registry, client_factory=FakeFactory(session))
    manager.configure(_config())
    await manager.start("fs")
    context = ToolExecutionContext()
    invocation = ToolInvocation(
        session_id="session",
        run_id="run",
        tool_name="fs__read",
        arguments={"path": "README.md"},
    )
    execution = asyncio.create_task(invoke_native(registry, invocation, context=context))
    try:
        await asyncio.wait_for(session.call_started.wait(), 30)
        execution.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(execution, 30)
        assert context.is_aborted
    finally:
        assert session.call_gate is not None
        session.call_gate.set()
        execution.cancel()
        await asyncio.gather(execution, return_exceptions=True)
        await manager.close()
    assert len(session.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("with_registry", [True, False])
async def test_invalid_discovered_schema_fails_without_partial_registration(with_registry) -> None:
    invalid = _remote_tool().model_copy(update={"input_schema": {"type": "unknown"}})
    registry = ToolRegistry() if with_registry else None
    manager = MCPManager(
        registry=registry,
        client_factory=FakeFactory(FakeSession(tools=[_remote_tool("valid"), invalid])),
    )
    manager.configure(_config(auto_reconnect=False))

    record = await manager.start("fs")

    assert record.status == "failed"
    assert "invalid parameters_schema" in (record.error or "")
    assert record.tool_names == ()
    if registry is not None:
        assert registry.names() == []


def test_register_tools_marks_tools_with_server_id() -> None:
    manager = MCPManager()
    manager.configure(_config())
    registry = ToolRegistry()

    def handler(invocation: ToolInvocation, context) -> ToolResult:
        return ToolResult(
            tool_call_id=invocation.tool_call_id,
            tool_name=invocation.tool_name,
            content="ok",
        )

    registered = manager.register_tools(
        server_id="fs",
        registry=registry,
        tools=[
            Tool(
                definition=ToolDefinition(name="mcp_read", description="Read through MCP."),
                handler=handler,
            )
        ],
    )

    assert registered == ["mcp_read"]
    assert registry.get("mcp_read").definition.metadata["mcp_server_id"] == "fs"
