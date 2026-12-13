import ast
from importlib import import_module
from pathlib import Path
from typing import get_protocol_members, is_protocol

import pytest

from tests.architecture.refactor_boundaries import (
    LAYERED_ROOTS,
    imported_modules,
    module_names,
    module_paths,
    violations,
)
from tests.architecture.tui_boundaries import check_tui

PROJECT_ROOT = Path(__file__).resolve().parents[2]
APPLICATION_DIR = PROJECT_ROOT / "ouro" / "app"
SDK_DIR = PROJECT_ROOT / "ouro" / "sdk"
OURO_IMPORT_ALLOWLIST: dict[str, frozenset[str]] = {
    "__init__": frozenset(),
    "__main__": frozenset({"cli"}),
    "auth": frozenset({"kernel", "local.io", "local.locks", "local.permissions", "serialization"}),
    "builtin_plugins": frozenset({"sdk"}),
    "cli": frozenset(
        {
            "adapters",
            "app",
            "auth",
            "bootstrap",
            "builtin_plugins",
            "config",
            "kernel",
            "local",
            "local.permissions",
            "mcp",
            "sdk",
            "serialization",
            "server",
            "skills",
            "tools",
            "transfer",
            "tui",
        }
    ),
    "config": frozenset({"kernel", "local.io", "local.locks", "prompts", "serialization"}),
    "local": frozenset({"local.home"}),
    "local.home": frozenset(),
    "local.io": frozenset({"kernel", "serialization"}),
    "local.locks": frozenset(),
    "local.permissions": frozenset(),
    "local.processes": frozenset({"kernel"}),
    "mcp": frozenset({"config", "kernel", "serialization", "tools"}),
    "prompts": frozenset(),
    "provider_routing": frozenset({"auth", "config", "kernel", "providers", "serialization"}),
    "providers": frozenset({"auth", "config", "kernel", "serialization"}),
    "sdk": frozenset(),
    "serialization": frozenset({"kernel"}),
    "skills": frozenset({"config", "kernel", "prompts", "serialization"}),
    "tools": frozenset({"kernel", "local.processes", "serialization"}),
    "transfer": frozenset({"adapters", "config", "kernel", "mcp", "serialization", "skills"}),
    "tui": frozenset(
        {
            "auth",
            "bootstrap",
            "config",
            "kernel",
            "local",
            "local.io",
            "mcp",
            "sdk",
            "serialization",
            "server",
            "skills",
            "tools",
            "transfer",
        }
    ),
}


def test_all_ouro_imports_follow_the_explicit_dependency_matrix() -> None:
    ouro_dir = PROJECT_ROOT / "ouro"
    violations: list[str] = []
    seen_roots: set[str] = set()
    paths = module_paths(ouro_dir)
    modules = module_names(paths)
    for name, path in sorted(paths.items()):
        source_root = _dependency_group(name)
        seen_roots.add(source_root)
        if source_root in LAYERED_ROOTS:
            continue  # These roots use the stricter subpackage matrix below.
        allowed_targets = OURO_IMPORT_ALLOWLIST[source_root]
        package = name if path.name == "__init__.py" else name.rpartition(".")[0]
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for module in imported_modules(tree, package, modules):
            if not module.startswith("ouro."):
                continue
            target_root = _dependency_group(module)
            if target_root == source_root or target_root in allowed_targets:
                continue
            violations.append(
                f"{path.relative_to(PROJECT_ROOT)} imports disallowed dependency {module}"
            )

    assert seen_roots == set(OURO_IMPORT_ALLOWLIST) | LAYERED_ROOTS
    assert violations == []


def test_tui_dependencies_and_cycles() -> None:
    errors, cycles = check_tui(PROJECT_ROOT / "ouro")
    assert errors == []
    assert cycles == []


@pytest.mark.parametrize(
    ("path", "code", "target"),
    [
        ("terminal/startup.py", "from .. import runtime", "ouro.tui.runtime"),
        ("terminal/__init__.py", "from .. import ui", "ouro.tui.ui"),
        ("terminal/driver.py", "from ouro import server", "ouro.server"),
        ("terminal/theme.py", "import ouro.bootstrap", "ouro.bootstrap"),
        ("runtime/state.py", "def load():\n import textual.app", "textual.app"),
        ("runtime/state.py", "from ..workspace import view", "ouro.tui.workspace"),
        ("runtime/state.py", "from .. import app", "ouro.tui.app"),
        ("runtime/status.py", "from ..ui import widgets", "ouro.tui.ui"),
        ("ui/form.py", "from ..workspace import commands", "ouro.tui.workspace"),
        ("ui/widgets.py", "from ..runtime import status", "ouro.tui.runtime"),
        ("ui/menu.py", "from .. import workflows", "ouro.tui.workflows"),
        ("ui/widgets.py", "from ouro.config import models", "ouro.config"),
        ("ui/editors.py", "import ouro.auth", "ouro.auth"),
        ("ui/widgets.py", "import ouro.server", "ouro.server"),
        ("ui/form.py", "import pydantic", "pydantic"),
        ("ui/menu.py", "from .. import app", "ouro.tui.app"),
        ("workspace/conversation/buffer.py", "from textual.strip import Strip", "textual.strip"),
        ("workflows/settings.py", "from .. import app", "ouro.tui.app"),
        ("workflows/tasks.py", "from ..workspace import composer", "ouro.tui.workspace.composer"),
        (
            "workflows/transfer.py",
            "from ..workspace.conversation import history",
            "ouro.tui.workspace.conversation",
        ),
        (
            "runtime/status.py",
            "from ..workspace.conversation import tools",
            "ouro.tui.workspace.conversation",
        ),
        ("runtime/state.py", "from ..workflows import settings", "ouro.tui.workflows"),
    ],
)
def test_tui_rejects_upward_imports(tmp_path: Path, path: str, code: str, target: str) -> None:
    root = _write_sources(tmp_path, {"tui/runtime/__init__.py": "", f"tui/{path}": code})
    errors, _ = check_tui(root)
    assert any(target in error for error in errors)


@pytest.mark.parametrize("layer", ["terminal", "runtime", "ui", "workflows", "workspace"])
def test_tui_rejects_cycles_within_a_layer(tmp_path: Path, layer: str) -> None:
    root = _write_sources(
        tmp_path,
        {
            f"tui/{layer}/a.py": (
                "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n from . import b"
            ),
            f"tui/{layer}/b.py": "from . import a",
        },
    )
    errors, _ = check_tui(root)
    assert any("module cycle" in error for error in errors)


@pytest.mark.parametrize("view", ["composer", "conversation", "interactions", "welcome"])
@pytest.mark.parametrize(
    "code",
    [
        "from ... import app",
        "from ...workflows import actions",
        "from ...runtime.client import HostClient as Client",
        "from ...runtime import client",
        "from ...runtime import HostClient as Client",
    ],
)
def test_workspace_views_are_independent_of_host(tmp_path: Path, view: str, code: str) -> None:
    root = _write_sources(tmp_path, {f"tui/workspace/{view}/panel.py": code})
    errors, _ = check_tui(root)
    assert any(f"workspace.{view}.panel imports" in error for error in errors)


def test_tui_root_is_reserved_for_entry_and_assembly(tmp_path: Path) -> None:
    root = _write_sources(tmp_path, {"tui/helper.py": ""})
    assert check_tui(root)[0] == ["Unexpected TUI root file: helper.py"]


def test_tui_rejects_direct_and_indirect_cycles(tmp_path: Path) -> None:
    root = _write_sources(
        tmp_path,
        {
            "tui/workspace/commands.py": "from .catalog import labels",
            "tui/workspace/catalog/labels.py": "from .. import commands, helpers",
            "tui/workspace/helpers.py": "from . import commands",
        },
    )
    errors, cycles = check_tui(root)
    assert any("module cycle" in error for error in errors)
    assert cycles == [
        ("workspace.catalog", "workspace.commands"),
        ("workspace.catalog", "workspace.helpers", "workspace.commands"),
    ]


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("ui/editors.py", "class Editor:\n def __init__(self, a,b,c,d,e,f,g,*,h,i): pass"),
        (
            "workspace/commands.py",
            "from dataclasses import dataclass\n@dataclass\nclass Commands:\n"
            " a:int\n b:int\n c:int\n d:int\n e:int\n f:int\n g:int",
        ),
        ("workspace/assembly.py", "def build_actions(a,b,c,d,e,f,g): pass"),
        ("app.py", "class OuroTuiApp:\n def __init__(self,*,a,b,c,d,e,f,g,h,i,j,k): pass"),
    ],
)
def test_tui_rejects_large_constructors(tmp_path: Path, path: str, body: str) -> None:
    root = _write_sources(tmp_path, {f"tui/{path}": body})
    errors, _ = check_tui(root)
    assert any("parameters (limit" in error for error in errors)


def test_tui_constructor_limits_ignore_non_init_fields(tmp_path: Path) -> None:
    root = _write_sources(
        tmp_path,
        {
            "tui/workspace/window.py": (
                "from dataclasses import dataclass, field\n@dataclass\nclass Window:\n"
                " a:int\n b:int\n c:int\n d:int\n e:int\n f:int\n cached:int=field(init=False)\n"
                "class Host:\n def __init__(self,a,b,c,/,d,e,*,f): pass"
            )
        },
    )
    assert check_tui(root) == ([], [])


def test_tui_workspace_file_limit(tmp_path: Path) -> None:
    root = _write_sources(tmp_path, {f"tui/workspace/flow_{number}.py": "" for number in range(11)})
    errors, _ = check_tui(root)
    assert any("top-level Python files" in error for error in errors)


def test_tui_app_size() -> None:
    from tests.architecture.tui_metrics import measure

    metrics = measure()
    assert metrics["app_lines"] <= 550
    assert metrics["app_methods"] <= 30


def test_workspace_package_cycle_without_module_cycle(tmp_path: Path) -> None:
    root = _write_sources(
        tmp_path,
        {
            "tui/workspace/composer/popup.py": "from ..conversation import tools",
            "tui/workspace/composer/drafts.py": "",
            "tui/workspace/conversation/tools.py": "",
            "tui/workspace/conversation/view.py": "from ..composer import drafts",
        },
    )
    _, cycles = check_tui(root)
    assert cycles == [("workspace.composer", "workspace.conversation")]


def test_layer_dependencies_and_storage_port_sizes() -> None:
    assert violations(PROJECT_ROOT / "ouro") == []
    storage = import_module("ouro.kernel.ports.storage")
    for port in vars(storage).values():
        if isinstance(port, type) and is_protocol(port) and port.__module__ == storage.__name__:
            # Include methods inherited from other protocols in the exposed contract.
            methods = {n for n in get_protocol_members(port) if callable(getattr(port, n, None))}
            assert len(methods) <= 12, (port.__name__, sorted(methods))


def test_layers_accept_inward_dependencies(tmp_path: Path) -> None:
    sources = {
        "kernel/run.py": "from dataclasses import dataclass",
        "app/events/__init__.py": "from ouro.kernel import run",
        "app/execution/pipeline.py": "from .. import events",
        "app/engine.py": "from .execution import pipeline",
        "sdk/plugins/hooks.py": "from typing import Protocol",
        "adapters/plugins/host.py": "from ouro.sdk.plugins import hooks",
        "server/http.py": "from ouro.app import engine",
    }
    assert violations(_write_sources(tmp_path, sources)) == []


@pytest.mark.parametrize(
    ("path", "code", "expected"),
    [
        ("kernel/run.py", "from .. import cli", "kernel imports ouro.cli"),
        ("kernel/run.py", "import httpx", "external package httpx"),
        ("kernel/run.py", "class Run:\n    generation_id: str", "plugin host identity"),
        ("kernel/run.py", "class Call:\n    package_digest: str", "plugin host identity"),
        ("kernel/tool.py", "def call(execution_contract_hash): pass", "plugin host identity"),
        ("adapters/sqlite/ledger.py", "import pydantic", "external package"),
        ("adapters/sqlite/query.py", "import ouro.adapters.plugins", "cross-adapter"),
        ("sdk/plugins/hooks.py", "from ... import cli", "sdk imports ouro.cli"),
        ("app/events/bus.py", "from ..execution import turn", "upward app dependency"),
        ("app/other/service.py", "from ..tasks import scheduler", "unassigned app layer"),
        ("app/context/prefix.py", "from ouro import tui", "app imports ouro.tui"),
        ("adapters/plugins/host.py", "from ..sqlite import ledger", "cross-adapter import"),
        ("server/http.py", "from ouro.app.execution import turn", "server imports"),
        ("bootstrap.py", "runtime.bind_extensions(host)", "post-construction bind_extensions"),
        ("app/execution/service.py", "# line\n" * 801, "exceeds 800 lines"),
        ("providers/client.py", "# line\n" * 801, "exceeds 800 lines"),
        (
            "providers/wire.py",
            "class Wire:\n def __init__(self,a,b,c,d,e,f,g,h,i): pass",
            "9 constructor parameters",
        ),
        (
            "app/tasks/service.py",
            "class Tasks:\n def __init__(self,a,b,c,d,e,f,g,h,*,i): pass",
            "9 constructor parameters",
        ),
        (
            "kernel/ports/storage.py",
            "class StorePort:\n" + "".join(f" async def read_{i}(self): ...\n" for i in range(13)),
            "13 methods",
        ),
    ],
)
def test_layers_reject_violations(tmp_path: Path, path: str, code: str, expected: str):
    root = _write_sources(tmp_path, {"cli/__init__.py": "", "tui/__init__.py": "", path: code})
    assert any(expected in error for error in violations(root))


def test_layers_detect_indirect_subpackage_cycles(tmp_path: Path) -> None:
    root = _write_sources(
        tmp_path,
        {
            "app/execution/run.py": (
                "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n from .. import sessions"
            ),
            "app/sessions/open.py": "def open_session():\n from ..context import prefix",
            "app/context/prefix.py": "from ouro.app.execution import options",
        },
    )
    assert any("app subpackage cycle" in error for error in violations(root))


@pytest.mark.parametrize("domain", ["app/events", "adapters/sqlite", "server"])
def test_dataclass_constructor_counts_inherited_keyword_only_fields(tmp_path, domain):
    root = _write_sources(
        tmp_path,
        {
            f"{domain}/base.py": (
                "from dataclasses import dataclass as dc\n@dc\nclass Base:\n x: int"
            ),
            f"{domain}/service.py": (
                "import dataclasses as d\nfrom typing import ClassVar as CV\n"
                "from .base import Base\n"
                "@d.dataclass(kw_only=True)\nclass Service(Base):\n"
                " cached: int = d.field(init=False)\n"
                " shared: CV[int] = 1\n" + "".join(f" f{i}: int\n" for i in range(7))
            ),
        },
    )
    assert violations(root) == []
    with (root / domain / "service.py").open("a", encoding="utf-8") as stream:
        stream.write(" extra: int\n")
    assert any("9 dataclass init fields" in issue for issue in violations(root))


def test_service_constructor_includes_fields_inherited_from_kernel(tmp_path):
    base = "from dataclasses import dataclass\n@dataclass\nclass Options:\n"
    root = _write_sources(
        tmp_path,
        {
            "kernel/options.py": base + "".join(f" f{i}: int\n" for i in range(8)),
            "server/listener.py": (
                "from ouro.kernel.options import Options\nfrom dataclasses import dataclass\n"
                "@dataclass\nclass Listener(Options):\n address: str"
            ),
        },
    )
    assert any("9 dataclass init fields" in issue for issue in violations(root))


def _write_sources(tmp_path: Path, sources: dict[str, str]) -> Path:
    root = tmp_path / "ouro"
    for name, code in sources.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(code, encoding="utf-8")
    return root


def test_plugin_sdk_is_standalone_from_ouro_internals() -> None:
    violations: list[str] = []
    for path in sorted(SDK_DIR.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for module in _imported_modules(tree):
            if module.startswith("ouro."):
                violations.append(f"{path.relative_to(PROJECT_ROOT)} imports {module}")

    assert violations == []


def test_runtime_capability_consumers_do_not_depend_on_plugin_lifecycle_implementations() -> None:
    for path in (APPLICATION_DIR / "execution").glob("*.py"):
        imports = _imported_modules(ast.parse(path.read_text(encoding="utf-8")))
        assert not any(
            module.startswith(("ouro.adapters.plugins", "ouro.app.plugins")) for module in imports
        ), path


def test_auth_contracts_do_not_load_concrete_storage_or_lifecycle() -> None:
    for filename in ("contracts.py", "driver_contracts.py"):
        path = PROJECT_ROOT / "ouro" / "auth" / filename
        imports = _imported_modules(ast.parse(path.read_text(encoding="utf-8")))
        assert not any(
            module.startswith(
                (
                    "ouro.auth.store",
                    "ouro.local.permissions",
                    "ouro.auth.credentials",
                    "ouro.auth.authorization",
                    "ouro.auth.drivers",
                )
            )
            for module in imports
        )


def test_authorization_attempt_does_not_own_credential_storage_or_commit() -> None:
    path = PROJECT_ROOT / "ouro" / "auth" / "authorization.py"
    imports = _imported_modules(ast.parse(path.read_text(encoding="utf-8")))
    assert not any(
        module.startswith(("ouro.auth.credentials", "ouro.auth.store", "ouro.config"))
        for module in imports
    )


def test_auth_operations_use_injected_drivers_and_credential_service() -> None:
    paths = [
        PROJECT_ROOT / "ouro" / "auth" / "operations.py",
        PROJECT_ROOT / "ouro" / "auth" / "views.py",
    ]
    assert paths
    for path in paths:
        imports = _imported_modules(ast.parse(path.read_text(encoding="utf-8")))
        assert not any(
            module.startswith(
                (
                    "ouro.auth.store",
                    "ouro.local.permissions",
                    "ouro.auth.drivers",
                    "ouro.auth.authorization",
                    "ouro.providers",
                    "ouro.bootstrap",
                )
            )
            for module in imports
        )


def test_auth_drivers_do_not_own_storage_configuration_or_host_interaction() -> None:
    for path in (PROJECT_ROOT / "ouro" / "auth" / "drivers").rglob("*.py"):
        imports = _imported_modules(ast.parse(path.read_text(encoding="utf-8")))
        assert not any(
            module.startswith(
                (
                    "ouro.auth.store",
                    "ouro.auth.credentials",
                    "ouro.auth.managed_requests",
                    "ouro.local.permissions",
                    "ouro.local.io",
                    "ouro.local.locks",
                    "ouro.config",
                    "ouro.app",
                    "ouro.providers",
                    "ouro.bootstrap",
                    "ouro.cli",
                    "ouro.tui",
                    "dev",
                    "webbrowser",
                )
            )
            for module in imports
        ), str(path)


def test_auth_cli_uses_login_operations_views_and_local_composition() -> None:
    path = PROJECT_ROOT / "ouro" / "cli" / "commands" / "provider_auth.py"
    imports = _imported_modules(ast.parse(path.read_text(encoding="utf-8")))
    assert not any(
        module.startswith(("ouro.auth", "ouro.config", "ouro.providers"))
        and module not in {"ouro.auth.views", "ouro.auth.operations"}
        for module in imports
    )


def test_auth_tui_uses_login_operations_and_views() -> None:
    path = PROJECT_ROOT / "ouro" / "tui" / "workflows" / "provider_auth.py"
    imports = _imported_modules(ast.parse(path.read_text(encoding="utf-8")))
    assert not any(
        module.startswith(("ouro.auth", "ouro.config", "ouro.providers", "ouro.local.io"))
        and module not in {"ouro.auth.views", "ouro.auth.operations"}
        for module in imports
    )


def test_cli_does_not_reach_through_runtime_to_session_store() -> None:
    violations: list[str] = []
    for path in (PROJECT_ROOT / "ouro" / "cli").rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if _attribute_path(node) in {"runtime.store", "self._runtime.store"}:
                violations.append(f"{path.relative_to(PROJECT_ROOT)} accesses the runtime store")

    assert violations == []


def _imported_modules(tree: ast.AST) -> list[str]:
    modules: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.append(node.module)
    return modules


def _dependency_group(module: str) -> str:
    if module == "ouro":
        return "__init__"
    parts = module.split(".")
    return ".".join(parts[1:3]) if parts[1] == "local" else parts[1]


def _attribute_path(node: ast.AST) -> str | None:
    parts: list[str] = []
    current = node
    while isinstance(current, ast.Attribute):
        parts.append(current.attr)
        current = current.value
    if isinstance(current, ast.Name):
        parts.append(current.id)
        return ".".join(reversed(parts))
    return None


def test_providers_borrow_only_the_request_authentication_port():
    violations = []
    for path in (PROJECT_ROOT / "ouro" / "providers").rglob("*.py"):
        for module in _imported_modules(ast.parse(path.read_text(encoding="utf-8"))):
            if module.startswith("ouro.auth") and module != "ouro.auth.request_auth":
                violations.append(f"{path.name}: {module}")
    assert violations == []


def test_openai_responses_codec_is_independent_of_authentication_transport_and_experiments():
    for name in (
        "openai_responses/codec.py",
        "openai_responses/items.py",
        "openai_responses/stream.py",
        "openai_responses/errors.py",
    ):
        path = PROJECT_ROOT / "ouro" / "providers" / name
        modules = _imported_modules(ast.parse(path.read_text(encoding="utf-8")))
        assert not any(
            module.startswith(
                (
                    "ouro.auth",
                    "ouro.config",
                    "ouro.app",
                    "dev",
                    "httpx",
                    "ouro.providers.http_transport",
                )
            )
            for module in modules
        ), name


def test_storage_ports_are_independent_of_application_and_hosts() -> None:
    paths = sorted((PROJECT_ROOT / "ouro/kernel/ports").rglob("*.py"))
    assert paths
    for path in paths:
        imports = _imported_modules(ast.parse(path.read_text(encoding="utf-8")))
        assert not any(
            module.startswith(("ouro.app", "ouro.adapters", "ouro.tui", "ouro.cli"))
            for module in imports
        ), path


def test_observation_services_do_not_depend_on_host_rendering() -> None:
    for folder in ("app/events", "app/sessions", "app/tasks", "mcp"):
        for path in (PROJECT_ROOT / "ouro" / folder).rglob("*.py"):
            imports = _imported_modules(ast.parse(path.read_text(encoding="utf-8")))
            assert not any(
                module.startswith(("ouro.tui", "ouro.cli", "textual", "rich")) for module in imports
            ), path


def test_question_form_hosts_only_depend_on_the_wire_contract() -> None:
    host = PROJECT_ROOT / "ouro" / "tui" / "workspace" / "interactions" / "forms.py"
    tree = ast.parse(host.read_text(encoding="utf-8"))
    tool_imports = {
        (node.module, alias.name)
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("ouro.tools")
        for alias in node.names
    }
    assert tool_imports == {("ouro.tools.builtin.ask_user", "parse_builtin_ask_user_request")}
    assert not any(
        alias.name.startswith("ouro.tools")
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    )

    contract = PROJECT_ROOT / "ouro" / "tools" / "builtin" / "ask_user.py"
    imports = _imported_modules(ast.parse(contract.read_text(encoding="utf-8")))
    assert {m for m in imports if m.startswith("ouro.")} <= {
        "ouro.serialization",
        "ouro.tools.base",
        "ouro.tools.builtin.common",
    }


def test_plugin_loaders_are_independent_of_host_composition() -> None:
    for name in ("ouro/adapters/plugins/loader.py", "ouro/adapters/plugins/host.py"):
        imports = _imported_modules(ast.parse((PROJECT_ROOT / name).read_text(encoding="utf-8")))
        assert not any(
            module.startswith(
                (
                    "ouro.app",
                    "ouro.local.processes",
                    "ouro.bootstrap",
                    "ouro.server",
                    "ouro.tui",
                    "ouro.cli",
                )
            )
            for module in imports
        ), name


def test_retired_transports_and_schema_migrators_are_absent() -> None:
    for name in (
        "application",
        "core",
        "sessions",
        "automation",
        "billing",
        "plugins",
        "resources",
        "local_application.py",
        "local_providers.py",
        "local_configuration.py",
        "sdk/plugins/v8.py",
    ):
        assert not (PROJECT_ROOT / "ouro" / name).exists(), name
    for folder, pattern in (
        ("ouro/sdk/plugins", "worker*.py"),
        ("ouro/plugins/worker", "*.py"),
        ("ouro_upgrade", "*.py"),
    ):
        assert not list((PROJECT_ROOT / folder).rglob(pattern))


def test_workflows_access_the_host_through_their_context() -> None:
    for path in (PROJECT_ROOT / "ouro/tui/workflows").glob("*.py"):
        if path.stem == "context":
            continue
        imports = _imported_modules(ast.parse(path.read_bytes()))
        assert not {"ouro.tui.app", "ouro.tui.runtime.client", "textual.app"}.intersection(
            imports
        ), path


def test_configuration_use_cases_do_not_depend_on_hosts() -> None:
    for path in (APPLICATION_DIR / "settings").glob("*.py"):
        imports = _imported_modules(ast.parse(path.read_text(encoding="utf-8")))
        assert not any(
            module.startswith(("ouro.tui", "ouro.cli", "ouro.local")) for module in imports
        ), str(path)
