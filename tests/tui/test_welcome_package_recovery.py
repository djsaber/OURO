import asyncio
from dataclasses import replace

from ouro.tui.app import OuroTuiApp
from ouro.tui.runtime.preferences import TuiPreferencesStore
from ouro.tui.terminal.theme import TUI_THEMES
from ouro.tui.workspace.composer.surface import WelcomePanel
from ouro.tui.workspace.welcome import WELCOME_STYLES, ThemePackage
from tests.tui.helpers import run_ready_app


async def test_removed_package_keeps_preferences_and_restores_when_registered(
    window_client, tmp_path, monkeypatch
):
    style = replace(WELCOME_STYLES["basic"], style_id="external-scene")
    package = ThemePackage("external", "External", "External themes.", "Tests", (style,))
    store = TuiPreferencesStore(tmp_path, themes=TUI_THEMES)
    store.path.parent.mkdir(parents=True)
    store.path.write_text(
        '{"welcome_style": "external-scene", "theme": "coral", "collapse_traces": true}',
        encoding="utf-8",
    )
    for registered in (False, True):
        app = OuroTuiApp(
            client=await window_client(tmp_path, two_routes=True),
            welcome_packages=(package,) if registered else (),
        )
        notices = []
        monkeypatch.setattr(app, "notify", lambda message, sink=notices, **_: sink.append(message))
        async with run_ready_app(app):
            assert app.window.preferences_error is None
            assert app.state.display.preferences.theme == ("indigo" if registered else "coral")
            assert app.state.display.preferences.collapse_traces
            assert app.query_one(WelcomePanel).welcome_style.style_id == (
                style.style_id if registered else "basic"
            )
            assert bool(notices) is not registered
            if not registered:
                assert "external-scene is unavailable" in notices[0]
            assert not await app.workspace.actions.themes.set_welcome_style("unknown-choice")
            app.workspace.actions.themes.request_tui_theme("indigo")
            workers = [worker for worker in app.workers if worker.group == "theme-switch"]
            await asyncio.gather(*(worker.wait() for worker in workers))
            assert store.load().welcome_style == style.style_id
            assert store.load().theme == "indigo"
