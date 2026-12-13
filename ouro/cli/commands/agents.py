from __future__ import annotations

import argparse
import json
from typing import Any
from urllib.parse import quote, urlencode

from ouro.cli.arguments import canonical_choice
from ouro.cli.io import print_json, report_error
from ouro.kernel.delegation import ToolSelection
from ouro.kernel.errors import ConfigError, OuroError
from ouro.local import resolve_home


def add_agent_parser(subparsers: argparse._SubParsersAction) -> None:
    agent = subparsers.add_parser(
        "agent",
        help="Manage Agent definitions and durable subagents",
    )
    commands = agent.add_subparsers(dest="agent_command", required=True)

    definition = commands.add_parser("definition", help="Manage Agent definitions")
    definition_commands = definition.add_subparsers(
        dest="definition_command",
        required=True,
    )
    for name, help_text in (
        ("list", "List Agent definitions and compatibility"),
        ("tools", "List tools selectable by Agent definitions"),
    ):
        command = definition_commands.add_parser(name, help=help_text)
        _add_agent_output_args(command)

    show = definition_commands.add_parser("show", help="Show one Agent definition")
    show.add_argument("agent_id")
    _add_agent_output_args(show)

    for name in ("create", "update"):
        command = definition_commands.add_parser(name, help=f"{name.title()} an Agent definition")
        if name == "update":
            command.add_argument("agent_id")
        command.add_argument("--name", required=True)
        command.add_argument("--description", required=True)
        command.add_argument("--system-prompt", required=True)
        model_selection = command.add_mutually_exclusive_group()
        model_selection.add_argument(
            "--model", help="Specific provider/endpoint route or 'default'"
        )
        model_selection.add_argument(
            "--session-model", action="store_true", help="Use the parent conversation model"
        )
        command.add_argument("--all-tools", action="store_true")
        command.add_argument("--tool", dest="tool_names", action="append", default=[])
        command.add_argument("--expected-revision", type=int, required=True)
        _add_agent_output_args(command)

    delete = definition_commands.add_parser("delete", help="Delete a user Agent definition")
    delete.add_argument("agent_id")
    delete.add_argument("--expected-revision", type=int, required=True)
    _add_agent_output_args(delete)

    copy = definition_commands.add_parser("copy", help="Copy a builtin Agent definition")
    copy.add_argument("agent_id")
    copy.add_argument("--name", required=True)
    copy.add_argument("--expected-revision", type=int, required=True)
    _add_agent_output_args(copy)

    list_agents = commands.add_parser("list", help="List durable subagents")
    list_agents.add_argument("root_session_id")
    list_agents.add_argument("--parent-session-id")
    _add_agent_output_args(list_agents)

    show_agent = commands.add_parser("show", help="Show one subagent result")
    show_agent.add_argument("delegation_id")
    _add_agent_output_args(show_agent)

    spawn = commands.add_parser(
        "spawn",
        help="Run an unattended Host delegation from a completed parent Run",
    )
    spawn.add_argument("parent_session_id")
    spawn.add_argument("parent_run_id")
    spawn.add_argument("agent_id")
    spawn.add_argument("task")
    spawn.add_argument("--description", required=True)
    spawn.add_argument("--request-id", required=True)
    spawn.add_argument("--nickname")
    spawn.add_argument("--resource", dest="resource_ids", action="append", default=[])
    _add_agent_output_args(spawn)

    wait = commands.add_parser("wait", help="Wait for durable subagent results")
    wait.add_argument("delegation_ids", nargs="+")
    _add_agent_output_args(wait)

    send = commands.add_parser("send", help="Steer or follow up a subagent")
    send.add_argument("delegation_id")
    send.add_argument("message")
    send.add_argument("--request-id", required=True)
    send.add_argument(
        "--mode",
        type=canonical_choice({"steer": "steer", "follow-up": "follow_up"}),
        choices=("steer", "follow_up"),
        default="steer",
        metavar="{steer,follow-up}",
    )
    _add_agent_output_args(send)

    interrupt = commands.add_parser("interrupt", help="Interrupt a subagent Run")
    interrupt.add_argument("delegation_id")
    interrupt.add_argument("--reason", default="Interrupted by CLI Host")
    _add_agent_output_args(interrupt)

    close = commands.add_parser("close", help="Close a terminal subagent control handle")
    close.add_argument("delegation_id")
    _add_agent_output_args(close)

    tree = commands.add_parser("tree", help="Show the canonical Agent tree")
    tree.add_argument("root_session_id")
    _add_agent_output_args(tree)

    interactions = commands.add_parser(
        "interactions",
        help="List pending subagent interactions",
    )
    interactions.add_argument("root_session_id")
    _add_agent_output_args(interactions)


def _add_agent_output_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--home")

    parser.add_argument("--json", action="store_true")


async def run_agent_command(args: argparse.Namespace) -> int:
    """Dispatch the Host-facing Agent CLI without owning Agent state transitions."""

    import httpx

    try:
        if args.agent_command == "definition":
            payload, text = await _definition_command(args)
        else:
            payload, text = await _runtime_command(args)
    except (
        OuroError,
        FileNotFoundError,
        KeyError,
        RuntimeError,
        ValueError,
        httpx.HTTPError,
    ) as exc:
        return report_error(exc, json_mode=args.json)
    _print_success(payload, text=text, json_mode=args.json)
    return 0


async def _definition_command(args: argparse.Namespace) -> tuple[dict[str, Any], str]:
    from ouro.config.agent_profiles import AgentProfiles
    from ouro.server.client import EngineClient

    home = resolve_home(args.home)
    async with await EngineClient.connect(home) as client:
        definitions = AgentProfiles(home, await client.request("GET", "/v1/capabilities"))
    command = args.definition_command
    if command == "list":
        catalog = definitions.list()
        return (
            {"catalog": catalog.model_dump(mode="json")},
            _definition_catalog_text(catalog.model_dump(mode="json")),
        )
    if command == "show":
        definition = definitions.get(args.agent_id)
        return (
            {"definition": definition.model_dump(mode="json")},
            json.dumps(definition.model_dump(mode="json"), ensure_ascii=False, indent=2),
        )
    if command == "tools":
        options = definitions.tools
        dumped_options = [item.model_dump(mode="json") for item in options]
        return ({"tools": dumped_options}, _tool_options_text(dumped_options))
    if command == "create":
        catalog = definitions.save(
            agent_id=None,
            name=args.name,
            description=args.description,
            system_prompt=args.system_prompt,
            tool_selection=_tool_selection(args),
            model=args.model,
            expected_revision=args.expected_revision,
        )
    elif command == "update":
        current = definitions.get(args.agent_id)
        catalog = definitions.save(
            agent_id=args.agent_id,
            name=args.name,
            description=args.description,
            system_prompt=args.system_prompt,
            tool_selection=_tool_selection(args),
            model=(
                None
                if args.session_model
                else args.model
                if args.model is not None
                else current.model
            ),
            expected_revision=args.expected_revision,
        )
    elif command == "delete":
        catalog = definitions.delete(
            args.agent_id,
            expected_revision=args.expected_revision,
        )
    elif command == "copy":
        catalog = definitions.copy_builtin(
            args.agent_id,
            name=args.name,
            expected_revision=args.expected_revision,
        )
    else:
        raise AssertionError(f"unknown agent definition command: {command}")
    dumped_catalog = catalog.model_dump(mode="json")
    return ({"catalog": dumped_catalog}, _definition_catalog_text(dumped_catalog))


async def _runtime_command(args: argparse.Namespace) -> tuple[dict[str, Any], str]:
    from ouro.server.client import EngineClient

    command = args.agent_command
    async with await EngineClient.connect(resolve_home(args.home)) as client:
        if command in {"list", "tree", "interactions"}:
            base = "/v1/agents/" + quote(args.root_session_id, safe="")
            if command == "list":
                query = (
                    "?" + urlencode({"parent": args.parent_session_id})
                    if args.parent_session_id
                    else ""
                )
                handles = await client.request("GET", base + "/handles" + query)
                return {"agents": handles}, _agent_handles_text(handles)
            value = await client.request("GET", f"{base}/{command}")
            return {command: value}, json.dumps(value, ensure_ascii=False, indent=2)
        if command == "wait":
            handles = [
                await client.request("POST", f"/v1/delegations/{quote(handle, safe='')}/wait")
                for handle in dict.fromkeys(args.delegation_ids)
            ]
            complete = all(h["status"] in {"completed", "aborted", "failed"} for h in handles)
            return {"wait": {"handles": handles, "completed": complete}}, _agent_handles_text(
                handles
            )
        if command == "spawn":
            handle = await client.request(
                "POST",
                f"/v1/agents/{quote(args.parent_session_id, safe='')}/spawn",
                run_id=args.parent_run_id,
                request_id=args.request_id,
                arguments={
                    "agent_id": args.agent_id,
                    "task": args.task,
                    "description": args.description,
                    "nickname": args.nickname,
                    "resource_refs": args.resource_ids,
                },
            )
            identity = handle["delegation_id"]
        else:
            identity = args.delegation_id
        base = "/v1/delegations/" + quote(identity, safe="")
        if command == "show":
            detail = await client.request("GET", base)
            return {"agent": detail}, json.dumps(detail, ensure_ascii=False, indent=2)
        if command == "send":
            await client.request(
                "POST",
                base + "/send",
                message=args.message,
                mode=args.mode,
                request_id=args.request_id,
            )
        if command == "interrupt":
            await client.request("POST", base + "/interrupt", reason=args.reason)
        handle = await client.request("POST", base + ("/close" if command == "close" else "/wait"))
        return {"agent": handle}, _agent_handle_text(handle)


def _tool_selection(args: argparse.Namespace) -> ToolSelection:
    if args.all_tools and args.tool_names:
        raise ConfigError("--all-tools cannot be combined with --tool")
    return (
        ToolSelection(mode="all")
        if args.all_tools
        else ToolSelection(mode="selected", names=tuple(args.tool_names))
    )


def _print_success(payload: dict[str, Any], *, text: str, json_mode: bool) -> None:
    if json_mode:
        print_json({"status": "ok", **payload})
    else:
        print(text)


def _definition_catalog_text(catalog: dict[str, Any]) -> str:
    definitions = catalog["definitions"]
    if not definitions:
        return "No agent definitions."
    lines = [f"Agent definitions (revision {catalog['revision']}):"]
    for item in definitions:
        lines.append(
            f"- {item['agent_id']} {item['name']} [{item['source']}] [{item['compatibility']}]"
        )
    return "\n".join(lines)


def _tool_options_text(options: list[dict[str, Any]]) -> str:
    if not options:
        return "No Agent tools available."
    return "\n".join(
        ["Agent tool options:", *(f"- {item['name']} [{item['effect']}]" for item in options)]
    )


def _agent_handle_text(handle: dict[str, Any]) -> str:
    return (
        f"{handle['delegation_id']} {handle['status']} "
        f"agent={handle['agent_id']} revision={handle['revision']}"
    )


def _agent_handles_text(handles: list[dict[str, Any]]) -> str:
    if not handles:
        return "No agents."
    return "\n".join(["Agents:", *(_agent_handle_text(item) for item in handles)])


__all__ = ["add_agent_parser", "run_agent_command"]
