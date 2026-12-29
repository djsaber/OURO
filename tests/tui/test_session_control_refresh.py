from ouro.tui.app import OuroTuiApp
from ouro.tui.ui.widgets import ActivityIndicator
from tests.tui.app.providers import BlockingStreamProvider
from tests.tui.helpers import run_ready_app, visible_label
from tests.tui.helpers import wait_for_worker_group as _wait_for_worker_group
from tests.tui.helpers import wait_until as _wait_until


async def test_commands_without_model_input_refresh_mode_on_acquire_and_release(
    tmp_path, window_client
):
    provider = BlockingStreamProvider()
    app = OuroTuiApp(client=await window_client(tmp_path, wire=provider, configured=True))
    async with run_ready_app(app) as pilot:
        indicator = app.query_one(ActivityIndicator)
        for command, present in (("/plan on", True), ("/plan off", False)):
            await app.workspace.commands.dispatch_command(command)
            await _wait_for_worker_group(app, pilot, group="plugin-command")
            await _wait_until(
                lambda expected=present: ("Plan" in visible_label(indicator)) is expected,
                pilot,
                description="mode from command without model input",
            )
        assert not provider.first_chunk_sent.is_set()
