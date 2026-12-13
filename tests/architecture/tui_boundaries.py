"""Enforce TUI dependency direction and reject import cycles."""

import ast
import sys
from collections.abc import Iterator
from graphlib import CycleError, TopologicalSorter
from pathlib import Path

from tests.architecture.refactor_boundaries import (
    _dataclass_definitions,
    imported_modules,
    module_names,
    module_paths,
)

ROOT_FILES = {"__init__.py", "entry.py", "app.py"}
WORKSPACE_VIEWS = {"composer", "conversation", "interactions", "welcome"}
UI_PACKAGES = sys.stdlib_module_names | {"textual", "rich"}


def construction_parameters(tree: ast.Module, module: str) -> Iterator[tuple[str, int]]:
    """Inspect explicit constructors, factories and generated coordinator initializers."""
    package = module.rpartition(".")[0]
    records = _dataclass_definitions(tree, module, package)
    owners = {}
    for cls in (node for node in ast.walk(tree) if isinstance(node, ast.ClassDef)):
        methods = {m.name: m for m in cls.body if isinstance(m, ast.FunctionDef)}
        if "__init__" in methods:
            owners[methods["__init__"]] = cls.name
            continue
        record = records.get(f"{module}.{cls.name}")
        if not record or not record[2]:
            continue
        # The window wires top-level workspace objects and identity-based workflow controllers.
        if package == "ouro.tui.workspace" or any(
            isinstance(decorator, ast.Call)
            and any(
                k.arg == "eq" and isinstance(k.value, ast.Constant) and k.value.value is False
                for k in decorator.keywords
            )
            for decorator in cls.decorator_list
        ):
            yield f"{cls.name}.__init__", sum(record[1].values())

    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        if isinstance(node, ast.FunctionDef) and node in owners:
            name = f"{owners[node]}.__init__"
        elif node.name.lstrip("_").startswith(
            ("build_", "create_", "make_", "load_", "new_")
        ) or any(
            isinstance(item, ast.Name) and item.id == "classmethod" for item in node.decorator_list
        ):
            name = node.name
        else:
            continue
        args = node.args
        positional = args.posonlyargs + args.args
        implicit = bool(positional and positional[0].arg in {"self", "cls"})
        yield (
            name,
            len(positional)
            - int(implicit)
            + len(args.kwonlyargs)
            + int(args.vararg is not None)
            + int(args.kwarg is not None),
        )


def _cycles(graph: dict[str, set[str]], path: tuple[str, ...]) -> Iterator[tuple[str, ...]]:
    """Visit each directed cycle once, starting at its alphabetically first member."""
    for target in sorted(graph.get(path[-1], ())):
        if target == path[0]:
            yield path
        elif target > path[0] and target not in path:
            yield from _cycles(graph, (*path, target))


def check_tui(ouro: Path) -> tuple[list[str], list[tuple[str, ...]]]:
    paths = module_paths(ouro)
    modules = module_names(paths)
    modules.update({"ouro.server", "ouro.bootstrap", "ouro.app"})
    modules.update(
        f"ouro.tui.{part}"
        for part in ("ui", "terminal", "runtime", "workspace", "workflows", "app")
    )
    modules.update(f"ouro.tui.workspace.{part}" for part in WORKSPACE_VIEWS)
    modules.add("ouro.tui.runtime.client")
    packages: dict[str, set[str]] = {}
    internal: dict[str, set[str]] = {}
    errors = [
        f"Unexpected TUI root file: {path.name}"
        for path in (ouro / "tui").glob("*.py")
        if path.name not in ROOT_FILES
    ]
    workspace_files = len(list((ouro / "tui/workspace").glob("*.py")))
    if workspace_files > 10:
        errors.append(f"TUI workspace has {workspace_files} top-level Python files (limit 10)")
    for name, path in paths.items():
        if name != "ouro.tui" and not name.startswith("ouro.tui."):
            continue
        source = name.split(".")[2:]
        owner = source[0] if source else "__init__"
        view = owner == "workspace" and len(source) > 1 and source[1] in WORKSPACE_VIEWS
        package = name if path.name == "__init__.py" else name.rpartition(".")[0]
        tree = ast.parse(path.read_bytes(), filename=str(path))
        if name == "ouro.tui.app" and len(path.read_bytes().splitlines()) > 550:
            errors.append("TUI app exceeds 550 lines")
        for constructor, count in construction_parameters(tree, name):
            limit = 6 if owner == "workspace" and not view and len(source) == 2 else 8
            if name == "ouro.tui.app" and constructor == "OuroTuiApp.__init__":
                limit = 10
            if count > limit:
                errors.append(f"{name}.{constructor} takes {count} parameters (limit {limit})")
        if view and any(
            isinstance(node, ast.ImportFrom)
            and any(alias.name == "HostClient" for alias in node.names)
            for node in ast.walk(tree)
        ):
            errors.append(f"{name} imports HostClient")
        for target in set(imported_modules(tree, package, modules)):
            if owner == "ui" and target.partition(".")[0] not in UI_PACKAGES:
                if target.split(".")[:3] not in (
                    ["ouro", "tui", "ui"],
                    ["ouro", "tui", "terminal"],
                ):
                    errors.append(f"{name} imports {target}")
            if (
                owner == "runtime" or name == "ouro.tui.workspace.conversation.buffer"
            ) and target.partition(".")[0] == "textual":
                errors.append(f"{name} imports {target}")
            if (
                owner == "terminal"
                and target.startswith("ouro.")
                and target.split(".")[1] not in {"tui", "kernel"}
            ):
                errors.append(f"{name} imports {target}")
            if not target.startswith("ouro.tui."):
                continue
            internal.setdefault(name, set()).add(target)
            dest = target.split(".")[2:]
            other = dest[0]
            if owner != other:
                packages.setdefault(owner, set()).add(other)
                if (
                    owner in {"terminal", "runtime"}
                    or owner == "workflows"
                    and other in {"app", "workspace"}
                ):
                    errors.append(f"{name} imports {target}")
            elif (
                owner == "workspace" and len(source) > 1 and len(dest) > 1 and source[1] != dest[1]
            ):
                packages.setdefault(f"workspace.{source[1]}", set()).add(f"workspace.{dest[1]}")
            if view and (other in {"workflows", "app"} or dest[:2] == ["runtime", "client"]):
                errors.append(f"{name} imports {target}")
            if (
                name == "ouro.tui.workspace.conversation.buffer"
                and target.startswith("ouro.tui.workspace.conversation.")
                and dest[-1] in {"history", "layout", "view", "renderer"}
            ):
                errors.append(f"{name} imports {target}")

    try:
        tuple(TopologicalSorter(internal).static_order())
    except CycleError as exc:
        errors.append("TUI module cycle: " + " -> ".join(exc.args[1]))

    cycles = [cycle for owner in sorted(packages) for cycle in _cycles(packages, (owner,))]
    for cycle in cycles:
        errors.append("TUI package cycle: " + " -> ".join((*cycle, cycle[0])))
    return sorted(errors), cycles


if __name__ == "__main__":
    problems, cycles = check_tui(Path(__file__).resolve().parents[2] / "ouro")
    for cycle in sorted(cycles, key=len):
        print(" -> ".join((*cycle, cycle[0])))
    if problems:
        raise SystemExit("\n".join(problems))
