from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from ouro.cli.arguments import (
    add_command_options,
    add_home_option,
    output_options,
)
from ouro.cli.io import print_json, report_error
from ouro.kernel.errors import OuroError
from ouro.kernel.redaction import redact_text
from ouro.local import resolve_home
from ouro.mcp import MCPServerConfigUpdate

if TYPE_CHECKING:
    from ouro.mcp import MCPServerConfig, MCPServerConfigUpdate


def add_mcp_parser(subparsers: argparse._SubParsersAction) -> None:
    mcp_parser = subparsers.add_parser("mcp", help="Manage MCP servers")
    mcp_subparsers = mcp_parser.add_subparsers(dest="mcp_command", required=True)

    list_parser = mcp_subparsers.add_parser("list", help="List MCP servers")
    add_command_options(list_parser)

    show_parser = mcp_subparsers.add_parser("show", help="Show an MCP server")
    show_parser.add_argument("server_name", help="MCP display name (exact match)")
    add_command_options(show_parser)

    set_parser = mcp_subparsers.add_parser("set", help="Create or update an MCP server")
    set_parser.add_argument("server_name", help="MCP display name (exact match)")
    add_home_option(set_parser)
    set_parser.add_argument("--name", help="New display name")
    set_parser.add_argument("--transport", choices=("stdio", "http", "sse"))
    set_parser.add_argument(
        "--command",
        dest="mcp_executable",
        help="Executable for stdio transport",
    )
    _add_replaceable_option(
        set_parser,
        "arg",
        "args",
        clear_option="args",
        help_text="stdio argument",
    )
    _add_replaceable_option(
        set_parser,
        "env",
        "env",
        clear_option="env",
        value_type=_key_value,
        metavar="NAME=VALUE",
        help_text="stdio environment entry",
    )
    _add_replaceable_option(
        set_parser,
        "inherit-env",
        "inherit_env",
        clear_option="inherit-env",
        metavar="NAME",
        help_text="inherited stdio environment variable",
    )
    cwd_group = set_parser.add_mutually_exclusive_group()
    cwd_group.add_argument("--cwd", help="Working directory for stdio transport")
    cwd_group.add_argument("--clear-cwd", action="store_true", help="Clear stdio working directory")
    set_parser.add_argument("--url", help="URL for HTTP or SSE transport")
    _add_replaceable_option(
        set_parser,
        "header",
        "headers",
        clear_option="headers",
        value_type=_key_value,
        metavar="NAME=VALUE",
        help_text="remote request header",
    )
    _add_replaceable_option(
        set_parser,
        "credential",
        "credentials",
        clear_option="credentials",
        value_type=_key_value,
        metavar="TARGET=REFERENCE",
        help_text="credential target and env:NAME or inline:VALUE reference",
    )
    set_parser.add_argument(
        "--enabled",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Enable or disable the server",
    )
    set_parser.add_argument(
        "--auto-start",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Start the server with the runtime",
    )
    set_parser.add_argument(
        "--auto-reconnect",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Reconnect after connection loss",
    )
    set_parser.add_argument("--max-reconnect-attempts", type=int)
    set_parser.add_argument("--reconnect-backoff", type=float, metavar="SECONDS")
    set_parser.add_argument("--timeout", type=float, metavar="SECONDS")
    set_parser.add_argument("--health-check-interval", type=float, metavar="SECONDS")
    set_parser.add_argument(
        "--policy",
        choices=("allow", "ask", "deny", "clear"),
        help="Server-level tool policy override, or clear to reset",
    )
    policies = set_parser.add_mutually_exclusive_group()
    policies.add_argument(
        "--tool-policy",
        dest="tool_policies",
        action="append",
        type=_tool_policy_override,
        metavar="REMOTE_TOOL=allow|ask|deny|clear",
        help="Set or clear one tool policy. Repeat for other tools. Unspecified policies are kept.",
    )
    policies.add_argument(
        "--clear-tool-policies", action="store_true", help="Clear all per-tool policy overrides"
    )
    set_parser.add_argument(
        "--trust-annotations",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Trust remote MCP readOnlyHint annotations for execution effects",
    )
    _add_replaceable_option(
        set_parser,
        "tool-effect",
        "tool_effects",
        clear_option="tool-effects",
        value_type=_tool_effect_override,
        metavar="TOOL=EFFECT",
        help_text="tool effect override (read_only, state_changing, or unknown)",
    )
    set_parser.add_argument("--json", action="store_true", help="Print JSON")

    remove_parser = mcp_subparsers.add_parser("remove", help="Remove an MCP server")
    remove_parser.add_argument("server_name", help="MCP display name (exact match)")
    add_command_options(remove_parser)

    check_parser = mcp_subparsers.add_parser("check", help="Check an MCP server connection")
    check_parser.add_argument("server_name", help="MCP display name (exact match)")
    add_command_options(check_parser)


def _add_replaceable_option(
    parser: argparse.ArgumentParser,
    option: str,
    destination: str,
    *,
    clear_option: str,
    value_type: Callable[[str], Any] | None = None,
    metavar: str | None = None,
    help_text: str,
) -> None:
    group = parser.add_mutually_exclusive_group()
    option_help = f"Set {help_text}; repeat to replace the complete set"
    if value_type is None:
        group.add_argument(
            f"--{option}",
            dest=destination,
            action="append",
            metavar=metavar,
            help=option_help,
        )
    else:
        group.add_argument(
            f"--{option}",
            dest=destination,
            action="append",
            type=value_type,
            metavar=metavar,
            help=option_help,
        )
    group.add_argument(
        f"--clear-{clear_option}",
        dest=f"clear_{destination}",
        action="store_true",
        help=f"Clear all {help_text} values",
    )


def _key_value(value: str) -> tuple[str, str]:
    key, separator, item = value.partition("=")
    if not separator or not key:
        raise argparse.ArgumentTypeError("expected NAME=VALUE")
    return key, item


def _tool_policy_override(value: str) -> tuple[str, str]:
    tool_name, policy = _key_value(value)
    if policy not in {"allow", "ask", "deny", "clear"}:
        raise argparse.ArgumentTypeError("tool policy must be allow, ask, deny, or clear")
    return tool_name, policy


def _tool_effect_override(value: str) -> tuple[str, str]:
    tool_name, effect = _key_value(value)
    if effect not in {"read_only", "state_changing", "unknown"}:
        raise argparse.ArgumentTypeError(
            "tool effect must be read_only, state_changing, or unknown"
        )
    return tool_name, effect


def _public(config: MCPServerConfig) -> dict[str, Any]:
    from ouro.mcp import mcp_config_to_public_dict

    data = mcp_config_to_public_dict(config)
    data.pop("metadata", None)
    return data


def _edit(home: Path, name: str, update: MCPServerConfigUpdate | None) -> dict[str, Any]:
    from ouro.mcp import MCPConfigStore
    from ouro.server.client import EngineClient

    async def apply() -> dict[str, Any]:
        async with EngineClient.when_running(home) as client:
            if client is None:
                store = MCPConfigStore(home)
                if update is None:
                    store.remove(name, by_name=True)
                    return {}
                return _public(store.set_by_name(name, update))
            path = "/v1/mcp/by-name/" + quote(name, safe="")
            if update is None:
                return await client.request("DELETE", path)
            return await client.request(
                "POST", path, update=update.model_dump(mode="json", exclude_unset=True)
            )

    return asyncio.run(apply())


def list_mcp_configs(
    *,
    home: str | Path | None = None,
    json_mode: bool = False,
) -> int:
    from ouro.mcp import MCPConfigStore

    snapshot = MCPConfigStore(home).snapshot()

    servers = [_public(config) for config in snapshot.servers]
    if json_mode:
        print_json({"status": "ok", "config_path": str(snapshot.config_path), "servers": servers})
        return 0

    lines = ["MCP servers:"]
    for server in servers:
        enabled = "enabled" if server["enabled"] else "disabled"
        auto_start = "auto" if server["auto_start"] else "manual"
        target = server["command"] if server["transport"] == "stdio" else server["url"]
        lines.append(
            f"- {server['name']} {server['transport']} target={target} {enabled} {auto_start}"
        )
    if not servers:
        lines.append("(none)")
    print("\n".join(lines))
    return 0


def show_mcp_config(
    server_name: str,
    *,
    home: str | Path | None = None,
    json_mode: bool = False,
) -> int:
    from ouro.mcp import MCPConfigStore

    store = MCPConfigStore(home)
    public = _public(store.require_name(server_name))
    if json_mode:
        print_json({"status": "ok", "config_path": str(store.config_path), "server": public})
        return 0

    target = public["command"] if public["transport"] == "stdio" else public["url"]
    print(
        "\n".join(
            [
                f"MCP server: {public['name']}",
                f"Transport: {public['transport']}",
                f"Target: {target}",
                f"Enabled: {'yes' if public['enabled'] else 'no'}",
                f"Auto start: {'yes' if public['auto_start'] else 'no'}",
                f"Auto reconnect: {'yes' if public['auto_reconnect'] else 'no'}",
                f"Policy: {public['policy'] or 'default'}",
                f"Tool policies: {public['tool_policy_overrides']}",
                f"Trust annotations: {'yes' if public['trust_annotations'] else 'no'}",
                f"Tool effects: {public['tool_effect_overrides']}",
                f"Config: {store.config_path}",
            ]
        )
    )
    return 0


def set_mcp_config(
    server_name: str,
    update: MCPServerConfigUpdate,
    *,
    home: str | Path | None = None,
    json_mode: bool = False,
) -> int:
    from ouro.mcp import MCPConfigStore

    store = MCPConfigStore(home)
    public = _edit(resolve_home(home), server_name, update)
    if json_mode:
        print_json({"status": "ok", "config_path": str(store.config_path), "server": public})
        return 0
    print(f"MCP server saved: {public['name']}")
    return 0


def remove_mcp_config(
    server_name: str,
    *,
    home: str | Path | None = None,
    json_mode: bool = False,
) -> int:
    from ouro.mcp import MCPConfigStore

    store = MCPConfigStore(home)
    _edit(resolve_home(home), server_name, None)

    if json_mode:
        print_json({"status": "ok", "config_path": str(store.config_path), "removed": server_name})
        return 0
    print(f"MCP server removed: {server_name}")
    return 0


async def check_mcp_connection(
    server_name: str,
    *,
    home: str | Path | None = None,
    json_mode: bool = False,
) -> int:
    from ouro.mcp import MCPConfigStore, check_mcp_server_connection

    try:
        store = MCPConfigStore(home)
        config = store.require_name(server_name)
        check = await check_mcp_server_connection(config)
    except OuroError as exc:
        return report_error(exc, json_mode=json_mode)

    result: dict[str, Any] = {
        "status": "ok" if check.ok else "failed",
        "config_path": str(store.config_path),
        "server": _public(config),
        "connection_status": check.status,
        "server_info": check.server_info.model_dump(mode="json") if check.server_info else None,
        "tools": list(check.tool_names),
        "error": redact_text(check.error) if check.error else None,
        "diagnostics": [
            item.model_dump(mode="json", exclude_none=True) for item in check.public_diagnostics()
        ],
    }

    if json_mode:
        print_json(result)
    elif result["status"] == "ok":
        info = result["server_info"]
        implementation_name = info["name"] if isinstance(info, dict) else config.name
        print(f"MCP check OK: {config.name} ({implementation_name}), tools={len(check.tool_names)}")
    else:
        print(f"MCP check failed: {server_name} - {result['error']}", file=sys.stderr)
    return 0 if result["status"] == "ok" else 3


def run_mcp_command(args: argparse.Namespace) -> int:

    common = output_options(args)
    if args.mcp_command == "list":
        return list_mcp_configs(**common)
    if args.mcp_command == "show":
        return show_mcp_config(args.server_name, **common)
    if args.mcp_command == "set":
        return set_mcp_config(args.server_name, _mcp_config_update(args), **common)
    if args.mcp_command == "remove":
        return remove_mcp_config(args.server_name, **common)
    if args.mcp_command == "check":
        return asyncio.run(check_mcp_connection(args.server_name, **common))
    raise AssertionError(f"unknown MCP command: {args.mcp_command}")


def _mcp_config_update(args: argparse.Namespace) -> MCPServerConfigUpdate:
    from ouro.mcp import MCPServerConfigUpdate

    values: dict[str, object] = {}
    for argument, field in (
        ("name", "name"),
        ("transport", "transport"),
        ("mcp_executable", "command"),
        ("url", "url"),
        ("enabled", "enabled"),
        ("auto_start", "auto_start"),
        ("auto_reconnect", "auto_reconnect"),
        ("max_reconnect_attempts", "max_reconnect_attempts"),
        ("reconnect_backoff", "reconnect_backoff_seconds"),
        ("timeout", "timeout_seconds"),
        ("health_check_interval", "health_check_interval_seconds"),
        ("trust_annotations", "trust_annotations"),
    ):
        value = getattr(args, argument)
        if value is not None:
            values[field] = value

    if args.policy == "clear":
        values["policy"] = None
    elif args.policy is not None:
        values["policy"] = args.policy

    if args.clear_cwd:
        values["cwd"] = None
    elif args.cwd is not None:
        values["cwd"] = args.cwd

    if args.clear_tool_policies:
        values["tool_policy_overrides"] = {}
    elif args.tool_policies is not None:
        values["tool_policy_changes"] = {
            tool_name: None if policy == "clear" else policy
            for tool_name, policy in args.tool_policies
        }

    for argument, field, empty in (
        ("args", "args", []),
        ("inherit_env", "inherit_env", []),
        ("env", "env", {}),
        ("headers", "headers", {}),
        ("credentials", "credential_refs", {}),
        ("tool_effects", "tool_effect_overrides", {}),
    ):
        supplied = getattr(args, argument)
        if getattr(args, f"clear_{argument}"):
            values[field] = empty
        elif supplied is not None:
            values[field] = dict(supplied) if isinstance(empty, dict) else supplied
    return MCPServerConfigUpdate.model_validate(values)
