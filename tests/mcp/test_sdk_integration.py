from __future__ import annotations

import asyncio
import socket
import sys
from pathlib import Path

import pytest

from ouro.mcp import MCPManager, MCPServerConfig
from ouro.tools import ToolInvocation, ToolRegistry, ToolResult

SERVER_SCRIPT = Path(__file__).parent / "fixtures" / "echo_server.py"


@pytest.mark.asyncio
async def test_stdio_server_full_lifecycle() -> None:
    registry = ToolRegistry()
    manager = MCPManager(registry=registry)
    manager.configure(
        MCPServerConfig(
            server_id="stdio",
            name="Stdio integration",
            command=sys.executable,
            args=[str(SERVER_SCRIPT), "--transport", "stdio"],
            # Give one cold server process the default initialization timeout.
            auto_reconnect=False,
        )
    )

    connected = await manager.start("stdio")
    assert connected.status == "connected", connected.error
    assert registry.names() == ["stdio__echo"]

    result = await registry.get("stdio__echo").execute(
        ToolInvocation(
            session_id="session",
            run_id="run",
            tool_name="stdio__echo",
            arguments={"value": "hello"},
        )
    )
    assert isinstance(result, ToolResult)
    assert result.is_error is False
    assert result.structured == {"value": "hello"}

    await manager.close()
    assert manager.get("stdio").status == "stopped"
    assert registry.names() == []


@pytest.mark.asyncio
async def test_streamable_http_server_full_lifecycle() -> None:
    port = _unused_tcp_port()
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        str(SERVER_SCRIPT),
        "--transport",
        "http",
        "--port",
        str(port),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    registry = ToolRegistry()
    manager = MCPManager(registry=registry)
    manager.configure(
        MCPServerConfig(
            server_id="http",
            name="HTTP integration",
            transport="http",
            url=f"http://127.0.0.1:{port}/mcp",
            timeout_seconds=2,
            max_reconnect_attempts=10,
            reconnect_backoff_seconds=0.05,
        )
    )
    try:
        connected = await manager.start("http")
        assert connected.status == "connected", connected.error
        result = await registry.get("http__echo").execute(
            ToolInvocation(
                session_id="session",
                run_id="run",
                tool_name="http__echo",
                arguments={"value": "hello"},
            )
        )
        assert isinstance(result, ToolResult)
        assert result.structured == {"value": "hello"}
        await manager.close()
        assert registry.names() == []
    finally:
        if manager.get("http").status != "stopped":
            await manager.close()
        if process.returncode is None:
            process.terminate()
            await asyncio.wait_for(process.wait(), timeout=5)


@pytest.mark.asyncio
async def test_legacy_sse_server_remains_usable_while_interactive_host_is_idle() -> None:
    port = _unused_tcp_port()
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        str(SERVER_SCRIPT),
        "--transport",
        "sse",
        "--port",
        str(port),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    registry = ToolRegistry()
    manager = MCPManager(registry=registry)
    manager.configure(
        MCPServerConfig(
            server_id="sse",
            name="Legacy SSE integration",
            transport="sse",
            url=f"http://127.0.0.1:{port}/sse",
            timeout_seconds=2,
            max_reconnect_attempts=10,
            reconnect_backoff_seconds=0.05,
        )
    )
    try:
        connected = await manager.start("sse")
        assert connected.status == "connected", connected.error

        # Leave the stream idle past a request deadline, before the first health ping.
        await asyncio.sleep(connected.config.timeout_seconds * 1.5)

        result = await registry.get("sse__echo").execute(
            ToolInvocation(
                session_id="session",
                run_id="run",
                tool_name="sse__echo",
                arguments={"value": "still connected"},
            )
        )
        assert isinstance(result, ToolResult)
        assert result.structured == {"value": "still connected"}
        assert manager.get("sse").reconnect_count == connected.reconnect_count
    finally:
        await manager.close()
        if process.returncode is None:
            process.terminate()
            await asyncio.wait_for(process.wait(), timeout=5)


def _unused_tcp_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


async def test_model_batch_preserves_builtin_plugin_and_stdio_result_ownership(tmp_path):
    from contextlib import closing

    from ouro.bootstrap import build_engine
    from ouro.kernel.ports.provider import ProviderStreamEvent
    from ouro.kernel.session import QueuedInput, SessionMeta, SessionUiMeta
    from tests.app.support import Script
    from tests.app.test_engine import call, reply

    note = tmp_path / "note.txt"
    note.write_text("local content", encoding="utf-8")
    provider = Script()
    async with build_engine(tmp_path, providers={"default": lambda _: provider}) as engine:
        mcp = engine.settings.mcp
        config = await mcp.save(
            None,
            {
                "name": "Stdio",
                "command": sys.executable,
                "args": [str(SERVER_SCRIPT), "--transport", "stdio"],
                "auto_start": False,
            },
        )
        connected = await mcp.control(config["server_id"], "start")
        assert connected["status"] == "connected", connected
        with closing(engine.plugins.host.snapshot()) as snapshot:
            [echo] = [name for name in snapshot.tools if name.endswith("__echo")]
            names = ("Read", "GetGoal", echo)
            bindings = [snapshot.tools[name].binding for name in names]
        arguments = ({"path": str(note)}, {}, {"value": "remote"})
        provider.rounds.extend(
            [
                [
                    *(call(n, a, i) for i, (n, a) in enumerate(zip(names, arguments, strict=True))),
                    ProviderStreamEvent("done"),
                ],
                reply("done"),
            ]
        )
        session = await engine.sessions.create_with_input(
            SessionMeta(approval_mode="full_auto", workspace=str(tmp_path)),
            SessionUiMeta(),
            QueuedInput({"text": "Read the note, get the goal and echo."}),
        )
        run = await engine.serve_one()
        assert run and run.status == "completed", run
        messages = engine.sessions.query.list_messages(session.meta.session_id).messages
        [frame] = [m for m in messages if m.role == "assistant" and isinstance(m.content, list)]
        view = engine.runs.pipeline.tools.history.list_calls(
            session.meta.session_id, run.run_id, frame.message_id
        )
        assert [c.authority.binding for c in view.calls] == bindings
        assert all("admission" not in b for b in frame.content)
        assert [c.status for c in view.calls] == ["completed"] * 3
        assert len({b["identity"] for b in bindings}) == 3
        receipts = [m for m in messages if m.role == "tool_result"]
        assert {m.turn_id for m in receipts} == {frame.turn_id}
        results = [m.content[0] for m in receipts]
        assert [r["tool_call_id"] for r in results] == ["call-0", "call-1", "call-2"]
        assert all(r["producer"] == "model" and r["started_at"] for r in results)
        assert [r["is_error"] for r in results] == [False, True, False]
        assert "local content" in str(results[0]["result"])
        assert "remote" in str(results[2]["result"])
