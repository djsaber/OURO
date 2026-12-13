from __future__ import annotations

import argparse
import asyncio
import json
from argparse import Namespace
from dataclasses import asdict
from pathlib import Path
from typing import Any
from urllib.parse import quote

from ouro.cli.io import print_json, report_error
from ouro.kernel.errors import ConflictError, OuroError
from ouro.local import resolve_home
from ouro.local.permissions import reject_link, restrict_to_user


def add_plugin_parser(subparsers: argparse._SubParsersAction) -> None:
    plugin = subparsers.add_parser("plugin", help="Manage OURO plugins")
    commands = plugin.add_subparsers(dest="plugin_command", required=True)

    scaffold = commands.add_parser("scaffold", help="Create a minimal local user plugin")
    scaffold.add_argument("destination")
    scaffold.add_argument("--plugin-id", required=True)
    scaffold.add_argument("--name", required=True)
    _add_plugin_output(scaffold)

    validate = commands.add_parser("validate", help="Validate a plugin package without installing")
    validate.add_argument("source")
    _add_plugin_source_args(validate)
    _add_plugin_output(validate)

    report = commands.add_parser("import-report", help="Inspect portable community resources")
    report.add_argument("source")
    _add_plugin_output(report)

    list_parser = commands.add_parser("list", help="List installed plugins")
    _add_plugin_output(list_parser)
    show = commands.add_parser("show", help="Show plugin provenance and state")
    show.add_argument("plugin_id")
    _add_plugin_output(show)

    configuration = commands.add_parser(
        "configuration", help="Inspect a plugin configuration contract"
    )
    configuration.add_argument("plugin_id")
    configuration.add_argument(
        "--export",
        dest="export_path",
        help="Export a complete JSON editing draft, including saved keys",
    )
    _add_plugin_output(configuration)

    list_commands = commands.add_parser("commands", help="List active plugin commands")
    _add_plugin_output(list_commands)
    run_command = commands.add_parser("run-command", help="Run an active plugin command")
    run_command.add_argument("command_id")
    run_command.add_argument("argument", nargs="?", default="")
    run_command.add_argument("--session", dest="session_id")
    run_command.add_argument("--workspace")
    _add_plugin_output(run_command)

    install = commands.add_parser("install", help="Install a Python plugin package")
    install.add_argument("source")
    install.add_argument("--plugin-id", help="Name for this package")
    _add_plugin_source_args(install)
    _add_plugin_mutation_args(install)

    configure = commands.add_parser("configure", help="Set validated plugin configuration")
    configure.add_argument("plugin_id")
    config_input = configure.add_mutually_exclusive_group()
    config_input.add_argument("--values", help="Complete JSON values object")
    config_input.add_argument("--file", help="Complete JSON draft exported by plugin configuration")
    configure.add_argument(
        "--credentials",
        help='JSON slot bindings: "env:VARIABLE" or {"type":"inline","value":"key"}',
    )
    configure.add_argument(
        "--expected-revision", help="Require this configuration editing baseline"
    )
    _add_plugin_mutation_args(configure)

    for name in ("enable", "disable", "restart", "check"):
        command = commands.add_parser(name, help=f"{name.title()} a plugin")
        command.add_argument("plugin_id")
        _add_plugin_output(command)

    update = commands.add_parser("update", help="Update the installed package")
    update.add_argument("plugin_id")
    update.add_argument("source")
    _add_plugin_source_args(update)
    _add_plugin_request_id(update)
    _add_plugin_output(update)

    reload_parser = commands.add_parser(
        "reload",
        help="Update a local development package",
    )
    reload_parser.add_argument("plugin_id")
    reload_parser.add_argument("source")
    _add_plugin_source_args(reload_parser)
    _add_plugin_request_id(reload_parser)
    _add_plugin_output(reload_parser)

    remove = commands.add_parser("remove", help="Remove an install while retaining data")
    remove.add_argument("plugin_id")
    remove.add_argument("--purge-data", action="store_true")
    _add_plugin_request_id(remove)
    _add_plugin_output(remove)

    purge = commands.add_parser(
        "purge-data", help="Delete a disabled or uninstalled plugin's private data"
    )
    purge.add_argument("plugin_id")
    _add_plugin_output(purge)

    maintain = commands.add_parser("maintain", help="Run a command on disabled private plugin data")
    maintain.add_argument("plugin_id")
    maintain.add_argument("--timeout", type=float, default=300, help="Command timeout in seconds")
    _add_plugin_output(maintain)
    maintain.add_argument("--execute", nargs=argparse.REMAINDER, required=True, help="Command argv")

    gc = commands.add_parser("gc", help="Remove unreferenced plugin cache entries")
    _add_plugin_output(gc)


def _add_plugin_source_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--ref")
    parser.add_argument("--subdirectory")


def _add_plugin_mutation_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--preview", action="store_true")
    _add_plugin_request_id(parser)
    _add_plugin_output(parser)


def _add_plugin_request_id(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--request-id",
        help="Audit correlation id; it does not deduplicate repeated requests",
    )


def _add_plugin_output(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--home", metavar="HOME", help="Override OURO_HOME")
    parser.add_argument("--json", action="store_true")


def run_plugin_command(args: Namespace) -> int:
    try:
        result = asyncio.run(_execute(args))
        if args.json:
            print_json(result)
        elif isinstance(result, list):
            for row in result:
                print(
                    "\t".join(str(row[k]) for k in ("name", "status", "description") if row.get(k))
                )
        else:
            print_json(result, indent=2)
        return int(
            isinstance(result, dict)
            and (
                (args.plugin_command != "validate" and result.get("valid") is False)
                or result.get("status") == "failed"
            )
        )
    except (ValueError, KeyError, RuntimeError, OSError, OuroError) as exc:
        return report_error(exc, json_mode=args.json)


async def _execute(args: Namespace) -> Any:
    from ouro.server.client import EngineClient

    command = args.plugin_command
    home = resolve_home(args.home)
    if command in {"list", "show"} and not (home / "engine.json").exists():
        from ouro.bootstrap import plugin_store

        store = plugin_store(home)
        if command == "list":
            return [store.describe(package) for package in store.list()]
        return store.describe(store.get(args.plugin_id))
    if command == "validate":
        from ouro.adapters.plugins.sources import PluginSourceMaterializer, source_provider
        from ouro.adapters.plugins.store import check_package

        try:
            with PluginSourceMaterializer(
                source_provider(args.source, ref=args.ref, subdirectory=args.subdirectory)
            ) as package:
                return check_package(package.root)
        except (ValueError, OSError) as exc:
            return {
                "valid": False,
                "diagnostics": [{"code": "plugin_validation_failed", "message": str(exc)}],
            }
    if command == "scaffold":
        from tempfile import TemporaryDirectory

        from ouro.adapters.plugins.store import validate_owner

        validate_owner(args.plugin_id)
        path = Path(args.destination).expanduser().absolute()
        if path.exists():
            raise FileExistsError(f"Scaffold destination already exists: {path}")
        path.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=path.parent) as staging:
            directory = Path(staging) / "package"
            directory.mkdir()
            (directory / "pyproject.toml").write_text(
                f'[project]\nname = {json.dumps(args.plugin_id)}\nversion = "0.1.0"\n\n'
                f"[tool.ouro]\ndisplay-name = {json.dumps(args.name, ensure_ascii=False)}\n",
                encoding="utf-8",
            )
            (directory / "plugin.py").write_text(
                "from ouro.sdk.plugins import Capabilities, PluginRegistration, StandaloneCommand\n"
                "\n\nasync def hello(context, argument):\n"
                "    return f'Hello, {argument.strip() or \"OURO\"}!'\n"
                "\n\ndef register(context):\n"
                "    command = StandaloneCommand('hello', 'Return a greeting.', hello)\n"
                "    return PluginRegistration(Capabilities(commands=(command,)))\n",
                encoding="utf-8",
            )
            directory.rename(path)
        return {"plugin_id": args.plugin_id, "root": str(path)}
    if command in {"configuration", "configure"}:
        return await _configuration(args, home)
    if command in {"maintain", "purge-data", "gc", "import-report"}:
        return await _maintenance(args, home)
    async with await EngineClient.connect(home) as client:
        if command in {"install", "update", "reload"}:
            return await client.publish_plugin(
                args.source,
                owner=getattr(args, "plugin_id", None),
                ref=args.ref,
                subdirectory=args.subdirectory,
                update=command in {"update", "reload"},
                preview=getattr(args, "preview", False),
            )
        if command == "list":
            return await client.request("GET", "/v1/plugins")
        if command in {"commands", "run-command"}:
            commands = await client.request("GET", "/v1/plugins/commands")
            if command == "commands":
                return commands
            selected = next((c for c in commands if c["command_id"] == args.command_id), None)
            if selected is None:
                raise ValueError(f"Unknown command: {args.command_id}")
            name = quote(selected["name"], safe="")
            if selected["requires_session"] and not args.session_id:
                raise ValueError("The command requires --session")
            url = (
                f"/v1/sessions/{quote(args.session_id, safe='')}/commands/{name}"
                if args.session_id
                else f"/v1/plugins/commands/{name}"
            )
            result = await client.request(
                "POST", url, argument=args.argument, workspace=args.workspace
            )
            return {
                "command_id": args.command_id,
                "output": result["content"],
                "data": result.get("data", {}),
                "input_ids": result.get("input_ids", []),
            }
        base = "/v1/plugins/" + quote(args.plugin_id, safe="")
        if command in {"show", "check"}:
            return await client.request("GET", base)
        if command in {"enable", "disable"}:
            return await client.request("PATCH", base, enabled=command == "enable")
        if command == "restart":
            return await client.request("POST", base + "/restart")
        if command == "remove":
            removed = await client.request("DELETE", base)
            if args.purge_data:
                from ouro.bootstrap import maintain_plugin_data

                await maintain_plugin_data(home, args.plugin_id, None)
            return removed
        raise ValueError(f"Unknown plugin command: {command}")


async def _configuration(args: Namespace, home: Path) -> dict[str, Any]:
    from ouro.bootstrap import plugin_store
    from ouro.config.plugin_settings import PluginConfigurationCandidate, PluginConfigurationView
    from ouro.server.client import EngineClient

    command = args.plugin_command
    base = "/v1/plugins/" + quote(args.plugin_id, safe="")
    draft = None
    if command == "configure" and args.file:
        draft = PluginConfigurationCandidate.model_validate_json(Path(args.file).read_text("utf-8"))
        if draft.plugin_id != args.plugin_id:
            raise ValueError("The configuration draft does not match the target plugin")
    store = plugin_store(home)
    view = PluginConfigurationView.model_validate(store.configuration(args.plugin_id))
    candidate = draft or view.candidate()
    if command == "configuration":
        if args.export_path:
            path = Path(args.export_path)
            reject_link(path)
            path.touch(mode=0o600, exist_ok=True)
            restrict_to_user(path)
            path.write_text(
                candidate.model_dump_json(indent=2, context={"include_secrets": True}) + "\n",
                "utf-8",
            )
        return view.model_dump(mode="json")
    body = candidate.model_dump(mode="json", context={"include_secrets": True})
    if args.values:
        body["values"] = json.loads(args.values)
    if args.credentials:
        body["credential_refs"] = json.loads(args.credentials)
    if args.expected_revision is not None:
        body["revision"] = args.expected_revision
    candidate = PluginConfigurationCandidate.model_validate(body)
    preview = store.preview(
        args.plugin_id, body["values"], body["credential_refs"], candidate.revision
    )
    if args.preview or not preview["valid"]:
        candidate = candidate.model_copy(update={"values": preview["values"]})
        return {k: preview[k] for k in ("valid", "issues", "changed")} | {
            "candidate": candidate.model_dump(mode="json"),
            "scope": "current_host",
        }
    async with await EngineClient.connect(home) as client:
        try:
            saved = await client.request(
                "PATCH",
                base,
                config=candidate.values,
                credential_refs=body["credential_refs"],
                revision=candidate.revision,
            )
        except ConflictError as exc:
            return {
                "valid": False,
                "issues": [{"code": "configuration_conflict", "message": str(exc)}],
            }
    return {
        "plugin_id": args.plugin_id,
        "status": saved["status"],
        "changed": saved["changed"],
        "outcome": ("published" if saved["enabled"] else "saved")
        if saved["changed"]
        else "unchanged",
    }


async def _maintenance(args: Namespace, home: Path) -> Any:
    from ouro.server.client import EngineClient

    if args.plugin_command == "import-report":
        from ouro.adapters.plugins.community import inspect_community_package

        report = inspect_community_package(args.source)
        return asdict(report) | {
            "outcome_counts": {
                kind: sum(item.outcome == kind for item in report.items)
                for kind in ("supported", "converted", "ignored", "incompatible")
            }
        }
    if args.plugin_command == "gc":
        async with await EngineClient.connect(home) as client:
            return await client.request("POST", "/v1/plugins/collect")
    from ouro.bootstrap import maintain_plugin_data

    return await maintain_plugin_data(
        home, args.plugin_id, getattr(args, "execute", None), getattr(args, "timeout", 300)
    )
