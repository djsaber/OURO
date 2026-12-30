"""Run controls operate on the same engine and durable calls as a submitting client."""

import asyncio
import os
import sys
from contextlib import asynccontextmanager, closing
from pathlib import Path

import pytest

from ouro.bootstrap import build_engine
from ouro.cli.commands.approvals import control_run
from ouro.kernel.ports.provider import ProviderStreamEvent
from ouro.mcp import MCPConfigStore, MCPServerConfigUpdate
from ouro.server.discovery import Endpoint, publish
from ouro.server.http import EngineServer
from tests.app.support import Script
from tests.app.test_engine import call, reply
from tests.app.test_engine_extensions import session
from tests.cli.engine_host import wait_for_mcp_connected


@asynccontextmanager
async def host(home, script):
    async with build_engine(home, providers={"default": lambda _: script}) as engine:
        async with EngineServer(engine) as server:
            publish(
                home / "engine.json",
                Endpoint(os.getpid(), "127.0.0.1", server.port, server.token, ""),
            )
            yield engine


async def wait_for_approval(engine, sid):
    async with asyncio.timeout(10):
        with engine.sessions.observe(sid) as updates:
            while True:
                event = await updates.get()
                if event.payload.get("status") == "suspended":
                    assert event.payload.get("reason") == "approval"
                    return event.run_id


@pytest.mark.parametrize("action", ["approve", "modify", "reject", "abort"])
async def test_control_pending_write(tmp_path, capsys, action):
    target = tmp_path / "result.txt"
    arguments = {"path": str(target), "content": "approved"}
    script = Script([call("Write", arguments), ProviderStreamEvent("done")], reply("Done."))
    async with host(tmp_path, script) as engine:
        sid = await session(engine, "Write the file.", approval_mode="ask", workspace=str(tmp_path))
        rid = await wait_for_approval(engine, sid)
        code = await control_run(
            "approve" if action == "modify" else action,
            sid,
            run_id=rid,
            home=tmp_path,
            arguments=arguments | {"content": "modified"} if action == "modify" else None,
            reason="User rejected"
            if action == "reject"
            else "User aborted"
            if action == "abort"
            else None,
        )
        assert code == 0
        run = engine.sessions.query.get_run(sid, rid)
        output = capsys.readouterr().out
        if action == "abort":
            assert run.termination_reason == "aborted" and run.error == "User aborted"
            assert "Run aborted" in output and not target.exists()
        else:
            assert run.status == "completed" and "Done." in output
            if action == "reject":
                assert not target.exists()
                assert "User rejected" in str(script.requests[-1].frames)
            else:
                assert target.read_text(encoding="utf8") == (
                    "modified" if action == "modify" else "approved"
                )


async def test_approve_without_active_run(tmp_path, capsys):
    from ouro.kernel.session import SessionMeta, SessionUiMeta

    async with host(tmp_path, Script()) as engine:
        sid = engine.sessions.create(SessionMeta(), SessionUiMeta()).meta.session_id
        assert await control_run("approve", sid, home=tmp_path) == 1
        assert "no active run" in capsys.readouterr().err


async def test_approve_while_mcp_reconnects_in_background(tmp_path, monkeypatch):
    from ouro.mcp.sdk import SDKMCPClientSession

    path = Path(__file__).parents[1] / "mcp/fixtures/echo_server.py"
    config = MCPConfigStore(tmp_path).update(
        None,
        MCPServerConfigUpdate(
            name="Echo",
            command=sys.executable,
            args=[str(path), "--transport", "stdio"],
            auto_start=True,
        ),
    )
    name = config.server_id + "__echo"
    script = Script(
        [call(name, {"value": "approved MCP"}), ProviderStreamEvent("done")],
        reply("MCP approval resumed."),
    )
    async with host(tmp_path, script) as engine:
        await wait_for_mcp_connected(engine, config.server_id)
        sid = await session(engine, "Use Echo.", approval_mode="ask")
        rid = await wait_for_approval(engine, sid)

    # Keep the tool unavailable until approval completes, even on a fast restart.
    reconnecting = asyncio.Event()
    resume = asyncio.Event()
    initialize = SDKMCPClientSession.initialize

    async def paused_initialize(client):
        reconnecting.set()
        await resume.wait()
        return await initialize(client)

    monkeypatch.setattr(SDKMCPClientSession, "initialize", paused_initialize)
    async with host(tmp_path, script) as engine:
        await asyncio.wait_for(reconnecting.wait(), timeout=30)
        with closing(engine.plugins.host.snapshot()) as snap:
            assert name not in snap.tools and "Write" in snap.tools
        async with asyncio.timeout(15):
            assert await control_run("approve", sid, run_id=rid, home=tmp_path) == 0
        resume.set()
        await wait_for_mcp_connected(engine, config.server_id)
        messages = engine.sessions.query.list_messages(sid).messages
        [block] = next(m.content for m in messages if m.role == "tool_result")
        assert block["name"] == name and block["is_error"] is True
        assert f"unknown tool: {name}" in str(block["result"])
        assert messages[-1].content == "MCP approval resumed."
