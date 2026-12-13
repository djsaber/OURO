import subprocess
import sys
import textwrap
from dataclasses import replace
from importlib.metadata import PackageNotFoundError
from types import SimpleNamespace

import pytest

import ouro.tui.workspace.welcome.packages as theme_packages
from ouro.tui.app import OuroTuiApp
from ouro.tui.runtime.preferences import TuiPreferencesStore
from ouro.tui.terminal.theme import TUI_THEMES
from ouro.tui.workspace.composer.surface import WelcomePanel
from ouro.tui.workspace.welcome import WELCOME_STYLES, ThemePackage, WelcomeRequirements
from tests.tui.helpers import run_ready_app


@pytest.mark.parametrize("block_extension", [False, True])
def test_tui_import_and_basic_page_do_not_require_extensions(block_extension):
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            textwrap.dedent(f"""
            import importlib.abc
            import sys
            import tempfile

            blocked = {{"numpy", "ouro_tui_themes"}} if {block_extension!r} else {{"numpy"}}

            class NoExtensions(importlib.abc.MetaPathFinder):
                def find_spec(self, fullname, path=None, target=None):
                    if fullname.split(".")[0] in blocked:
                        raise ModuleNotFoundError("extension is not installed", name=fullname)

            sys.meta_path.insert(0, NoExtensions())
            from ouro.tui.app import OuroTuiApp
            from ouro.tui.runtime.preferences import TuiPreferences
            from ouro.tui.workspace.welcome import DEFAULT_WELCOME_STYLE, WELCOME_STYLES

            assert DEFAULT_WELCOME_STYLE == "basic"
            assert TuiPreferences().welcome_style == "basic"
            assert WELCOME_STYLES["basic"].create() is not None
            assert "numpy" not in sys.modules
            assert not any(name.startswith("ouro_tui_themes") for name in sys.modules)
            with tempfile.TemporaryDirectory() as home:
                app = OuroTuiApp(home=home)
                assert app.window.welcome_style.style_id == "basic"
                assert "numpy" not in sys.modules
        """),
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_missing_distribution_does_not_import_extension_code(monkeypatch):
    def missing(_name):
        raise PackageNotFoundError("ouro-tui-themes")

    monkeypatch.setattr(theme_packages, "version", missing)
    monkeypatch.setattr(theme_packages, "import_module", lambda _: pytest.fail("unexpected import"))
    styles, reason = theme_packages.load_theme_packages()
    assert not styles
    assert "not installed" in reason and "ouro-agent[themes]" in reason


@pytest.mark.parametrize("installed", ["0.0.1", "0.3.6.post1", "0.4.0", "invalid"])
def test_incompatible_distribution_is_rejected_before_import(monkeypatch, installed):
    monkeypatch.setattr(theme_packages, "version", lambda _: installed)
    monkeypatch.setattr(theme_packages, "import_module", lambda _: pytest.fail("unexpected import"))
    styles, reason = theme_packages.load_theme_packages()
    assert not styles
    assert "incompatible" in reason


@pytest.mark.parametrize("installed", [theme_packages.THEME_PACKAGE_VERSION, "99.0.0"])
def test_matching_distribution_supplies_style_metadata(monkeypatch, installed):
    styles = (replace(WELCOME_STYLES["basic"], style_id="installed-scene"),)
    packages = (ThemePackage("installed", "Installed", "Installed themes.", "Tests", styles),)
    monkeypatch.setattr(theme_packages, "version", lambda _: installed)
    monkeypatch.setattr(
        theme_packages, "import_module", lambda _: SimpleNamespace(PACKAGES=packages)
    )
    assert theme_packages.load_theme_packages() == (packages, None)


@pytest.mark.parametrize("missing", ["ouro_tui_themes", "ouro_tui_themes.packs", "internal_bug"])
def test_only_missing_package_modules_are_reported_as_unavailable(monkeypatch, missing):
    monkeypatch.setattr(theme_packages, "version", lambda _: theme_packages.THEME_PACKAGE_VERSION)

    def fail(_name):
        raise ModuleNotFoundError("missing module", name=missing)

    monkeypatch.setattr(theme_packages, "import_module", fail)
    if missing == "internal_bug":
        with pytest.raises(ModuleNotFoundError):
            theme_packages.load_theme_packages()
    else:
        styles, reason = theme_packages.load_theme_packages()
        assert not styles and "could not load" in reason


def test_shared_requirements_are_checked_once_and_do_not_change_known_identities():
    calls = []

    def missing():
        calls.append(True)
        return "optional renderer missing"

    first = replace(WELCOME_STYLES["basic"], style_id="first", check_requirements=missing)
    second = replace(first, style_id="second")
    styles = {style.style_id: style for style in (WELCOME_STYLES["basic"], first, second)}
    requirements = WelcomeRequirements()
    assert calls == []
    assert requirements.reason(styles["basic"]) is None
    assert calls == []
    assert requirements.reason(first) == "optional renderer missing"
    assert requirements.reason(second) == "optional renderer missing"
    requirements.check_all(styles.values())
    assert calls == [True]
    assert tuple(styles) == ("basic", "first", "second")


async def test_restarting_after_dependency_install_restores_the_saved_theme(
    window_client, tmp_path
):
    installed = False

    def check():
        return None if installed else "renderer missing"

    style = replace(WELCOME_STYLES["basic"], style_id="optional-scene", check_requirements=check)
    package = ThemePackage("optional", "Optional", "Optional themes.", "Tests", (style,))
    store = TuiPreferencesStore(tmp_path, themes=TUI_THEMES)
    store.save(store.validate({"welcome_style": style.style_id}))
    for available in (False, True):
        installed = available
        app = OuroTuiApp(
            client=await window_client(tmp_path, two_routes=True), welcome_packages=(package,)
        )
        async with run_ready_app(app):
            assert app.query_one(WelcomePanel).welcome_style.style_id == (
                style.style_id if available else "basic"
            )
            assert store.load().welcome_style == style.style_id


async def test_installing_theme_dependencies_does_not_change_the_default(window_client, tmp_path):
    app = OuroTuiApp(client=await window_client(tmp_path, two_routes=True))
    async with run_ready_app(app):
        assert app.query_one(WelcomePanel).welcome_style.style_id == "basic"
        assert app.state.display.preferences.welcome_style == "basic"


def test_basic_startup_does_not_probe_unselected_theme_dependencies(tmp_path):
    calls = []

    def check():
        calls.append(True)
        return None

    style = replace(WELCOME_STYLES["basic"], style_id="optional", check_requirements=check)
    package = ThemePackage("optional", "Optional", "Optional themes.", "Tests", (style,))
    app = OuroTuiApp(home=tmp_path, welcome_packages=(package,))
    assert app.window.welcome_style.style_id == "basic"
    assert calls == []
    assert any(
        choice.value == "welcome-package:optional"
        for choice in app.workspace.actions.themes.theme_choices()
    )
    assert calls == [True]
    app.workspace.actions.themes.theme_choices()
    assert calls == [True]
