"""Measure constructor sizes in the TUI source tree."""

import ast
from collections.abc import Iterator

from dev.architecture.refactor_boundaries import _dataclass_definitions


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
