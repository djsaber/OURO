import subprocess
import sys

import pytest


def test_tui_first_frame_loads_only_terminal_code_and_the_standard_library():
    subprocess.run(
        [
            sys.executable,
            "-S",
            "-c",
            """
import sys
import ouro.tui.entry
import ouro.tui.terminal.startup
assert not {"textual", "pydantic", "httpx", "pygments", "ouro.tui.app"} & sys.modules.keys()
for name in sys.modules:
    if name.startswith("ouro."):
        assert name in {
            "ouro.tui", "ouro.tui.entry", "ouro.tui.terminal",
            "ouro.tui.terminal.driver", "ouro.tui.terminal.startup",
        }, name
""",
        ],
        check=True,
        timeout=30,
    )


def test_window_state_loads_without_terminal_or_widget_dependencies():
    subprocess.run(
        [
            sys.executable,
            "-S",
            "-c",
            "import sys, ouro.tui.runtime.state; "
            "assert not {'textual','pydantic','httpx','pygments','ouro.tui.app',"
            "'ouro.tui.terminal'} & sys.modules.keys()",
        ],
        check=True,
        timeout=30,
    )


def test_composer_does_not_load_the_markdown_parser():
    subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, ouro.tui.workspace.composer.input; "
            "assert 'rich.markdown' not in sys.modules; "
            "assert 'markdown_it' not in sys.modules",
        ],
        check=True,
        timeout=30,
    )


def test_default_cli_paints_before_tui_without_loading_command_parser():
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import builtins
import io
import os
import sys
import threading

class Terminal(io.StringIO):
    def isatty(self): return True
    def fileno(self): return 1

output = Terminal()
sys.stdin = sys.stdout = output
os.get_terminal_size = lambda _: os.terminal_size((80, 24))
from ouro.cli.main import main
from ouro.tui.terminal.startup import TerminalStartup
assert 'textual' not in sys.modules
assert 'ouro.kernel' not in sys.modules
assert 'argparse' not in sys.modules

painted = False
draw = TerminalStartup._draw
def first_frame(self):
    global painted
    draw(self)
    painted = True
TerminalStartup._draw = first_frame

class StopStartup(Exception): pass
load = builtins.__import__
def importing(name, *args, **kwargs):
    if name == 'ouro.tui.entry':
        assert painted
        assert 'ouro.cli.dispatch' not in sys.modules
        assert 'ouro.cli.parser' not in sys.modules
        raise StopStartup()
    return load(name, *args, **kwargs)
builtins.__import__ = importing
try:
    main([])
except StopStartup:
    pass
else:
    raise AssertionError('TUI boundary was not reached')
assert not any(t.name == 'ouro-startup' for t in threading.enumerate())
assert output.getvalue().endswith('\\x1b[?25h')
""",
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )


@pytest.mark.parametrize("module", ["ouro.cli.main", "ouro.tui.runtime.status", "ouro.mcp.models"])
def test_configuration_and_projection_imports_do_not_load_optional_runtimes(module):
    subprocess.run(
        [
            sys.executable,
            "-c",
            f"import {module}; import sys; "
            "assert 'mcp' not in sys.modules; "
            "assert 'ouro.mcp.sdk' not in sys.modules; "
            "assert 'ouro.tui.app' not in sys.modules",
        ],
        check=True,
        capture_output=True,
        text=True,
    )


def test_engine_runs_without_the_tui(tmp_path):
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import asyncio
import sys

for name in ("ouro.tui", "textual", "rich"):
    sys.modules[name] = None
from pathlib import Path
from ouro.bootstrap import build_engine
from ouro.kernel.session import SessionMeta, SessionUiMeta, QueuedInput

async def run():
    async with build_engine(Path(sys.argv[1])) as engine:
        deferred = {"httpx", "ouro.providers", "jsonschema", "pathspec", "wcmatch"}
        assert not deferred & sys.modules.keys()
        session = engine.sessions.create(SessionMeta(), SessionUiMeta())
        await engine.sessions.enqueue(session.meta.session_id, QueuedInput({"text": "Hello"}))
        assert (await engine.serve_one()).status == "completed"
        assert "httpx" not in sys.modules


asyncio.run(run())
""",
            str(tmp_path),
        ],
        check=True,
        timeout=30,
    )


@pytest.mark.parametrize(
    "setup",
    ["import ouro.cli.main", "from ouro.tools import builtin_tools; builtin_tools()"],
    ids=["cli-startup", "tool-registration"],
)
def test_startup_and_tool_registration_do_not_load_pillow(setup):
    subprocess.run(
        [
            sys.executable,
            "-c",
            f"{setup}; import sys; "
            "assert not any(name == 'PIL' or name.startswith('PIL.') for name in sys.modules)",
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_tui_startup_defers_engine_renderers_and_configuration_editors():
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import sys
import ouro.tui.app
for module in (
    "ouro.app.engine", "ouro.adapters.sqlite", "ouro.tools.engine", "ouro.providers",
    "httpx", "jsonschema", "markdown_it",
):
    assert module not in sys.modules, module
for name in (
    "agent_forms", "settings_forms", "provider_auth", "endpoint_form", "provider_forms",
    "plugin_schema",
):
    assert "ouro.tui.workflows." + name not in sys.modules, name
""",
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )


@pytest.mark.parametrize("module", ["ouro.kernel.ports.storage", "ouro.tui.runtime.models"])
def test_session_contracts_do_not_load_storage_or_execution(module):
    subprocess.run(
        [
            sys.executable,
            "-c",
            f"import {module}; import sys; "
            "assert not any(name.startswith('ouro.adapters.sqlite') for name in sys.modules); "
            "assert 'ouro.app.execution.pipeline' not in sys.modules; "
            "assert 'sqlite3' not in sys.modules",
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
