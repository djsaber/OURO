import pytest

from ouro.bootstrap import build_engine
from ouro.kernel.content import unsupported_content_text
from ouro.kernel.provider_input import provider_message
from ouro.kernel.session import QueuedInput
from tests.app.support import Script
from tests.app.test_engine import call, reply
from tests.app.test_engine_extensions import measured, session


@pytest.mark.parametrize(
    ("kind", "mime"), [("image", "image/png"), ("audio", "audio/wav"), ("video", "video/mp4")]
)
async def test_rich_tool_output_survives_storage_and_route_changes(tmp_path, kind, mime):
    source = tmp_path / "media-tool"
    source.mkdir()
    uri = f"data:{mime};base64,YQ=="
    (source / "plugin.py").write_text(
        "from ouro.sdk.plugins import Capabilities, PluginRegistration, Result, Tool\n"
        "def register(ctx):\n"
        "    async def render(call):\n"
        f"        return Result([dict(type='text', text='rendered'), dict(type='{kind}', "
        f"media_type='{mime}', uri='{uri}')])\n"
        "    tool = Tool('Render', 'Render media.', render, effect='read_only')\n"
        "    return PluginRegistration(Capabilities(tools=(tool,)))",
        encoding="utf8",
    )
    provider = Script(measured(call("Render")), reply("Received."))
    home = tmp_path / "engine"
    async with build_engine(home, providers={"default": lambda _: provider}) as engine:
        await engine.plugins.host.install(source, "render")
        await engine.plugins.host.configure("render", enabled=True)
        sid = await session(engine, "Render it.")
        run = await engine.serve_one()
        assert run.status == "completed", run.error
        [message] = [
            m for m in engine.sessions.query.list_messages(sid).messages if m.role == "tool_result"
        ]
        [rid] = message.resource_ids
        content = provider_message(message)["content"]
        assert content == [
            {"type": "text", "text": "rendered"},
            {"type": kind, "media_type": mime, "resource_id": rid},
        ]
        tools = [
            provider_message(m)
            for f in provider.requests[-1].frames
            for m in f.messages
            if m.role == "tool_result"
        ]
        assert tools[0]["content"][-1]["text"] == unsupported_content_text(kind)

    class MediaProvider(Script):
        input_modalities = frozenset({kind})

    replay = MediaProvider(reply("Readable."))
    async with build_engine(home, providers={"default": lambda _: replay}) as engine:
        [ref] = engine.sessions.resources.list(sid)
        assert ref.resource_id == rid and ref.internal
        with engine.sessions.resources.open(sid, rid) as stream:
            assert stream.read() == b"a"
        await engine.sessions.enqueue(sid, QueuedInput({"text": "Inspect the result."}))
        assert (await engine.serve_one()).status == "completed"
        [result] = [
            provider_message(m)
            for frame in replay.requests[0].frames
            for m in frame.messages
            if m.role == "tool_result"
        ]
        assert result["content"] == [
            {"type": "text", "text": "rendered"},
            {"type": kind, "media_type": mime, "uri": uri},
        ]
