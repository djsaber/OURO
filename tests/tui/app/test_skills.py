import asyncio
import json
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

import pytest
from textual.widgets import Input, OptionList, Static

from ouro.bootstrap import build_configuration
from ouro.cli.main import main
from ouro.config.plugin_settings import PluginInstallOptions
from ouro.config.views import SkillCatalogView
from ouro.tui.app import OuroTuiApp
from ouro.tui.ui.menu import ChoiceScreen
from ouro.tui.workspace.composer.input import Composer
from ouro.tui.workspace.composer.popup import CommandPopup
from tests.app.support import ModelStub
from tests.tui.helpers import (
    _write_skill_plugin,
    choose_menu,
    current_menu,
    run_ready_app,
    screen_text,
    visible_label,
    wait_for_events,
)
from tests.tui.helpers import wait_for_screen as _wait_for_screen
from tests.tui.helpers import wait_for_worker_group as _wait_for_worker_group
from tests.tui.helpers import wait_until as _wait_until


@pytest.mark.asyncio
@pytest.mark.parametrize("isolated", [False, True])
async def test_skill_actions_open_skill_catalog(
    window_client, tmp_path: Path, user_profile: Path, monkeypatch, isolated
) -> None:
    home = tmp_path / "home" if isolated else user_profile / ".ouro"
    for name, skill_dir in (
        ("demo", home / "skills" / "demo"),
        ("codex", user_profile / ".codex" / "skills" / "codex"),
        ("claude", user_profile / ".claude" / "skills" / "claude"),
    ):
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: Demo skill.\n---\n\nUse the demo workflow.\n",
            encoding="utf-8",
        )
    monkeypatch.chdir(user_profile)
    app = OuroTuiApp(home=home, client=await window_client(home, configured=True))

    async with run_ready_app(app, size=(100, 34)) as pilot:
        await pilot.press("ctrl+p")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        await choose_menu(pilot, "Manage skills", title="SKILLS")

        assert isinstance(app.screen, ChoiceScreen)
        rendered = screen_text(app)
        assert all(name in rendered for name in ("claude", "codex", "demo"))


@pytest.mark.asyncio
async def test_skill_sources_has_only_loading_switches_and_preserves_package_preferences(
    window_client, tmp_path, monkeypatch
):
    docs = {}
    for name, root in (("demo", tmp_path), ("muted", tmp_path), ("project", tmp_path / ".agents")):
        doc = root / "skills" / name / "SKILL.md"
        doc.parent.mkdir(parents=True)
        doc.write_text(f"---\nname: {name}\ndescription: {name} skill.\n---\n", encoding="utf-8")
        docs[name] = str(doc)
    broken = tmp_path / "skills/broken/SKILL.md"
    broken.parent.mkdir()
    broken.write_text("missing frontmatter", encoding="utf-8")
    management = build_configuration(tmp_path).skills
    muted = next(s for s in management.catalog().skills if s.name == "muted")
    management.set_enabled(muted.identity, enabled=False)

    prompts = []

    class Model(ModelStub):
        async def stream(self, request):
            from ouro.kernel.ports.provider import ProviderStreamEvent

            prompts.append(request.system_prompt)
            yield ProviderStreamEvent("text_delta", text="Done.")
            yield ProviderStreamEvent("done")

    monkeypatch.chdir(tmp_path)
    app = OuroTuiApp(
        home=tmp_path, client=await window_client(tmp_path, configured=True, provider=Model())
    )
    async with run_ready_app(app, size=(100, 34)) as pilot:
        host = app.client
        await host.selection.set_workspace(str(tmp_path))

        async def check_visibility(*names):
            visible = {docs[name] for name in names}
            assert {s.location for s in await host.config.skill_invocation_options()} == visible
            requests = len(prompts)
            await host.submit("List available skills")
            assert len(prompts) > requests
            assert {doc for doc in docs.values() if doc in prompts[-1]} == visible

        await check_visibility("demo", "project")
        await pilot.press("ctrl+p")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        menu = app.screen
        await choose_menu(pilot, "Skill sources", title="SKILL SOURCES")
        assert app.screen is menu
        assert not menu.query_one("#choice-filter", Input).display

        async def toggle(key, enabled):
            options = menu.query_one(OptionList)
            options.highlighted = options.get_option_index(key)
            await pilot.pause()
            await pilot.press("enter")
            await _wait_until(
                lambda: any(c.value == key and c.enabled_state is enabled for c in menu._choices),
                pilot,
                description=f"set {key} to {enabled}",
            )

        await toggle("domain:ouro", False)
        await check_visibility("project")
        await toggle("granularity:global", False)
        await toggle("domain:ouro", True)
        await check_visibility("project")
        await toggle("granularity:global", True)
        await check_visibility("demo", "project")
        assert management.config.snapshot().skills.disabled_packages == {muted.identity}
        await pilot.press("escape", "escape", "ctrl+s")
        await _wait_for_screen(app, ChoiceScreen, title="SKILLS")
        assert "muted" in screen_text(app)
        assert any(option.disabled for option in current_menu(app).query_one(OptionList).options)
        await pilot.press("escape", "@", *"skill", "enter")
        await _wait_until(
            lambda: (
                app.window.reference_picker is not None
                and bool(app.window.reference_picker.options)
            ),
            pilot,
            description="@skill options",
        )
        assert app.window.reference_picker is not None
        assert {s.location for s in app.window.reference_picker.options.values()} == {
            docs["demo"],
            docs["project"],
        }


@pytest.mark.asyncio
async def test_skill_menu_toggles_plugin_package(
    window_client, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "skill-plugin"
    _write_skill_plugin(source)
    app = OuroTuiApp(client=await window_client(tmp_path))

    async with run_ready_app(app, size=(100, 34)) as pilot:
        await pilot.pause()
        installed = await app.client.sessions.install_plugin(
            PluginInstallOptions(source=str(source))
        )
        assert (
            await app.client.sessions.plugin_operation("enable", installed.plugin_id)
        ).status == "active"

        catalog_started, release_catalog = asyncio.Event(), asyncio.Event()
        load_catalog = app.client.config.skill_catalog

        async def held_catalog(scope=None) -> SkillCatalogView:
            catalog_started.set()
            await release_catalog.wait()
            return await load_catalog(scope)

        monkeypatch.setattr(app.client.config, "skill_catalog", held_catalog)
        await pilot.press("ctrl+p")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        try:
            await choose_menu(pilot, "Manage skills")
            await wait_for_events(catalog_started, pilot=pilot, description="skill catalog read")
            await pilot.pause()
            assert visible_label(app.screen.query_one("#choice-title", Static)) == "ACTIONS"
        finally:
            release_catalog.set()
        await _wait_for_screen(app, ChoiceScreen, title="SKILLS")

        assert isinstance(app.screen, ChoiceScreen)
        assert "calendar" in screen_text(app)
        await pilot.press("enter")
        await _wait_for_screen(app, ChoiceScreen, title="SKILL • calendar")
        await choose_menu(pilot, "Disable")
        await _wait_until(
            lambda: "Enable" in screen_text(app),
            pilot,
            description="plugin package disabled",
        )
        await pilot.press("escape")
        await _wait_for_screen(app, ChoiceScreen, title="SKILLS")
        await _wait_until(
            lambda: "calendar" in screen_text(app),
            pilot,
            description="disabled package remains manageable",
        )


async def test_embedded_skill_can_be_disabled_from_its_details(tmp_path, window_client):
    directory = tmp_path / "external"
    directory.mkdir()
    manifest = directory / "SKILL.md"
    manifest.write_text("---\nname: review\ndescription: Runtime review.\n---\n", encoding="utf-8")
    source = tmp_path / "plugin"
    source.mkdir()
    (source / "plugin.py").write_text(
        "from ouro.sdk.plugins import Capabilities, PluginRegistration, Skill\n"
        "def register(ctx):\n"
        f"    skill = Skill('review', 'Runtime review.', {str(directory)!r})\n"
        "    return PluginRegistration(Capabilities(skills=(skill,)))\n",
        encoding="utf-8",
    )
    client = await window_client(tmp_path / "home")
    await client.publish_plugin(str(source), owner="embedded")
    await client.request("PATCH", "/v1/plugins/embedded", enabled=True)
    app = OuroTuiApp(client=client)
    async with run_ready_app(app) as pilot:
        await pilot.press("ctrl+s")
        await _wait_for_screen(app, ChoiceScreen, title="SKILLS")
        await choose_menu(pilot, "review", title="SKILL • review")
        assert str(manifest) in visible_label(app.screen.query_one("#choice-description", Static))
        await choose_menu(pilot, "Disable")
        await _wait_until(
            lambda: any(c.value == "enable" for c in current_menu(app)._choices),
            pilot,
            description="embedded package disabled",
        )
        assert not await app.client.config.skill_invocation_options()


@pytest.mark.asyncio
async def test_skill_disable_action_is_owned_by_skill_submenu(
    window_client, tmp_path: Path
) -> None:
    skill_dir = tmp_path / "skills" / "demo"
    peer = tmp_path / "skills" / "another-demo" / "SKILL.md"
    peer.parent.mkdir(parents=True)
    peer.write_text("---\nname: demo\ndescription: Another workflow.\n---\n", encoding="utf-8")
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: demo\ndescription: Demo skill.\nouro: {plugin_id: dev.example.demo}\n"
        "---\n\nUse the demo workflow.\n",
        encoding="utf-8",
    )
    app = OuroTuiApp(home=tmp_path, client=await window_client(tmp_path))

    async with run_ready_app(app, size=(100, 34)) as pilot:
        await pilot.pause()
        await pilot.press("ctrl+s")
        await _wait_for_screen(app, ChoiceScreen, title="SKILLS")
        options = app.screen.query_one("#choice-list", OptionList)
        assert {c.label for c in current_menu(app)._choices} == {"demo", "demo (another-demo)"}
        target = next(
            c for c in current_menu(app)._choices if c.description == str(skill_dir / "SKILL.md")
        )
        options.highlighted = options.get_option_index(target.value)
        await pilot.press("enter")
        await _wait_for_screen(app, ChoiceScreen, title="SKILL • demo")

        assert visible_label(app.screen.query_one("#choice-title", Static)) == "SKILL • demo"
        description = visible_label(app.screen.query_one("#choice-description", Static))
        assert description == f"Demo skill.\n\n{skill_dir / 'SKILL.md'}"

        options = app.screen.query_one("#choice-list", OptionList)
        options.focus()
        await pilot.press("enter")
        await _wait_until(
            lambda: "Enable" in screen_text(app),
            pilot,
            description="skill disable completion",
        )
        assert [skill.location for skill in await app.client.config.skill_invocation_options()] == [
            str(peer)
        ]

        await pilot.press("escape")
        await _wait_for_screen(app, ChoiceScreen, title="SKILLS")
        with redirect_stdout(StringIO()) as output:
            assert main(["skills", "list", "--home", str(tmp_path), "--json"]) == 0
        assert {
            s["identity"]["folder"]: s["enabled"] for s in json.loads(output.getvalue())["skills"]
        } == {
            "demo": False,
            "another-demo": True,
        }
        await pilot.press("enter")
        await _wait_for_screen(app, ChoiceScreen, title="SKILL • demo")
        await choose_menu(pilot, "Enable")
        await _wait_until(
            lambda: "Disable" in screen_text(app),
            pilot,
            description="skill enable completion",
        )
        assert {item.location for item in await app.client.config.skill_invocation_options()} == {
            str(skill_dir / "SKILL.md"),
            str(peer),
        }

        await pilot.press("escape")
        await _wait_for_screen(app, ChoiceScreen, title="SKILLS")
        await pilot.press("escape")

        # A CLI change is picked up by the next management query and the actual composer menu.
        with redirect_stdout(StringIO()) as output:
            assert (
                main(["skills", "disable", "another-demo", "--home", str(tmp_path), "--json"]) == 0
            )
        assert json.loads(output.getvalue())["skills"][0]["enabled"] is False
        await pilot.press("ctrl+s")
        await _wait_for_screen(app, ChoiceScreen, title="SKILLS")
        await pilot.press("escape", "@", *"skill", "enter")
        await _wait_until(
            lambda: (
                app.window.reference_picker is not None
                and bool(app.window.reference_picker.options)
            ),
            pilot,
            description="@skill options",
        )
        assert app.window.reference_picker is not None
        assert [s.location for s in app.window.reference_picker.options.values()] == [
            str(skill_dir / "SKILL.md")
        ]


@pytest.mark.asyncio
async def test_skill_command_uses_inline_catalog_and_durable_activation(
    tmp_path: Path, window_client
) -> None:
    skill_root = tmp_path / "skills" / "reviewer"
    skill_root.mkdir(parents=True)
    (skill_root / "SKILL.md").write_text(
        """---
name: reviewer
description: Review source code.
argument-hint: <task>
disable-model-invocation: true
---
Review the requested code carefully.
""",
        encoding="utf-8",
    )
    model_only = skill_root.parent / "model-review" / "SKILL.md"
    model_only.parent.mkdir()
    model_only.write_text(
        "---\nname: reviewer\ndescription: Model review.\nuser-invocable: false\n---\n",
        encoding="utf-8",
    )
    client = await window_client(tmp_path, configured=True)
    app = OuroTuiApp(client=client)

    async with run_ready_app(app, size=(100, 32)) as pilot:
        await pilot.press("@", *"skill", "enter")
        await _wait_for_worker_group(app, pilot, group="reference-options")

        popup = app.query_one(CommandPopup)
        assert app.query_one(Composer).text == "@skill "
        assert popup.choices.argument_command is not None
        assert popup.choices.argument_command.name == "@skill"
        assert popup.choices.selected_argument is not None
        assert app.window.reference_picker is not None
        assert {item.location for item in app.window.reference_picker.options.values()} == {
            str(skill_root / "SKILL.md"),
            str(model_only),
        }

        await pilot.press("enter")
        await pilot.pause()
        composer = app.query_one(Composer)
        assert composer.text == "@reviewer "
        assert composer.suggestion == ""

        await pilot.press(*"inspect", "space", *"app.py", "enter")
        await _wait_for_worker_group(app, pilot, group="run")
        await _wait_until(
            lambda: (
                app.state.session.projection is not None
                and app.state.session.projection.activity.status == "completed"
            ),
            pilot,
            description="skill-activated run",
        )

        assert app.client.selection.session_id is not None
        page = await client.request(
            "GET", f"/v1/sessions/{app.client.selection.session_id}/messages"
        )
        [message] = [m for m in page["messages"] if m["role"] == "user"]
        blocks = message["content"]
        assert [b["name"] for b in blocks if b["type"] == "skill_activation"] == ["reviewer"]
        assert [b["text"] for b in blocks if b["type"] == "text"] == ["inspect app.py"]
