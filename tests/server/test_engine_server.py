import asyncio
import json
import os
import sqlite3
from contextlib import asynccontextmanager, closing
from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from ouro.bootstrap import build_engine
from ouro.cli.main import main
from ouro.kernel.errors import ConfigError, ConflictError, MissingRecordError
from ouro.kernel.message import MessageMeta, MessageRecord
from ouro.kernel.ports.provider import ProviderStreamEvent, ToolCallDelta
from ouro.kernel.run import RunRecord
from ouro.server.client import EngineClient
from ouro.server.discovery import (
    ENGINE_PROTOCOL,
    Endpoint,
    discover,
    publish,
    write_startup_error,
)
from ouro.server.http import EngineServer
from tests.app.support import ModelStub


class PausedProvider(ModelStub):
    def __init__(self):
        self.advance = asyncio.Event()
        self.finish = asyncio.Event()
        self.started = asyncio.Event()
        self.calls = 0
        self.requests = []

    async def stream(self, request):
        self.requests.append(request)
        self.calls += 1
        if self.calls == 1:
            yield ProviderStreamEvent("reasoning_delta", reasoning_content="Thinking")
            yield ProviderStreamEvent("text_delta", text="First")
            self.started.set()
            await self.advance.wait()
            yield ProviderStreamEvent("text_delta", text=" second")
            await self.finish.wait()
            yield ProviderStreamEvent("text_delta", text=" third")
        elif self.calls == 2:
            yield ProviderStreamEvent(
                "tool_call_delta",
                tool_call_delta=ToolCallDelta(
                    index=0, id_delta="goal", name_delta="GetGoal", arguments_delta="{}"
                ),
            )
        else:
            yield ProviderStreamEvent("text_delta", text="Approved")
        yield ProviderStreamEvent("done")


@asynccontextmanager
async def windows(home: Path, provider):
    async with build_engine(home, providers={"default": lambda _: provider}) as engine:
        async with EngineServer(engine, idle_timeout=0.12, concurrency=1) as server:
            address = Endpoint(os.getpid(), "127.0.0.1", server.port, server.token, "")
            async with EngineClient(address) as a, EngineClient(address) as b:
                yield engine, server, a, b


async def until(events, kind, **fields):
    async with asyncio.timeout(5):
        async for event in events:
            if event["kind"] == kind and all(
                event["payload"].get(k) == v for k, v in fields.items()
            ):
                return event
    raise AssertionError("stream ended before expected event")


async def test_conversation_page_matches_message_and_run_responses(tmp_path):
    async with windows(tmp_path, PausedProvider()) as (engine, _, client, _):
        sid = (await client.request("POST", "/v1/sessions"))["meta"]["session_id"]
        run = engine.sessions.ledger.start_run(
            sid,
            RunRecord(sid, 0),
            consumed_input_ids=(),
            messages=(
                MessageRecord(
                    "user",
                    "你好",
                    meta=MessageMeta(semantic_tag="note", semantic_attributes={"tag": "雪"}),
                ),
            ),
        )
        engine.sessions.ledger.finish_run(sid, run.transition("completed"))
        url = f"/v1/sessions/{sid}"
        page = await client.request("GET", url + "/messages?view=conversation")
        assert page["history"] == await client.request("GET", url + "/messages")
        assert page["runs"] == [await client.request("GET", url + "/runs/" + run.run_id)]
        assert page["history"]["messages"][0]["meta"]["semantic_attributes"] == {"tag": "雪"}


async def test_second_window_attaches_to_live_buffer_and_approves(tmp_path):
    from ouro.config.runtime import RuntimeSettingsResolver

    RuntimeSettingsResolver(tmp_path).update_permissions(tool_policy=("goal:GetGoal", "ask"))
    provider = PausedProvider()
    async with windows(tmp_path, provider) as (engine, server, a, b):
        sid = (await a.request("POST", "/v1/sessions", approval_mode="ask"))["meta"]["session_id"]
        url = "/v1/sessions/" + sid
        async with a.stream(sid) as first:
            assert (await anext(first))["kind"] == "snapshot"
            await a.request("POST", url + "/inputs", payload={"text": "Begin."})
            await until(first, "text_delta", text="First")
            async with b.stream(sid) as second:
                snapshot = await anext(second)
                assert snapshot["payload"]["stream"]["text"] == "First"
                assert snapshot["payload"]["stream"]["reasoning"] == "Thinking"
                assert snapshot["payload"]["status"] == "running"
                provider.advance.set()
                assert (await until(second, "text_delta"))["payload"]["text"] == " second"
                await until(first, "text_delta", text=" second")
                provider.finish.set()
                await until(first, "state", status="idle")
                await a.request("POST", url + "/inputs", payload={"text": "Use the tool."})
                await until(first, "state", status="suspended")
            async with b.stream(sid) as second:
                head = await anext(second)
                [tool] = head["payload"]["tools"]
                assert tool["status"] == "waiting_approval"
                [pending] = (await a.request("GET", url + "/runs/" + head["run_id"] + "/tools"))[
                    "calls"
                ]
                assert pending["wait_id"] == tool["wait_id"] and pending["wait_id"]
                assert "_host" not in (pending["interaction"] or {})
                for stale in (None, "older"):
                    with pytest.raises(ConflictError):
                        await a.request(
                            "POST",
                            url + "/interactions/goal/resolve",
                            run_id=head["run_id"],
                            batch_id=tool["batch_id"],
                            attempt=tool["attempt"],
                            wait_id=stale,
                            answer={"approved": True},
                        )
                await b.request(
                    "POST",
                    url + "/interactions/goal/resolve",
                    run_id=head["run_id"],
                    batch_id=tool["batch_id"],
                    attempt=tool["attempt"],
                    wait_id=tool["wait_id"],
                    answer={"approved": True},
                )
                await until(first, "state", status="idle")
                assert (await a.request("GET", url + "/messages"))["messages"][-1][
                    "content"
                ] == "Approved"
        assert engine.busy is False
        await asyncio.wait_for(server.wait_idle(), 2)


async def test_disconnect_keeps_run_alive_and_other_window_can_abort(tmp_path):
    provider = PausedProvider()
    async with windows(tmp_path, provider) as (engine, server, a, b):
        sid = (await a.request("POST", "/v1/sessions", input={"text": "Begin"}))["meta"][
            "session_id"
        ]
        await asyncio.wait_for(provider.started.wait(), 5)
        async with a.stream(sid) as first:
            rid = (await anext(first))["run_id"]
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(server.wait_idle(), 0.25)
        async with a.stream(sid) as watching, b.stream(sid) as second:
            assert (await anext(watching))["run_id"] == rid
            assert (await anext(second))["payload"]["stream"]["text"] == "First"
            ended = await b.request("POST", f"/v1/sessions/{sid}/runs/{rid}/abort")
            assert ended["termination_reason"] == "aborted"
            await until(watching, "state", status="idle")
            await until(second, "state", status="idle")
        again = (await a.request("POST", "/v1/sessions", input={"text": "Next"}))["meta"][
            "session_id"
        ]
        async with a.stream(again) as stream:
            while (await asyncio.wait_for(anext(stream), 5))["payload"].get("status") not in {
                "idle",
                "suspended",
            }:
                pass
        await asyncio.wait_for(server.wait_idle(), 2)


async def test_discovery_rejects_incompatible_running_engine_immediately(tmp_path):
    async def legacy_health(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        body = b'{"ok":true,"protocol":8}'
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
            + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
            + body
        )
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    async with await asyncio.start_server(legacy_health, "127.0.0.1", 0) as legacy:
        port = legacy.sockets[0].getsockname()[1]
        publish(tmp_path / "engine.json", Endpoint(424242, "127.0.0.1", port, "legacy-token", ""))
        with pytest.raises(ConfigError, match="incompatible local OURO engine.*424242"):
            await asyncio.wait_for(discover(tmp_path), timeout=2)


async def test_revoke_requires_a_tool_identity_and_reports_missing_grants(tmp_path):
    async with windows(tmp_path, PausedProvider()) as (_, _, client, _):
        saved = await client.request("POST", "/v1/sessions", workspace=str(tmp_path))
        url = f"/v1/sessions/{saved['meta']['session_id']}/approvals/revoke"
        for value in ("", "  \t", None):
            with pytest.raises(ValueError, match="identity"):
                await client.request("POST", url, identity=value)
        assert await client.request("POST", url, identity="missing") == {"revoked": False}


async def test_invalid_session_workspace_does_not_default_to_engine_directory(tmp_path):
    async with windows(tmp_path, PausedProvider()) as (_, _, client, _):
        url = "/v1/sessions"
        saved = await client.request("POST", url, workspace=str(tmp_path))
        target = url + "/" + saved["meta"]["session_id"]
        for value in ("", "  "):
            with pytest.raises(ValueError, match="workspace"):
                await client.request("POST", url, workspace=value, approval_mode="review")
            with pytest.raises(ValueError, match="workspace"):
                await client.request("PATCH", target + "/meta", workspace=value)
        assert (await client.request("GET", target))["meta"]["workspace"] == str(tmp_path)


async def test_discovery_ignores_stale_startup_error(tmp_path, monkeypatch):
    from unittest.mock import Mock

    write_startup_error(tmp_path, ConfigError("old password=hidden"))
    path = tmp_path / "engine.error"
    assert "hidden" not in path.read_text("utf8")

    def launch(*args, **kwargs):
        assert not path.exists()
        child = Mock()
        child.poll.return_value = 1
        return child

    monkeypatch.setattr("ouro.server.discovery.subprocess.Popen", launch)
    with pytest.raises(RuntimeError, match="^local engine exited during startup$"):
        await discover(tmp_path)


def test_cli_preserves_engine_startup_config_error(tmp_path, capsys):
    (tmp_path / "config").mkdir(exist_ok=True)
    (tmp_path / "config" / "mcp.json").write_text(
        json.dumps(
            {
                "mcp": {
                    "servers": {
                        "broken": {"name": "Broken", "transport": "invalid", "command": "fake"}
                    }
                }
            }
        )
    )
    assert main(["run", "--home", str(tmp_path), "--json", "hello"]) == 2
    result = json.loads(capsys.readouterr().out)
    assert result["error_type"] == "ConfigError"
    assert "transport" in result["error"]
    assert not (tmp_path / "engine.error").exists()


async def test_discovery_surfaces_child_engine_startup_error(tmp_path):
    database = tmp_path / "ouro.db"
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute("CREATE TABLE legacy (id INTEGER)")
        connection.execute("PRAGMA application_id=1330991695")
        connection.execute("PRAGMA user_version=10")
    before = database.read_bytes()
    with pytest.raises(
        RuntimeError,
        match=r"local engine exited during startup: unrecognized ouro\.db format "
        r"\(schema version 10, expected 15",
    ):
        await discover(tmp_path, idle_timeout=1)
    assert database.read_bytes() == before
    assert not (tmp_path / "engine.error").exists()


async def test_auto_start_single_owner_authentication_and_idle_exit(tmp_path):
    (tmp_path / "engine.json").write_text('{"stale":true}')
    a, b = await asyncio.gather(*(discover(tmp_path, idle_timeout=1) for _ in range(2)))
    assert a == b
    assert len(bytes.fromhex(a.token)) == 32 and a.pid != os.getpid()
    async with httpx.AsyncClient(trust_env=False) as client:
        assert (await client.get(a.url + "/health")).status_code == 401
        assert (await client.get(a.url + "/health", headers=a.headers)).status_code == 200
    if os.name != "nt":
        assert (tmp_path / "engine.json").stat().st_mode & 0o777 == 0o600
    async with asyncio.timeout(8):
        while (tmp_path / "engine.json").exists():
            await asyncio.sleep(0.05)


async def test_tree_removal_stops_running_provider_and_closes_window_view(tmp_path):
    from ouro.kernel.errors import MissingRecordError

    provider = PausedProvider()
    async with windows(tmp_path, provider) as (_, _, first, second):
        response = await first.request("POST", "/v1/sessions", input={"text": "Working"})
        sid = response["meta"]["session_id"]
        base = "/v1/sessions/" + sid
        await asyncio.wait_for(provider.started.wait(), timeout=5)
        async with first.stream(sid) as stream:
            head = await anext(stream)
            assert head["payload"]["status"] == "running"
            scope = await second.request("GET", base + "/tree-members")
            result = await second.request("POST", base + "/trash", confirmed=scope["members"])
            assert result["session_ids"] == [sid]
            await until(stream, "removed", trash_id=result["trash_id"])
        with pytest.raises(MissingRecordError):
            await second.request("GET", base)


async def test_cached_client_can_open_a_window_after_the_engine_exits(tmp_path):
    async with await EngineClient.connect(tmp_path, idle_timeout=0.3) as client:
        created = await client.request("POST", "/v1/sessions")
        sid = created["meta"]["session_id"]
        first_token = client.endpoint.token
        async with asyncio.timeout(10):
            while (tmp_path / "engine.json").exists():
                await asyncio.sleep(0.025)
        async with client.stream(sid) as events:
            assert (await anext(events))["kind"] == "snapshot"
        assert client.endpoint.token != first_token
        assert (await client.request("GET", "/v1/sessions/" + sid))["meta"]["session_id"] == sid


async def test_lost_response_header_reopens_reads_without_replaying_writes(tmp_path):
    requests = []

    async def drop_response(reader, writer):
        header = await reader.readuntil(b"\r\n\r\n")
        requests.append(header.split(b" ", 1)[0])
        writer.close()
        await writer.wait_closed()

    async with windows(tmp_path, PausedProvider()) as (_, _, live, _):
        publish(tmp_path / "engine.json", live.endpoint)
        async with await asyncio.start_server(drop_response, "127.0.0.1", 0) as stale:
            expired = replace(live.endpoint, port=stale.sockets[0].getsockname()[1])
            async with EngineClient(expired, home=tmp_path) as client:
                with pytest.raises(ConnectionError):
                    await client.request("POST", "/v1/sessions")
                assert client.endpoint == expired
                assert await client.request("GET", "/health") == {
                    "ok": True,
                    "protocol": ENGINE_PROTOCOL,
                }
                assert client.endpoint == live.endpoint
        assert requests == [b"POST", b"GET"]


async def test_large_resource_selection_skips_unrelated_files(tmp_path):
    from io import BytesIO

    async with windows(tmp_path, PausedProvider()) as (engine, _, client, _):
        sid = (await client.request("POST", "/v1/sessions"))["meta"]["session_id"]
        unused, first, last = (
            engine.sessions.resources.put(sid, BytesIO(b"data"), name=name, media_type="text/plain")
            for name in ("unused", "first", "last")
        )
        (tmp_path / "resources" / sid / unused.resource_id / unused.name).unlink()
        missing = tuple(f"res_{index:032x}" for index in range(2000))
        ids = (first.resource_id, *missing, last.resource_id)
        assert await client.resource_names(sid, ids) == {
            first.resource_id: "first",
            last.resource_id: "last",
        }


@pytest.mark.parametrize("at_open", [False, True])
async def test_missing_resource_returns_not_found_before_download(tmp_path, monkeypatch, at_open):
    from io import BytesIO
    from threading import get_ident

    async with windows(tmp_path, PausedProvider()) as (engine, _, client, _):
        sid = (await client.request("POST", "/v1/sessions"))["meta"]["session_id"]
        resources = engine.sessions.resources
        ref = resources.put(sid, BytesIO(b"data"), name="file", media_type="text/plain")
        path = tmp_path / "resources" / sid / ref.resource_id / ref.name
        if at_open:
            original = resources.open
            loop_thread = get_ident()

            def disappear(*args):
                assert get_ident() != loop_thread
                path.unlink()
                return original(*args)

            monkeypatch.setattr(resources, "open", disappear)
        else:
            path.unlink()
        target = BytesIO()
        with pytest.raises(MissingRecordError, match=ref.resource_id):
            await client.download_resource(sid, ref.resource_id, target, size=ref.size)
        assert not target.getvalue()
        with pytest.raises(MissingRecordError, match=ref.resource_id):
            await client.resource_names(sid, (ref.resource_id,))


async def test_welcome_upload_is_admitted_with_the_first_input(tmp_path):
    from io import BytesIO

    from ouro.adapters.sqlite import SQLiteStore

    provider = PausedProvider()
    async with windows(tmp_path, provider) as (_, _, client, _):
        with SQLiteStore(tmp_path) as store:
            ref = store.resources.put(
                "draft",
                BytesIO(b"transcript notes"),
                name="notes.txt",
                media_type="text/plain",
                prepared=True,
            )
        session = await client.request(
            "POST",
            "/v1/sessions",
            session_id="draft",
            input={"text": "Read the file", "resource_ids": [ref.resource_id]},
        )
        assert session["meta"]["session_id"] == "draft"
        await asyncio.wait_for(provider.started.wait(), 5)
        msgs = (await client.request("GET", "/v1/sessions/draft/messages"))["messages"]
        assert msgs[0]["resource_ids"] == [ref.resource_id]
        assert "notes.txt" in msgs[0]["content"][-1]["text"]
        receipt = provider.requests[0].frames[0].messages[0]
        assert receipt.message_id == msgs[0]["message_id"]
        assert "transcript notes" in receipt.text
        assert str(tmp_path / "resources" / "draft" / ref.resource_id / ref.name) in receipt.text
        provider.advance.set()
        provider.finish.set()


async def test_catalog_removal_preserves_unreadable_text_and_binary_columns(tmp_path):
    from ouro.tui.runtime.client import HostClient

    async with windows(tmp_path, PausedProvider()) as (_, _, client, _):
        created = await client.request("POST", "/v1/sessions")
        sid = created["meta"]["session_id"]
        good = await client.request("POST", "/v1/sessions", title="Healthy neighbor")
        neighbor = good["meta"]["session_id"]
        with closing(sqlite3.connect(tmp_path / "ouro.db", isolation_level=None)) as db:
            db.execute(
                "UPDATE sessions SET title=CAST(x'ff' AS TEXT),tags_json=x'80' WHERE session_id=?",
                (sid,),
            )
        host = HostClient(home=tmp_path, client=client)
        entries = {entry.session_id: entry for entry in await host.sessions.list_sessions()}
        assert (
            entries[neighbor].title == "Healthy neighbor"
            and entries[neighbor].catalog_error is None
        )
        issue = entries[sid]
        assert issue.kind == "primary" and issue.catalog_error is not None
        assert issue.root_session_id == sid and "title" in issue.catalog_error
        assert await client.tree_members(sid, from_catalog=True) == (sid,)
        await client.request(
            "POST", f"/v1/sessions/{sid}/trash", from_catalog=True, confirmed=[sid]
        )
        remaining = {entry.session_id for entry in await host.sessions.list_sessions()}
        assert remaining == {neighbor}


async def test_task_editor_reads_shared_schedule_and_rejects_stale_writes(tmp_path):
    from ouro.kernel.errors import ConflictError
    from ouro.tui.runtime.decoders import read_task

    async with windows(tmp_path, PausedProvider()) as (_, _, a, b):
        target = {
            "kind": "agent",
            "model": "default",
            "workspace": str(tmp_path),
            "prompt": "Read this",
        }
        saved = await a.request(
            "POST",
            "/v1/tasks",
            target=target,
            schedule={"frequency": "daily", "starts_at": "2099-01-01T00:00:00+00:00"},
        )
        task = read_task(saved)
        url = "/v1/tasks/" + task.task_id
        assert task.title == "Read this"
        assert task.revision == saved["revision"]
        assert (await b.request("GET", "/v1/tasks?limit=1&offset=0")) == [saved]
        assert (await b.request("GET", "/v1/tasks/counts"))["waiting"] == 1
        paused = await b.request("PATCH", url, revision=saved["revision"], enabled=False)
        assert read_task(paused).status == "paused"
        with pytest.raises(ConflictError):
            await a.request("DELETE", url, revision=saved["revision"])
        with pytest.raises(ConflictError):
            await a.request("POST", url + "/interrupt", execution_id="earlier-occurrence")
        assert (await a.request("GET", url)) == paused
        await b.request("DELETE", url, revision=paused["revision"])
        assert await a.request("GET", "/v1/tasks") == []


@pytest.mark.parametrize("workspace", ["", "   ", None, 42, "bad\x00path"])
async def test_task_invalid_workspace_rejected_before_create_or_update(tmp_path, workspace):
    schedule = {"frequency": "daily", "starts_at": "2099-01-01T00:00:00+00:00"}
    target = {"model": "default", "workspace": workspace, "prompt": "Read this"}
    async with windows(tmp_path, PausedProvider()) as (_, _, client, _):
        with pytest.raises(ValueError, match="workspace"):
            await client.request("POST", "/v1/tasks", target=target, schedule=schedule)
        assert await client.request("GET", "/v1/tasks") == []
        saved = await client.request(
            "POST", "/v1/tasks", target=target | {"workspace": "."}, schedule=schedule
        )
        assert saved["target"]["workspace"] == str(Path.cwd().resolve())
        url = "/v1/tasks/" + saved["task_id"]
        with pytest.raises(ValueError, match="workspace"):
            await client.request(
                "PATCH",
                url,
                revision=saved["revision"],
                configuration={"target": target, "schedule": schedule},
            )
        assert await client.request("GET", url) == saved


async def test_mcp_status_and_edits_are_shared_across_windows(tmp_path):
    async with windows(tmp_path, PausedProvider()) as (_, server, a, b):
        async with a.events("/v1/mcp/stream") as changes:
            assert await anext(changes) == {"servers": []}
            sid = await b.request(
                "POST",
                "/v1/mcp",
                update={
                    "name": "Review",
                    "transport": "stdio",
                    "command": "example",
                    "auto_start": False,
                    "env": {"API_KEY": "private"},
                },
            )
            rows = (await asyncio.wait_for(anext(changes), 2))["servers"]
            assert rows == await b.request("GET", "/v1/mcp")
            assert rows == [
                {
                    "server_id": sid,
                    "name": "Review",
                    "transport": "stdio",
                    "status": "configured",
                    "tool_count": 0,
                    "error": None,
                }
            ]
            await b.request("POST", "/v1/mcp", server_id=sid, update={"enabled": False})
            assert (await asyncio.wait_for(anext(changes), 2))["servers"][0]["status"] == "disabled"
            await b.request("DELETE", f"/v1/mcp/{sid}")
            async with asyncio.timeout(2):
                while (await anext(changes))["servers"]:
                    pass
        await asyncio.wait_for(server.wait_idle(), 2)


async def test_cli_mcp_edits_reach_attached_windows(tmp_path, capsys):
    common = ["--home", str(tmp_path), "--json"]
    create = ["mcp", "set", "team", "--command", "example", "--no-auto-start", *common]
    assert await asyncio.to_thread(main, create) == 0
    assert not (tmp_path / "engine.json").exists()
    capsys.readouterr()
    async with await EngineClient.connect(tmp_path, idle_timeout=0.3) as client:
        async with client.events("/v1/mcp/stream") as changes:
            row = (await anext(changes))["servers"][0]
            assert row["name"] == "team"
            rename = ["mcp", "set", "team", "--name", "review", *common]
            code = await asyncio.to_thread(main, rename)
            assert code == 0
            assert row["server_id"] not in capsys.readouterr().out
            async with asyncio.timeout(5):
                while (updates := (await anext(changes))["servers"])[0]["name"] != "review":
                    pass
            assert updates[0]["server_id"] == row["server_id"]
            assert await asyncio.to_thread(main, ["mcp", "remove", "review", *common]) == 0
            async with asyncio.timeout(5):
                while (await anext(changes))["servers"]:
                    pass
    async with asyncio.timeout(5):
        while (tmp_path / "engine.json").exists():
            await asyncio.sleep(0.05)


async def test_skill_catalog_reads_query_and_patch_reads_json(tmp_path):
    from urllib.parse import urlencode

    workspace = tmp_path / "work + & 中文"
    doc = workspace / ".agents/skills/demo/SKILL.md"
    doc.parent.mkdir(parents=True)
    doc.write_text("---\nname: demo\ndescription: Example.\n---\n", encoding="utf-8")
    async with windows(tmp_path, PausedProvider()) as (_, _, client, _):
        query = {"workspace": str(workspace)}
        url = "/v1/skills?"
        catalog = await client.request("GET", url + urlencode(query))
        [skill] = [s for s in catalog["skills"] if s["name"] == "demo"]
        identity = skill["identity"]
        await client.request("PATCH", "/v1/skills", **query, identity=identity, enabled=False)
        query["scope"] = identity["scope"]
        scoped = url + urlencode(query)
        assert not (await client.request("GET", scoped))["skills"]
        assert not (await client.request("GET", scoped + "&include_disabled=false"))["skills"]
        catalog = await client.request("GET", scoped + "&include_disabled=true")
        assert [s["scope"] for s in catalog["roots"]] == [identity["scope"]]
        assert catalog["skills"] == [skill | {"enabled": False}]


async def test_skill_preference_applies_to_attached_windows_and_model_context(tmp_path):
    from ouro.config.runtime import RuntimeSettingsResolver
    from ouro.kernel.skill import SkillPackageId

    example = Path(__file__).resolve().parents[2] / "examples/plugins/configuration-playground"
    async with windows(tmp_path, PausedProvider()) as (engine, _, first, second):
        await engine.plugins.install(example, "example.settings")
        await engine.plugins.configure(
            "example.settings",
            enabled=True,
            config={"label": "Guide", "mode": "basic"},
            credentials={"example_key": {"type": "inline", "value": "test-key"}},
        )
        declarations = await first.declared_skills()
        assert declarations == await second.declared_skills()
        (guide,) = [s for s in declarations if s.owner_id == "example.settings"]
        assert guide.name == "configuration-guide"
        assert guide.location in {s.location for s in engine.settings.skills()}
        scope = SkillPackageId(scope="plugin:example.settings", folder=guide.name)
        preferences = RuntimeSettingsResolver(tmp_path)
        preferences.set_package_enabled(scope, enabled=False)
        assert guide.location not in {s.location for s in engine.settings.skills()}
        assert guide in await second.declared_skills()
        preferences.set_package_enabled(scope, enabled=True)
        assert guide.location in {s.location for s in engine.settings.skills()}


async def test_delegation_owner_controls_work_across_windows_and_files_are_private(tmp_path):
    from ouro.kernel.errors import ConflictError

    class ChildProvider(ModelStub):
        def __init__(self):
            self.started = asyncio.Event()
            self.count = 0

        async def stream(self, request):
            self.count += 1
            if self.count == 2:
                self.started.set()
                await asyncio.Event().wait()
            yield ProviderStreamEvent("text_delta", text="Recorded response")
            yield ProviderStreamEvent("done")

    provider = ChildProvider()
    async with windows(tmp_path, provider) as (_, _, a, b), asyncio.timeout(15):
        root = await a.request("POST", "/v1/sessions", input={"text": "Begin"}, input_id="start")
        sid = root["meta"]["session_id"]
        run = (await a.follow_input(sid, "start"))["run"]
        sessions = f"/v1/sessions/{sid}"
        agents = f"/v1/agents/{sid}"
        async with a.stream(sid):
            source = tmp_path / "report.txt"
            source.write_bytes(b"private")
            ref = await a.request("POST", sessions + "/resources/import", path=str(source))
            assert await b.request("GET", sessions + "/resources") == [ref]
            with pytest.raises(ValueError, match="regular file"):
                await b.request("POST", sessions + "/resources/import", path=str(tmp_path))
            rid = ref["resource_id"]
            arguments = {"agent_id": "general", "task": "Review", "resource_refs": [rid]}
            spawn = {"run_id": run["run_id"], "request_id": "review", "arguments": arguments}
            link = await a.request("POST", agents + "/spawn", **spawn)
            await provider.started.wait()
            identity = link["delegation_id"]
            child = link["child_session_id"]
            url = f"/v1/delegations/{identity}"
            repeated = await b.request("POST", agents + "/spawn", **spawn)
            assert repeated["delegation_id"] == identity
            assert await b.request("GET", agents + "/handles?parent=" + sid) == [repeated]
            assert await b.request("GET", agents + "/handles?parent=" + child) == []
            assert await a.request("GET", agents + "/interactions") == []
            assert await a.request("GET", agents + "/navigation?run=unknown&call=unknown") is None
            child_path = tmp_path / "resources" / child / rid / source.name
            assert child_path.read_bytes() == b"private"
            child_path.write_bytes(b"annotated")
            assert (tmp_path / "resources" / sid / rid / source.name).read_bytes() == b"private"
            with pytest.raises(ValueError, match="primary"):
                await b.request("GET", f"/v1/agents/{child}/tree")
            with pytest.raises(ConflictError, match="primary"):
                await b.request("POST", f"/v1/agents/{child}/spawn", **spawn)
            with pytest.raises(ConflictError, match="arguments changed"):
                await b.request(
                    "POST",
                    agents + "/spawn",
                    **(spawn | {"arguments": arguments | {"task": "Other"}}),
                )
            with pytest.raises(ConflictError, match="interrupted"):
                await b.request("POST", url + "/close")
            await b.request("POST", url + "/interrupt", reason="Stopped by user")
            assert (await a.request("POST", url + "/wait"))["status"] == "aborted"
            assert (await a.request("GET", url))["terminal_status"] == "aborted"
            await a.request(
                "POST", url + "/send", mode="follow_up", message="Retry", request_id="again"
            )
            await b.request("POST", url + "/wait")
            assert (await a.request("GET", url))["final_text"] == "Recorded response"
            closed = await b.request("POST", url + "/close")
            assert closed["control_state"] == "closed"
            assert await a.request("POST", url + "/close") == closed
            with pytest.raises(ConflictError, match="unavailable"):
                await a.request(
                    "POST", url + "/send", mode="steer", message="More", request_id="later"
                )


async def test_rejected_spawn_preserves_an_empty_agent_tree(tmp_path):
    async with windows(tmp_path, PausedProvider()) as (_, _, a, b):
        sid = (await a.request("POST", "/v1/sessions"))["meta"]["session_id"]
        url = f"/v1/agents/{sid}"
        base = {"agent_id": "general", "task": "Inspect"}
        for identity, changes, reason in (
            (" ", {}, "request_id"),
            ("1", {"scope": "unknown"}, "unsupported delegation"),
            ("2", {"task": " "}, "task are required"),
            ("3", {"execution_mode": "later"}, "sync or async"),
            ("4", {"agent_id": "missing"}, "known agent"),
            ("5", {"resource_refs": [1]}, "invalid resource"),
            ("6", {"resource_refs": ["foreign"]}, "does not own"),
        ):
            with pytest.raises(ValueError, match=reason):
                await a.request(
                    "POST",
                    url + "/spawn",
                    request_id=identity,
                    run_id="run",
                    arguments=base | changes,
                )
        assert await b.request("GET", url + "/handles") == []
        with pytest.raises(ValueError, match="fork kind"):
            await a.request("POST", f"/v1/sessions/{sid}/fork", kind="nested")


async def test_plugin_install_update_and_removal_have_one_visible_identity(tmp_path):
    from ouro.kernel.errors import MissingRecordError
    from tests.app.test_engine import EXAMPLES

    async with windows(tmp_path, PausedProvider()) as (_, _, a, b):
        url = "/v1/plugins/commands-example"
        source = str(EXAMPLES / "inprocess-command")
        await a.request("POST", url, path=source)
        initial = await b.request("GET", url)
        assert not initial["enabled"]
        assert (await a.request("PATCH", url, enabled=True))["enabled"]
        await b.request("PUT", url, path=source)
        assert (await b.request("POST", url + "/restart"))["enabled"]
        packages = await a.request("GET", "/v1/plugins")
        assert [p for p in packages if p["name"] == "commands-example"] == [
            await b.request("GET", url)
        ]
        assert (await b.request("DELETE", url))["removed"]
        await a.request("POST", "/v1/plugins/collect")
        with pytest.raises(MissingRecordError):
            await a.request("GET", url)


async def test_related_picker_and_reference_during_parallel_stream(tmp_path):
    from tests.app.support import Script, reply

    provider = Script(reply("side answer"))
    async with windows(tmp_path, provider) as (engine, _, a, b):
        base = "/v1/sessions"
        root = (await a.request("POST", base))["meta"]["session_id"]
        await a.request("POST", base)
        side = (await b.request("POST", f"{base}/{root}/fork", kind="side"))["session"]["meta"][
            "session_id"
        ]
        [entry] = await b.request("GET", base + "?related_to=" + side)
        assert entry["session_id"] == root
        run = engine.sessions.ledger.start_run(
            root,
            RunRecord(root, 0),
            messages=(
                MessageRecord("user", "public"),
                MessageRecord(
                    "assistant",
                    [
                        {
                            "type": "tool_call",
                            "tool_call_id": "open",
                            "name": "Read",
                            "arguments": {"path": "secret"},
                        }
                    ],
                    turn_id="open",
                ),
            ),
            consumed_input_ids=(),
        )
        await b.request(
            "POST",
            f"{base}/{side}/inputs",
            input_id="ask",
            payload={"text": "exact", "sessions": [{"session_id": "main"}]},
        )
        await b.follow_input(side, "ask", None)
        rows = (await a.request("GET", f"{base}/{side}/messages"))["messages"]
        [frame] = [m for m in rows if m["meta"].get("semantic_tag") == "session-reference"]
        assert "public" in frame["content"] and "running" in frame["content"]
        assert "secret" not in frame["content"]
        assert not any(m["meta"].get("semantic_tag") == "session-update" for m in rows)
        engine.sessions.ledger.finish_run(
            root, run.transition("terminated", termination_reason="paused")
        )


async def test_optional_client_distinguishes_stale_and_live_endpoints(tmp_path):
    path = tmp_path / "engine.json"
    path.write_text("{}", encoding="utf-8")
    async with EngineClient.when_running(tmp_path) as offline:
        assert offline is None
    async with windows(tmp_path, PausedProvider()) as (_, server, _, _):
        publish(path, Endpoint(os.getpid(), "127.0.0.1", server.port, server.token, ""))
        async with EngineClient.when_running(tmp_path) as client:
            assert client is not None
            assert (await client.request("GET", "/health"))["ok"]


async def test_live_engine_owns_cli_usage_corrections_and_filtered_reset(
    tmp_path, capsys, monkeypatch
):
    from ouro.cli.main import main
    from ouro.kernel.usage import UsageEntry, UsageSelection

    def offline(*args):
        pytest.fail("CLI attempted a second direct SQLite write")

    monkeypatch.setattr("ouro.cli.commands.usage.SQLiteStore", offline)
    async with windows(tmp_path, PausedProvider()) as (engine, _, client, _):
        publish(tmp_path / "engine.json", client.endpoint)
        for model in ("a", "b"):
            engine.usage.record_usage(
                UsageEntry(model, "example", model, 1, 2, purpose="plugin", owner_id="owner")
            )
        item = next(
            row
            for row in engine.usage.list_entries(UsageSelection(), 2, None).rows
            if row.entry.model == "a"
        )

        async def usage(*args):
            argv = ["usage", *args, "--note", "invoice", "--json", "--home", str(tmp_path)]
            assert await asyncio.to_thread(main, argv) == 0
            return json.loads(capsys.readouterr().out)

        result = await usage("modify", item.entry_id, "--input-tokens", "12")
        assert result["entry"]["revision"] == 2
        result = await usage("reset", "--model", "a", "--force", "--since", "2020-01-01")
        assert result["affected_count"] == 1
        assert result["affected_totals"]["input_tokens"] == 12
        [kept] = engine.usage.list_entries(UsageSelection(), 2, None).rows
        assert kept.entry.model == "b"
