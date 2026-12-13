"""Count physical Python lines, host methods and private access in TUI tests."""

import argparse
import ast
import json
import re
from pathlib import Path

from tests.architecture.tui_boundaries import construction_parameters

ROOT = Path(__file__).resolve().parents[2]


def measure(root: Path = ROOT) -> dict[str, int]:
    tui = root / "ouro/tui"
    lines = {p: len(p.read_bytes().splitlines()) for p in tui.rglob("*.py")}
    totals = {
        "tui_lines": sum(lines.values()),
        "tui_files": len(lines),
        "root_files": sum(path.parent == tui for path in lines),
    }
    totals["workspace_top_files"] = sum(path.parent == tui / "workspace" for path in lines)
    sizes_by_kind = {
        key: 0
        for key in (
            "max_constructor_params",
            "max_internal_constructor_params",
            "max_factory_params",
            "workspace_max_constructor_params",
            "workspace_max_factory_params",
        )
    }
    for path in lines:
        module = ".".join(path.relative_to(root).with_suffix("").parts)
        for name, count in construction_parameters(ast.parse(path.read_bytes()), module):
            constructor = name.endswith(".__init__")
            key = "max_constructor_params" if constructor else "max_factory_params"
            sizes_by_kind[key] = max(sizes_by_kind[key], count)
            if path.parent == tui / "workspace":
                sizes_by_kind["workspace_" + key] = max(sizes_by_kind["workspace_" + key], count)
            if constructor and name != "OuroTuiApp.__init__":
                sizes_by_kind["max_internal_constructor_params"] = max(
                    sizes_by_kind["max_internal_constructor_params"], count
                )
    totals.update(sizes_by_kind)
    runtime = {path: count for path, count in lines.items() if tui / "runtime" in path.parents}
    totals["runtime_lines"] = sum(runtime.values())
    totals["runtime_files"] = len(runtime)
    for package in ("ui", "workflows", "workspace"):
        sizes = {
            "_".join(path.relative_to(tui / package).with_suffix("").parts): count
            for path, count in sorted(lines.items())
            if tui / package in path.parents
        }
        totals[f"{package}_lines"] = sum(sizes.values())
        totals[f"{package}_files"] = len(sizes)
        for name, count in sizes.items():
            if not name.endswith("__init__"):
                totals[f"{package}_{name}_lines"] = count
    menu = tui / "ui/menu.py"
    if menu in lines:
        choice = next(
            node
            for node in ast.parse(menu.read_bytes()).body
            if isinstance(node, ast.ClassDef) and node.name == "ChoiceScreen"
        )
        totals["choice_screen_lines"] = (choice.end_lineno or choice.lineno) - choice.lineno + 1
    for module, host in (
        ("app", "OuroTuiApp"),
        ("session_gateway", "SessionGateway"),
        ("config_gateway", "ConfigGateway"),
        ("client", "HostClient"),
    ):
        path = (tui if module == "app" else tui / "runtime") / f"{module}.py"
        totals[f"{module}_lines"] = lines.get(path, 0)
        body = ast.parse(path.read_bytes()).body if path in lines else ()
        totals[f"{module}_methods"] = sum(
            isinstance(method, ast.FunctionDef | ast.AsyncFunctionDef)
            for cls in body
            if isinstance(cls, ast.ClassDef) and cls.name == host
            for method in cls.body
        )

    totals["gateway_lines"] = sum(
        totals[f"{key}_lines"] for key in ("session_gateway", "config_gateway", "client")
    )
    # Include Python snippets executed by subprocess tests.
    accesses = [
        name
        for path in (root / "tests/tui").rglob("*.py")
        for name in re.findall(r"\bapp\.(_\w+)", path.read_text(encoding="utf-8"))
    ]
    totals["app_private_accesses"] = len(accesses)
    totals["app_private_names"] = len(set(accesses))
    return totals


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT, help="Checkout to measure")
    print(json.dumps(measure(parser.parse_args().root), indent=2))
