"""Measure physical Python source lines and executable architecture limits."""

import argparse
import ast
import json
import subprocess
from collections.abc import Iterator
from pathlib import Path

from tests.architecture.refactor_boundaries import violations

ROOT = Path(__file__).resolve().parents[2]
PLUGIN_PACKAGES = (
    "ouro/plugins/",
    "ouro/sdk/plugins/",
    "ouro/application/plugins/",
    "ouro/app/plugins/",
    "ouro/adapters/plugins/",
    "ouro/builtin_plugins/",
)
ENGINE_PACKAGES = (
    "ouro/kernel/",
    "ouro/app/",
    "ouro/adapters/",
    "ouro/server/",
    "ouro/bootstrap.py",
)


def baseline_sources(revision: str) -> Iterator[tuple[str, bytes]]:
    listing = subprocess.check_output(["git", "ls-tree", "-rz", revision, "ouro"], cwd=ROOT)
    entries = []
    for entry in listing.split(b"\0"):
        if entry.endswith(b".py"):
            meta, _, filename = entry.partition(b"\t")
            entries.append((meta.split()[-1], filename.decode()))
    objects = subprocess.run(
        ["git", "cat-file", "--batch"],
        cwd=ROOT,
        input=b"".join(oid + b"\n" for oid, _ in entries),
        check=True,
        capture_output=True,
    ).stdout
    offset = 0
    for oid, name in entries:
        end = objects.index(b"\n", offset)
        actual, kind, size = objects[offset:end].split()
        if actual != oid or kind != b"blob":
            raise ValueError(f"unexpected source object for {name}")
        offset = end + 1
        yield name, objects[offset : offset + int(size)]
        offset += int(size) + 1


def line_totals(sources: Iterator[tuple[str, bytes]]) -> dict[str, int]:
    lines = {
        name: len(data.splitlines()) for name, data in sources if not name.startswith("ouro/tui/")
    }
    return {
        "core_files": len(lines),
        "core_lines": sum(lines.values()),
        "plugin_lines": sum(n for path, n in lines.items() if path.startswith(PLUGIN_PACKAGES)),
        "builtin_plugin_lines": sum(
            n for path, n in lines.items() if path.startswith("ouro/builtin_plugins/")
        ),
        "server_lines": sum(n for path, n in lines.items() if path.startswith("ouro/server/")),
    }


def measure(revision: str) -> dict:
    paths = sorted((ROOT / "ouro").rglob("*.py"))
    head = line_totals((p.relative_to(ROOT).as_posix(), p.read_bytes()) for p in paths)
    baseline = line_totals(baseline_sources(revision))
    files: dict[str, int] = {}
    constructors: dict[str, int] = {}
    binds = []
    ports = {}
    for path in paths:
        name = path.relative_to(ROOT).as_posix()
        if name.startswith("ouro/tui/"):
            continue
        source = path.read_bytes()
        files[name] = len(source.splitlines())
        for node in ast.walk(ast.parse(source, filename=name)):
            if (
                name == "ouro/bootstrap.py"
                and isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr.startswith("bind_")
            ):
                binds.append(node.lineno)
            if not isinstance(node, ast.ClassDef):
                continue
            methods = [
                m for m in node.body if isinstance(m, ast.FunctionDef | ast.AsyncFunctionDef)
            ]
            if name == "ouro/kernel/ports/storage.py" and node.name.endswith("Port"):
                ports[node.name] = len({m.name for m in methods})
            for method in methods:
                if method.name == "__init__":
                    a = method.args
                    constructors[name + "/" + node.name] = (
                        len(a.posonlyargs)
                        + len(a.args)
                        - 1
                        + len(a.kwonlyargs)
                        + bool(a.vararg)
                        + bool(a.kwarg)
                    )
    boundaries = violations(ROOT / "ouro")
    return {
        "baseline_revision": revision,
        "baseline": baseline,
        "working_tree": head,
        "reduction_percent": round(100 * (1 - head["core_lines"] / baseline["core_lines"]), 2),
        "largest_file": max(files.items(), key=lambda item: item[1]),
        "largest_constructor": max(constructors.items(), key=lambda item: item[1]),
        "largest_engine_file": max(
            (v, k) for k, v in files.items() if k.startswith(ENGINE_PACKAGES)
        ),
        "largest_engine_constructor": max(
            (v, k) for k, v in constructors.items() if k.startswith(ENGINE_PACKAGES)
        ),
        "storage_port_methods": ports,
        "bootstrap_bind_calls": binds,
        "app_acyclic": not any(item.startswith("app subpackage cycle") for item in boundaries),
        "engine_boundary_violations": boundaries,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", default="f7361e8")
    print(json.dumps(measure(parser.parse_args().baseline), indent=2))
