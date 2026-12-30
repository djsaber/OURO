"""Dependency and size limits for the domain, engine and host boundaries."""

from __future__ import annotations

import ast
import sys
from collections.abc import Iterator
from graphlib import CycleError, TopologicalSorter
from importlib.util import resolve_name
from pathlib import Path
from typing import TypeGuard

LAYERED_ROOTS = {"kernel", "app", "adapters", "server", "bootstrap"}
APP_LAYER = {
    "events": 1,
    "extensions": 1,
    "sessions": 2,
    "context": 2,
    "execution": 2,
    "agents": 3,
    "tasks": 3,
    "settings": 3,
    "plugins": 3,
    "engine": 4,
}


def imported_modules(tree: ast.Module, package: str, modules: set[str]) -> Iterator[str]:
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            parent = resolve_name("." * node.level + (node.module or ""), package)
            for alias in node.names:
                child = f"{parent}.{alias.name}"
                yield child if child in modules else parent


def _dependencies(source: list[str], target: str, graph: dict[str, set[str]]) -> str | None:
    root = source[1]
    parts = target.split(".")
    if parts[0] != "ouro":
        if (root == "kernel" or source[1:3] == ["adapters", "sqlite"]) and (
            parts[0] not in sys.stdlib_module_names
        ):
            return f"{root} imports external package {target}"
        return None
    dest = parts[1] if len(parts) > 1 else ""
    if root == "cli" and dest == "tui":
        return f"cli imports {target}"
    if root == "sdk" and dest != "sdk":
        return f"sdk imports {target}"
    if root == "kernel" and dest != "kernel":
        return f"kernel imports {target}"
    if root == "server" and dest not in {"server", "kernel", "bootstrap"}:
        endpoint_files = source[2:] == ["discovery"] and target in {
            "ouro.local.locks",
            "ouro.local.permissions",
        }
        client_home = source[2:] == ["client"] and target == "ouro.local.home"
        if target != "ouro.app.engine" and not endpoint_files and not client_home:
            return f"server imports {target}"
    if root == "adapters":
        if dest == "adapters" and source[2:3] != parts[2:3]:
            return f"cross-adapter import {target}"
        if source[2:] == ["sqlite"] and target in {"ouro.local.home", "ouro.local.locks"}:
            return None  # The store entry point resolves home and reserves replacement locks.
        if dest not in {"kernel", "adapters"} and not (
            source[2:3] == ["plugins"] and dest == "sdk"
        ):
            return f"adapter imports {target}"
    if root == "app":
        if dest not in {"kernel", "app"}:
            return f"app imports {target}"
        # Include package initializers, type-checking blocks, and local imports.
        if dest == "app":
            caller = source[2] if len(source) > 2 else "__init__"
            callee = parts[2] if len(parts) > 2 else "__init__"
            if caller != callee:
                graph.setdefault(caller, set()).add(callee)
                if (
                    caller in APP_LAYER
                    and callee in APP_LAYER
                    and APP_LAYER[caller] < APP_LAYER[callee]
                ):
                    return f"upward app dependency {caller} -> {callee}"
    return None


def module_paths(ouro: Path) -> dict[str, Path]:
    return {
        ".".join(path.relative_to(ouro.parent).with_suffix("").parts).removesuffix(
            ".__init__"
        ): path
        for path in ouro.rglob("*.py")
    }


def module_names(paths: dict[str, Path]) -> set[str]:
    modules = set(paths)
    # Include namespace packages when resolving imports such as 'from ouro import adapters'.
    for name in paths:
        while "." in name:
            name = name.rpartition(".")[0]
            modules.add(name)
    return modules


def violations(ouro: Path) -> list[str]:
    paths = module_paths(ouro)
    modules = module_names(paths)
    errors = []
    graph: dict[str, set[str]] = {}
    dataclasses: dict[str, tuple[list[str], dict[str, bool], bool]] = {}
    for name, path in paths.items():
        source = name.split(".")
        if len(source) < 2 or source[1] == "tui":
            continue
        if source[1] == "app" and len(source) > 2 and source[2] not in APP_LAYER:
            errors.append(f"{name}: unassigned app layer for {source[2]}")
        code = path.read_text(encoding="utf-8")
        tree = ast.parse(code, filename=str(path))
        package = name if path.name == "__init__.py" else name.rpartition(".")[0]
        dataclasses.update(_dataclass_definitions(tree, name, package))
        for target in set(imported_modules(tree, package, modules)):
            if problem := _dependencies(source, target, graph):
                errors.append(f"{name}: {problem}")
        if source[1] == "sdk":
            continue
        if len(code.splitlines()) > 800:
            errors.append(f"{name}: exceeds 800 lines")
        for node in ast.walk(tree):
            if source[1] == "kernel" and _host_identifier(node):
                errors.append(f"{name}:{node.lineno}: kernel contains plugin host identity")
            if (
                source[1] == "bootstrap"
                and isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr.startswith("bind_")
            ):
                errors.append(f"{name}:{node.lineno}: post-construction {node.func.attr} call")
            if isinstance(node, ast.ClassDef):
                methods = [
                    child
                    for child in node.body
                    if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef)
                ]
                if name == "ouro.kernel.ports.storage":
                    count = len({method.name for method in methods})
                    if count > 12:
                        errors.append(f"{name}.{node.name}: {count} methods (limit 12)")
                for method in methods:
                    if method.name == "__init__":
                        args = method.args
                        count = (
                            len(args.posonlyargs)
                            + len(args.args)
                            - 1
                            + len(args.kwonlyargs)
                            + int(args.vararg is not None)
                            + int(args.kwarg is not None)
                        )
                        if count > 8:
                            errors.append(
                                f"{name}.{node.name}: {count} constructor parameters (limit 8)"
                            )
    try:
        tuple(TopologicalSorter(graph).static_order())
    except CycleError as exc:
        errors.append("app subpackage cycle: " + " -> ".join(exc.args[1]))

    def init_fields(name: str) -> dict[str, bool]:
        bases, declared, _ = dataclasses[name]
        inherited: dict[str, bool] = {}
        for base in reversed(bases):
            if base in dataclasses:
                inherited.update(init_fields(base))
        return inherited | declared

    for name, (_, _, generates_init) in dataclasses.items():
        if name.split(".")[1] not in {"app", "adapters", "server"}:
            continue
        if generates_init and (count := sum(init_fields(name).values())) > 8:
            errors.append(f"{name}: {count} dataclass init fields (limit 8)")
    return sorted(errors)


def _dataclass_definitions(tree: ast.Module, module: str, package: str):
    aliases = {}
    for item in tree.body:
        if isinstance(item, ast.ImportFrom):
            parent = resolve_name("." * item.level + (item.module or ""), package)
            for alias in item.names:
                aliases[alias.asname or alias.name] = f"{parent}.{alias.name}"
        elif isinstance(item, ast.Import):
            for alias in item.names:
                root = alias.name.split(".")[0]
                aliases[alias.asname or root] = alias.name if alias.asname else root

    def symbol(expr: ast.expr) -> str:
        path = ast.unparse(expr).strip("'\"").partition("[")[0]
        root, dot, rest = path.partition(".")
        return aliases.get(root, f"{module}.{root}") + dot + rest

    def init_enabled(expr: ast.expr | None) -> bool:
        return not isinstance(expr, ast.Call) or not any(
            k.arg == "init" and isinstance(k.value, ast.Constant) and k.value.value is False
            for k in expr.keywords
        )

    result = {}
    for cls in (n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)):
        for decorator in cls.decorator_list:
            target = decorator.func if isinstance(decorator, ast.Call) else decorator
            if symbol(target) != "dataclasses.dataclass":
                continue
            fields = {}
            for f in cls.body:
                if isinstance(f, ast.AnnAssign) and isinstance(f.target, ast.Name):
                    excluded = symbol(f.annotation) in {"typing.ClassVar", "dataclasses.KW_ONLY"}
                    if (
                        isinstance(f.value, ast.Call)
                        and symbol(f.value.func) == "dataclasses.field"
                    ):
                        excluded |= not init_enabled(f.value)
                    fields[f.target.id] = not excluded
            result[f"{module}.{cls.name}"] = (
                [symbol(b) for b in cls.bases],
                fields,
                init_enabled(decorator),
            )
    return result


def _host_identifier(node: ast.AST) -> TypeGuard[ast.expr | ast.arg | ast.keyword]:
    match node:
        case (
            ast.Name(id=value)
            | ast.Attribute(attr=value)
            | ast.arg(arg=value)
            | ast.keyword(arg=value)
        ):
            return value in HOST_IDENTIFIERS
        case ast.Constant(value=str() as value):
            return value in HOST_IDENTIFIERS
    return False


HOST_IDENTIFIERS = {"plugin_id", "generation_id", "package_digest", "execution_contract_hash"}
