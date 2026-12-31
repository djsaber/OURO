import asyncio

from ouro.bootstrap import build_engine
from ouro.kernel.session import QueuedInput
from tests.app.support import Script
from tests.app.test_engine import reply
from tests.app.test_engine_extensions import session


async def test_package_update_preserves_the_driver_executing_a_model_request(tmp_path):
    entered, proceed = asyncio.Event(), asyncio.Event()

    class GatedProvider(Script):
        async def stream(self, request):
            entered.set()
            await proceed.wait()
            async for chunk in super().stream(request):
                yield chunk

    def driver(version):
        path = tmp_path / version
        path.mkdir()
        (path / "plugin.py").write_text(
            "from ouro.sdk.plugins import EngineExtensions, Finished, PluginRegistration\n"
            "def register(ctx):\n"
            "    async def review(driver, resume):\n"
            "        response = await driver.request_model(tools=())\n"
            "        version = (ctx.package_dir / 'version').read_text()\n"
            "        return Finished(version + ':' + response.text)\n"
            "    extensions = EngineExtensions(drivers={'review': review})\n"
            "    return PluginRegistration(extensions=extensions)\n",
            encoding="utf8",
        )
        (path / "version").write_text(version)
        return path

    provider = GatedProvider(reply("first"), reply("second"))
    async with build_engine(tmp_path / "home", providers={"default": lambda _: provider}) as engine:
        host = engine.plugins.host
        await host.install(driver("one"), "reviewer")
        await host.configure("reviewer", enabled=True)
        sid = await session(engine, "Review this.")
        async with asyncio.TaskGroup() as group:
            active = group.create_task(engine.runs.run_next(sid, driver_id="review"))
            try:
                async with asyncio.timeout(5):
                    await entered.wait()
                await host.update("reviewer", driver("two"))
            finally:
                proceed.set()
        assert active.result().status == "completed", active.result().error
        assert engine.sessions.query.list_messages(sid).messages[-1].text == "one:first"
        await engine.sessions.enqueue(
            sid, QueuedInput({"text": "Review again.", "driver_id": "review"})
        )
        assert (await engine.serve_one()).status == "completed"
        assert engine.sessions.query.list_messages(sid).messages[-1].text == "two:second"
