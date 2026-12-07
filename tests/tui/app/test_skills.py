from __future__ import annotations

import asyncio
import json
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

import pytest
from textual.widgets import Input, OptionList, Static

from ouro.application.contracts.configuration import SkillCatalogView, SkillView
from ouro.cli.main import main
from ouro.local_configuration import build_local_configuration
from ouro.providers.faux import FauxProvider
from ouro.skills import SkillLoader
from ouro.tui.app import OuroTuiApp
from ouro.tui.composer.input import Composer
from ouro.tui.composer.popup import CommandPopup
from ouro.tui.features.configuration.workflows import _skill_choice, _skill_choices
from ouro.tui.menus.choice import ChoiceScreen
from ouro.tui.view_models import TuiPluginInstallConfiguration
from tests.tui.app.support import _application, _write_skill_plugin
from tests.tui.helpers import choose_menu, run_ready_app, wait_for_events
from tests.tui.helpers import wait_for_screen as _wait_for_screen
from tests.tui.helpers import wait_for_worker_group as _wait_for_worker_group
from tests.tui.helpers import wait_until as _wait_until


@pytest.mark.parametrize(
    ("owner", "label"),
    [
        ({"plugin_id": "dev.ouro.calendar", "plugin_name": "Calendar"}, "Calendar • plugin"),
        ({"plugin_id": "dev.ouro.calendar"}, "dev.ouro.calendar • plugin"),
        ({}, "plugin"),
    ],
)
def test_plugin_skill_choice_links_to_its_source(owner, label) -> None:
    choice = _skill_choice(
        SkillView(
            identity={"scope": "plugin:calendar", "folder": "calendar"},
            name="calendar",
            description="Manage calendars.",
            location="C:/plugins/calendar/SKILL.md",
            source="plugin",
            origin="plugin",
            enabled=True,
            **owner,
        )
    )

    assert choice.disabled is False
    assert choice.trailing == label


def test_skill_catalog_sorts_by_source_without_groups_or_status_labels() -> None:
    def skill(name: str, origin: str, source: str = "user", **kwargs) -> SkillView:
        return SkillView(
            identity={"scope": origin, "folder": name},
            name=name,
            description="",
            location=f"/{name}/SKILL.md",
            origin=origin,
            source=source,
            enabled=True,
            **kwargs,
        )

    choices = _skill_choices(
        [
            skill("z", "ouro"),
            skill("plugin-b", "plugin", "plugin", plugin_id="b"),
            skill("a", "codex"),
            skill("b", "ouro"),
            skill("plugin-a", "plugin", "plugin", plugin_id="a"),
        ]
    )
    assert [c.label for c in choices] == ["a", "b", "z", "plugin-a", "plugin-b"]
    assert [c.trailing for c in choices] == [
        "codex • user",
        "ouro • user",
        "ouro • user",
        "a • plugin",
        "b • plugin",
    ]
    assert all(not c.group and not c.disabled for c in choices)


@pytest.mark.asyncio
@pytest.mark.parametrize("isolated", [False, True])
async def test_skill_actions_open_skill_catalog(
    tmp_path: Path, user_profile: Path, monkeypatch, isolated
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
    app = OuroTuiApp(home=home, application=_application(home))

    async with run_ready_app(app, size=(100, 34)) as pilot:
        await pilot.press("ctrl+p")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        await choose_menu(pilot, "Manage skills", title="SKILLS")

        assert isinstance(app.screen, ChoiceScreen)
        assert app.screen.query_one("#choice-title", Static).render().plain == "SKILLS"
        assert [choice.label for choice in app.screen._choices] == ["claude", "codex", "demo"]
        assert app.screen._choices[0].description == ""
        assert [choice.trailing for choice in app.screen._choices] == [
            "claude • user",
            "codex • user",
            "ouro • user",
        ]


@pytest.mark.asyncio
async def test_skill_sources_has_only_loading_switches_and_preserves_package_preferences(
    tmp_path, monkeypatch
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
    management = build_local_configuration(tmp_path).skills
    muted = next(s for s in management.catalog().skills if s.name == "muted")
    management.set_enabled(muted.identity, enabled=False)

    prompts = []
    stream = FauxProvider.stream

    async def capture(provider, **request):
        prompts.append(request["system_prompt"])
        async for event in stream(provider, **request):
            yield event

    monkeypatch.setattr(FauxProvider, "stream", capture)
    app = OuroTuiApp(home=tmp_path, application=_application(tmp_path))
    async with run_ready_app(app, size=(100, 34)) as pilot:
        controller = app._controller
        await controller.set_workspace(str(tmp_path))

        async def check_visibility(*names):
            visible = {docs[name] for name in names}
            assert {s.location for s in await controller.skill_invocation_options()} == visible
            requests = len(prompts)
            await controller.submit("List available skills")
            assert len(prompts) > requests
            assert {doc for doc in docs.values() if doc in prompts[-1]} == visible

        await check_visibility("demo", "project")
        await pilot.press("ctrl+p")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        menu = app.screen
        await choose_menu(pilot, "Skill sources", title="SKILL SOURCES")
        assert app.screen is menu
        assert [(c.label, c.group) for c in menu._choices] == [
            ("Agents", "DOMAINS"),
            ("OURO", "DOMAINS"),
            ("Codex", "DOMAINS"),
            ("Claude Code", "DOMAINS"),
            ("Global", "GRANULARITY"),
            ("Project", "GRANULARITY"),
        ]
        assert all(choice.enabled_state for choice in menu._choices)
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
        assert management.config.discovery().disabled_packages == {muted.identity}
        await pilot.press("escape", "escape", "ctrl+s")
        await _wait_for_screen(app, ChoiceScreen, title="SKILLS")
        assert (
            next(c for c in app.screen._choices if c.label == "muted").trailing_badge == "Disabled"
        )
        assert next(c for c in app.screen._choices if c.label == str(broken)).disabled
        await pilot.press("escape", "@", *"skill", "enter")
        await _wait_until(
            lambda: bool(app._skill_picker.options), pilot, description="@skill options"
        )
        assert {s.location for s in app._skill_picker.options.values()} == {
            docs["demo"],
            docs["project"],
        }


@pytest.mark.asyncio
async def test_skill_menu_toggles_plugin_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "skill-plugin"
    _write_skill_plugin(source)
    app = OuroTuiApp(application=_application(tmp_path))

    async with run_ready_app(app, size=(100, 34)) as pilot:
        await pilot.pause()
        installed = await app._controller.install_plugin(
            TuiPluginInstallConfiguration(source=str(source))
        )
        assert (await app._controller.enable_plugin(installed.plugin_id)).status == "active"

        catalog_started, release_catalog = asyncio.Event(), asyncio.Event()
        load_catalog = app._controller.skill_catalog
        reads = 0

        async def held_catalog(scope=None) -> SkillCatalogView:
            nonlocal reads
            reads += 1
            catalog_started.set()
            await release_catalog.wait()
            return await load_catalog(scope)

        monkeypatch.setattr(app._controller, "skill_catalog", held_catalog)
        await pilot.press("ctrl+p")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        try:
            await choose_menu(pilot, "Manage skills")
            await wait_for_events(catalog_started, pilot=pilot, description="skill catalog read")
            await pilot.pause()
            assert app.screen.query_one("#choice-title", Static).render().plain == "ACTIONS"
        finally:
            release_catalog.set()
        await _wait_for_screen(app, ChoiceScreen, title="SKILLS")

        assert isinstance(app.screen, ChoiceScreen)
        assert app.screen.query_one("#choice-title", Static).render().plain == "SKILLS"
        assert [choice.label for choice in app.screen._choices] == ["calendar"]
        assert app.screen._choices[0].disabled is False
        assert app.screen._choices[0].trailing == "TUI Skill • plugin"
        await pilot.press("enter")
        await _wait_for_screen(app, ChoiceScreen, title="SKILL • calendar")
        assert reads == 1
        await choose_menu(pilot, "Disable")
        await _wait_until(
            lambda: any(c.value == "enable" for c in app.screen._choices),
            pilot,
            description="plugin package disabled",
        )
        await pilot.press("escape")
        await _wait_for_screen(app, ChoiceScreen, title="SKILLS")
        await _wait_until(
            lambda: any(c.label == "calendar" and not c.enabled_state for c in app.screen._choices),
            pilot,
            description="disabled package remains manageable",
        )


async def test_embedded_skill_can_be_disabled_from_its_details(tmp_path):
    directory = tmp_path / "external"
    directory.mkdir()
    manifest = directory / "SKILL.md"
    manifest.write_text("---\nname: review\ndescription: Runtime review.\n---\n", encoding="utf-8")
    application = _application(
        tmp_path / "home", skills=tuple(SkillLoader(directory.parent).load_metadata())
    )
    app = OuroTuiApp(application=application)
    async with run_ready_app(app) as pilot:
        await pilot.press("ctrl+s")
        await _wait_for_screen(app, ChoiceScreen, title="SKILLS")
        await choose_menu(pilot, "review", title="SKILL • review")
        assert str(manifest) in app.screen.query_one("#choice-description", Static).render().plain
        await choose_menu(pilot, "Disable")
        await _wait_until(
            lambda: any(c.value == "enable" for c in app.screen._choices),
            pilot,
            description="embedded package disabled",
        )
        assert not await app._controller.skill_invocation_options()


@pytest.mark.asyncio
async def test_skill_disable_action_is_owned_by_skill_submenu(tmp_path: Path) -> None:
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
    app = OuroTuiApp(home=tmp_path, application=_application(tmp_path))

    async with run_ready_app(app, size=(100, 34)) as pilot:
        await pilot.pause()
        await pilot.press("ctrl+s")
        await _wait_for_screen(app, ChoiceScreen, title="SKILLS")
        options = app.screen.query_one("#choice-list", OptionList)
        assert {c.label for c in app.screen._choices} == {"demo", "demo (another-demo)"}
        target = next(
            c for c in app.screen._choices if c.description == str(skill_dir / "SKILL.md")
        )
        options.highlighted = options.get_option_index(target.value)
        await pilot.press("enter")
        await _wait_for_screen(app, ChoiceScreen, title="SKILL • demo")

        assert app.screen.query_one("#choice-title", Static).render().plain == "SKILL • demo"
        assert [choice.value for choice in app.screen._choices] == ["disable"]
        assert app.screen._choices[-1].label == "Disable"
        description = app.screen.query_one("#choice-description", Static).render().plain
        assert description == f"Demo skill.\n\n{skill_dir / 'SKILL.md'}"

        options = app.screen.query_one("#choice-list", OptionList)
        options.focus()
        await pilot.press("enter")
        await _wait_until(
            lambda: app.screen._choices[-1].value == "enable",
            pilot,
            description="skill disable completion",
        )
        assert [skill.location for skill in await app._controller.skill_invocation_options()] == [
            str(peer)
        ]
        assert app.screen._choices[-1].label == "Enable"
        assert [choice.value for choice in app.screen._choices] == ["enable"]

        await pilot.press("escape")
        await pilot.pause()
        assert (
            next(choice for choice in app.screen._choices if choice.value == target.value).trailing
            == "ouro.user"
        )
        disabled = next(c for c in app.screen._choices if c.value == target.value)
        assert disabled.trailing_badge == "Disabled" and not disabled.disabled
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
            lambda: app.screen._choices[-1].value == "disable",
            pilot,
            description="skill enable completion",
        )
        assert {item.location for item in await app._controller.skill_invocation_options()} == {
            str(skill_dir / "SKILL.md"),
            str(peer),
        }
        assert app.screen._choices[-1].label == "Disable"

        await pilot.press("escape")
        await pilot.pause()
        assert (
            next(choice for choice in app.screen._choices if choice.value == target.value).trailing
            == "ouro.user"
        )
        await pilot.press("escape")

        # A CLI change is picked up by the next management query and the actual composer menu.
        with redirect_stdout(StringIO()) as output:
            assert (
                main(["skills", "disable", "another-demo", "--home", str(tmp_path), "--json"]) == 0
            )
        assert json.loads(output.getvalue())["skills"][0]["enabled"] is False
        await pilot.press("ctrl+s")
        await _wait_for_screen(app, ChoiceScreen, title="SKILLS")
        assert {c.description: c.trailing_badge for c in app.screen._choices} == {
            str(peer): "Disabled",
            str(skill_dir / "SKILL.md"): "",
        }
        await pilot.press("escape", "@", *"skill", "enter")
        await _wait_until(
            lambda: bool(app._skill_picker.options), pilot, description="@skill options"
        )
        assert [s.location for s in app._skill_picker.options.values()] == [
            str(skill_dir / "SKILL.md")
        ]


@pytest.mark.asyncio
async def test_skill_command_uses_inline_catalog_and_durable_activation(tmp_path: Path) -> None:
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
    application = _application(
        tmp_path, skills=tuple(SkillLoader(skill_root.parent).load_metadata())
    )
    app = OuroTuiApp(application=application)

    async with run_ready_app(app, size=(100, 32)) as pilot:
        await pilot.pause()
        await pilot.press("@", *"skill", "enter")
        await pilot.pause()

        popup = app.query_one(CommandPopup)
        assert app.query_one(Composer).text == "@skill "
        assert popup.argument_command is not None
        assert popup.argument_command.name == "@skill"
        assert popup.selected_argument is not None
        assert {item.location for item in app._skill_picker.options.values()} == {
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
            lambda: app._projection is not None and app._projection.activity.status == "completed",
            pilot,
            description="skill-activated run",
        )

        assert app._controller.session_id is not None
        snapshot = application.runtime.store.load_session(app._controller.session_id)
        message = next(item for item in snapshot.messages if item.skill_activations)
        assert message.skill_activations[0].name == "reviewer"
        assert message.text_content == "inspect app.py"


@pytest.mark.asyncio
async def test_skill_selection_creates_an_element_without_submitting(
    tmp_path: Path,
) -> None:
    skill_root = tmp_path / "skills" / "imagegen"
    skill_root.mkdir(parents=True)
    (skill_root / "SKILL.md").write_text(
        """---
name: imagegen
description: Generate or edit raster images.
---
Create the requested image.
""",
        encoding="utf-8",
    )
    skill = SkillLoader(skill_root.parent).load_metadata()[0]
    app = OuroTuiApp(application=_application(tmp_path, skills=(skill,)))

    async with run_ready_app(app, size=(100, 32)) as pilot:
        await pilot.pause()
        await pilot.press("@", *"skill", "enter")
        await pilot.pause()

        await pilot.press("enter")
        await pilot.pause()

        composer = app.query_one(Composer)
        assert composer.text == "@imagegen "
        assert composer.input_content.skills[0].name == "imagegen"
        assert composer.suggestion == ""
        assert app.query_one(CommandPopup).display is False
        assert app._controller.session_id is None
