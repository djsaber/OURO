import asyncio
import subprocess
import sys
import textwrap
from importlib.metadata import PackageNotFoundError

import pytest

pytest.importorskip("ouro_tui_themes")

import ouro_tui_themes.tools.dot_matrix.requirements as theme_styles
from ouro_tui_themes.packs import PACKAGES

from ouro.kernel.errors import ConfigError
from ouro.tui.app import OuroTuiApp
from ouro.tui.runtime.preferences import TuiPreferences, TuiPreferencesStore
from ouro.tui.terminal.theme import TUI_THEMES
from ouro.tui.workspace.composer.surface import WelcomePanel
from ouro.tui.workspace.welcome import welcome_catalog
from ouro.tui.workspace.welcome.packages import load_theme_packages
from tests.tui.helpers import run_ready_app

RENDERERS = {
    "event-horizon": "ouro_tui_themes.packs.particle_art.event_horizon",
    "quantum-veil": "ouro_tui_themes.packs.particle_art.quantum_veil",
    "matrix": "ouro_tui_themes.packs.matrix.matrix",
}


def test_bundled_packages_integrate_with_the_existing_host_catalog():
    loaded, error = load_theme_packages()
    assert error is None
    catalog = welcome_catalog(loaded)
    assert {"basic", *RENDERERS} <= catalog.keys()
    assert len(catalog) == 1 + sum(len(package.themes) for package in PACKAGES)
    for package in PACKAGES:
        assert all(
            value.strip()
            for value in (package.package_id, package.name, package.description, package.author)
        )
        for theme in package.themes:
            assert catalog[theme.style_id] is theme


def test_style_metadata_does_not_load_numpy_or_renderers():
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            textwrap.dedent("""
            import sys
            from ouro_tui_themes.packs import PACKAGES

            assert all(style.style_id for package in PACKAGES for style in package.themes)
            assert "numpy" not in sys.modules
            assert set(sys.argv[1:]).isdisjoint(sys.modules)
        """),
            *RENDERERS.values(),
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("selected", RENDERERS)
def test_page_factories_load_only_the_selected_renderer(selected):
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            textwrap.dedent("""
            import sys
            from ouro.tui.workspace.welcome import WelcomePage
            from ouro_tui_themes.packs import PACKAGES

            selected, renderer, *other_renderers = sys.argv[1:]
            blocked = set(other_renderers)
            if selected == "matrix":
                blocked.update({"numpy", "ouro_tui_themes.tools.dot_matrix.field",
                                "ouro_tui_themes.tools.dot_matrix.raster",
                                "ouro_tui_themes.tools.dot_matrix.widget"})

            class RejectUnselected:
                def find_spec(self, fullname, path=None, target=None):
                    assert fullname not in blocked, fullname

            sys.meta_path.insert(0, RejectUnselected())
            theme = next(
                style for package in PACKAGES for style in package.themes
                if style.style_id == selected
            )
            first, second = theme.create(), theme.create()
            assert renderer in sys.modules
            assert isinstance(first, WelcomePage) and isinstance(second, WelcomePage)
            assert first is not second
            assert blocked.isdisjoint(sys.modules)
        """),
            selected,
            RENDERERS[selected],
            *(module for name, module in RENDERERS.items() if name != selected),
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_missing_theme_dependency_has_an_actionable_reason(monkeypatch):
    def missing(_name):
        raise PackageNotFoundError("numpy")

    monkeypatch.setattr(theme_styles, "version", missing)
    assert "ouro-agent[themes]" in theme_styles.check_requirements()


@pytest.mark.parametrize("installed", ["2.3.2", "3.0.0", "invalid"])
def test_incompatible_theme_dependency_is_not_imported(monkeypatch, installed):
    monkeypatch.setattr(theme_styles, "version", lambda _name: installed)

    def unexpected_import(_name):
        pytest.fail("incompatible extension must not be loaded")

    monkeypatch.setattr(theme_styles, "import_module", unexpected_import)
    assert "incompatible" in theme_styles.check_requirements()


@pytest.mark.parametrize("error", [ImportError("missing symbol"), OSError("invalid binary")])
def test_broken_extension_keeps_its_loading_diagnostic(monkeypatch, error):
    monkeypatch.setattr(theme_styles, "version", lambda _name: "2.3.3")

    def broken(_name):
        raise error

    monkeypatch.setattr(theme_styles, "import_module", broken)
    assert str(error) in theme_styles.check_requirements()


def test_dependency_programming_errors_are_not_hidden(monkeypatch):
    monkeypatch.setattr(theme_styles, "version", lambda _name: "2.3.3")

    def broken(_name):
        raise RuntimeError("unexpected extension bug")

    monkeypatch.setattr(theme_styles, "import_module", broken)
    with pytest.raises(RuntimeError, match="unexpected extension bug"):
        theme_styles.check_requirements()


@pytest.mark.parametrize("selected", ["basic", "event-horizon"])
async def test_missing_builtin_dependency_keeps_tui_usable_and_preferences_intact(
    window_client, tmp_path, monkeypatch, selected
):
    def missing(_name):
        raise PackageNotFoundError("numpy")

    monkeypatch.setattr(theme_styles, "version", missing)
    store = TuiPreferencesStore(tmp_path, themes=TUI_THEMES)
    store.save(TuiPreferences(welcome_style=selected))
    app = OuroTuiApp(client=await window_client(tmp_path, two_routes=True))
    notices = []
    monkeypatch.setattr(app, "notify", lambda message, **_kwargs: notices.append(message))
    async with run_ready_app(app):
        assert app.window.preferences_error is None
        assert app.query_one(WelcomePanel).welcome_style.style_id == "basic"
        assert [
            choice.value
            for choice in app.workspace.actions.themes.theme_choices()
            if choice.group == "Welcome style"
        ] == ["welcome:basic", "welcome-package:matrix"]
        if selected != "basic":
            assert any("Horizon is unavailable" in notice for notice in notices)
        else:
            assert not notices
        assert not await app.workspace.actions.themes.set_welcome_style("event-horizon")
        app.workspace.actions.themes.request_tui_theme("coral")
        workers = [worker for worker in app.workers if worker.group == "theme-switch"]
        await asyncio.gather(*(worker.wait() for worker in workers))
        assert store.load().welcome_style == selected
        assert store.load().theme == "coral"
    with pytest.raises(ConfigError, match="String should match pattern"):
        store.save(TuiPreferences.model_construct(welcome_style="../invalid-theme"))


def test_available_dependency_can_be_used_without_an_extra_activation_flag(monkeypatch):
    monkeypatch.setattr(theme_styles, "version", lambda _name: "2.3.3")
    imports = []
    monkeypatch.setattr(theme_styles, "import_module", lambda name: imports.append(name))
    assert theme_styles.check_requirements() is None
    assert imports == ["numpy"]
