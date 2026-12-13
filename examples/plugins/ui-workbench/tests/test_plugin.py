from __future__ import annotations

import json
from pathlib import Path

import pytest
from ui_workbench_plugin.files import WorkbenchError, publish_bundle, read_limited, workspace_file
from ui_workbench_plugin.plugin import register
from ui_workbench_plugin.settings import Settings

from ouro.sdk import plugins as sdk

_ROOT = Path(__file__).resolve().parents[1]


def _context(tmp_path):
    return sdk.PluginContext(
        "dev.ouro.examples.ui_workbench", _ROOT, tmp_path, {}, lambda: None, lambda _: ""
    )


def _session():
    return sdk.Session("s", "primary", None, {}, "interactive", None, lambda _: None, {})


async def no_model(*args):
    pytest.fail("The workbench command must use local files")


async def test_declared_contributions_and_default_capabilities(tmp_path):
    capabilities = register(_context(tmp_path)).capabilities
    commands = {c.name: c for c in capabilities.commands}
    tools = {t.name.removeprefix("ui_workbench__"): t for t in capabilities.tools}
    assert commands.keys() == {"status", "compare", "explore", "review"}
    assert tools.keys() == {"status", "compare", "capture", "media", "image"}
    assert [s.name for s in capabilities.skills] == ["ui-workbench"]
    for name, tool in tools.items():
        assert tool.description and tool.name == f"ui_workbench__{name}"
        assert tool.permission == ("auto" if name == "status" else "approval")
        assert tool.effect == ("read_only" if name == "status" else "state_changing")
        assert tool.exclusive == (name == "capture")
    status = await commands["status"].invoke(sdk.CommandContext(None, no_model), "")
    assert status.data == {
        "version": "0.1.0",
        "bundled_skill": "ui-workbench",
        "comparison_available": True,
        "capture_configured": False,
        "media_enabled": False,
        "image_api_configured": False,
    }
    assert not (tmp_path / "artifacts").exists()


async def test_workflow_commands_keep_user_brief_separate_from_plugin_instructions(tmp_path):
    contribution = register(_context(tmp_path)).capabilities
    commands = {command.name: command.invoke for command in contribution.commands}
    brief = "A keyboard-friendly archive"
    result = await commands["explore"](_session(), brief)
    assert isinstance(result, sdk.Result)
    instructions, user_input = result.inputs
    assert instructions.role == "harness"
    assert instructions.tag == "ui-workbench"
    assert brief not in instructions.text
    assert user_input.role == "user"
    assert user_input.text == brief
    missing = await commands["explore"](_session(), " ")
    assert isinstance(missing, sdk.Result)
    assert not missing.inputs
    review = await commands["review"](_session(), "")
    assert isinstance(review, sdk.Result)
    assert len(review.inputs) == 1


async def test_compare_command_uses_only_workspace_and_publishes_separate_bundles(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    for name in ("first", "second"):
        (workspace / f"{name}.html").write_text(f"<h1>{name}</h1>", encoding="utf-8")
    (workspace / "manifest.json").write_text(
        json.dumps(
            {
                "title": "Board",
                "candidates": [
                    {"title": name, "path": f"{name}.html"} for name in ("first", "second")
                ],
            }
        ),
        encoding="utf-8",
    )
    contribution = register(_context(tmp_path)).capabilities
    compare = next(command.invoke for command in contribution.commands if command.name == "compare")
    context = sdk.CommandContext(str(workspace), no_model)
    first = await compare(context, "manifest.json")
    second = await compare(context, "manifest.json")
    (one,), (two,) = first.data["files"], second.data["files"]
    assert one != two
    assert Path(one).is_relative_to(tmp_path / "artifacts")
    assert Path(one).read_bytes() == Path(two).read_bytes()
    assert not (workspace / "comparison.html").exists()
    error = await compare(sdk.CommandContext(None, no_model), "manifest.json")
    assert "workspace" in error.data["error"]


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        ({"webdriver_url": "https://remote.example:9515"}, "webdriver_url"),
        ({"webdriver_url": "http://127.0.0.1:65536"}, "webdriver_url"),
        ({"image_model": "example"}, "both"),
        (
            {"image_api_base": "https://example.test/v1?secret=value", "image_model": "m"},
            "image_api_base",
        ),
    ],
)
def test_settings_reject_incomplete_or_untrusted_endpoints(values, expected):
    with pytest.raises(WorkbenchError, match=expected) as error:
        Settings.from_configuration(values)
    assert "secret=value" not in str(error.value)


def test_file_boundaries_and_artifact_names(tmp_path):
    workspace = tmp_path / "work"
    workspace.mkdir()
    (workspace / "visible.txt").write_bytes(b"1234")
    (workspace / ".private").write_text("not for export", encoding="utf-8")
    (tmp_path / "outside.txt").write_text("outside", encoding="utf-8")
    source = workspace_file(workspace, "visible.txt")
    assert read_limited(source, 4) == b"1234"
    with pytest.raises(WorkbenchError, match="size limit"):
        read_limited(source, 3)
    for relative in (".private", "../outside.txt", "C:\\outside.txt", "visible.txt:stream"):
        with pytest.raises(WorkbenchError, match="inside the current workspace"):
            workspace_file(workspace, relative)
    for names in (("../escape",), ("CON.txt",), ("x.PNG", "x.png")):
        with pytest.raises(WorkbenchError, match="Invalid artifact bundle"):
            publish_bundle(tmp_path / "artifacts", "evidence", dict.fromkeys(names, b"1"))
    assert not (tmp_path / "artifacts").exists()
