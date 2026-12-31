from __future__ import annotations

import argparse
from functools import partial
from pathlib import Path
from typing import Literal, Unpack

from pydantic import BaseModel, TypeAdapter

from ouro.cli.arguments import (
    add_home_option,
    canonical_choice,
    output_options,
    parse_output_limit,
    reasoning_request,
)
from ouro.cli.io import print_json
from ouro.config import QueuedInputConsumptionMode
from ouro.config.compaction import CompactionRequestChanges
from ouro.config.skills import SKILL_DOMAINS, SKILL_GRANULARITIES
from ouro.kernel.delegation import ExecutionMode
from ouro.kernel.errors import ConfigError
from ouro.kernel.permissions import ToolPolicyOverride
from ouro.kernel.reasoning import REASONING_EFFORTS
from ouro.kernel.run import RunBudget
from ouro.kernel.tool import ToolExecutionMode


def add_config_parser(subparsers: argparse._SubParsersAction) -> None:
    config_parser = subparsers.add_parser("config", help="Inspect or update configuration")
    config_subparsers = config_parser.add_subparsers(dest="config_command", required=True)

    prompt_parser = config_subparsers.add_parser("prompt", help="Manage personal system prompts")
    add_home_option(prompt_parser)
    prompt_parser.add_argument("--json", action="store_true")
    prompt_subparsers = prompt_parser.add_subparsers(dest="prompt_command")
    for action in ("list", "add", "edit", "remove", "enable", "disable", "move"):
        command = prompt_subparsers.add_parser(action)
        add_home_option(command)
        command.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
        if action == "list":
            continue
        command.add_argument("kind", choices=("replacement", "addition"))
        if action != "add":
            command.add_argument("number", type=int, help="Prompt number shown in the list")
        if action in {"add", "edit"}:
            command.add_argument("--description", help="Optional display-only annotation")
            content = command.add_mutually_exclusive_group(required=action == "add")
            content.add_argument("--text", help="Prompt content")
            content.add_argument("--file", help="Read prompt content from a UTF-8 file")
            enabled = command.add_mutually_exclusive_group()
            enabled.add_argument("--enabled", dest="enabled", action="store_true", default=None)
            enabled.add_argument("--disabled", dest="enabled", action="store_false")
        if action == "move":
            command.add_argument("position", type=int, help="New position, starting at 1")

    permissions_parser = config_subparsers.add_parser(
        "permissions",
        help="Inspect or set tool/plugin policies and approval reviewer settings",
    )
    add_home_option(permissions_parser)
    permission_target = permissions_parser.add_mutually_exclusive_group()
    permission_target.add_argument(
        "--tool",
        help="Built-in tool name or canonical identity (ouro.host/tools/<Name> or <plugin>:<tool>)",
    )
    permission_target.add_argument("--plugin", help="Plugin id")
    permissions_parser.add_argument(
        "--policy",
        choices=["allow", "ask", "deny", "clear"],
        help="Explicit policy override or clear (requires --tool or --plugin)",
    )
    permissions_parser.add_argument(
        "--reviewer",
        help="Approval reviewer id used in review mode (e.g. builtin.rules)",
    )
    permissions_parser.add_argument(
        "--reviewer-timeout",
        type=float,
        default=None,
        metavar="SECONDS",
        help="Approval reviewer timeout in seconds",
    )
    permissions_parser.add_argument("--json", action="store_true", help="Print JSON")

    skills_parser = config_subparsers.add_parser(
        "skills",
        help="Inspect or update Host skill directory discovery",
    )
    skills_parser.add_argument(
        "--workspace", default=".", metavar="PATH", help="Workspace for skill sources"
    )
    add_home_option(skills_parser)
    for action in ("enable", "disable"):
        for group, choices in (
            ("domain", SKILL_DOMAINS),
            ("granularity", SKILL_GRANULARITIES),
        ):
            skills_parser.add_argument(
                f"--{action}-{group}",
                action="append",
                choices=choices,
                help=f"{action.title()} a skill loading {group} across all workspaces (repeatable)",
            )
    skills_parser.add_argument("--json", action="store_true", help="Print JSON")

    tool_execution_parser = config_subparsers.add_parser(
        "tool-execution",
        help="Inspect or set tool batch execution policy",
    )
    add_home_option(tool_execution_parser)
    tool_execution_parser.add_argument(
        "--mode",
        choices=["sequential", "parallel"],
        help="Batch execution mode",
    )
    tool_execution_parser.add_argument(
        "--max-concurrency",
        type=int,
        default=None,
        help="Maximum parallel tool calls (1-64)",
    )
    tool_execution_parser.add_argument(
        "--max-output-chars",
        type=int,
        default=None,
        help="Maximum characters returned by tool output fields",
    )
    tool_execution_parser.add_argument(
        "--ptc", choices=("on", "off"), help="Programmatic tool calling"
    )
    tool_execution_parser.add_argument(
        "--ptc-tool",
        action="append",
        type=_ptc_override,
        default=[],
        metavar="IDENTITY=ptc|native|inherit",
        help="Override a registered tool's route (repeatable)",
    )
    tool_execution_parser.add_argument("--json", action="store_true", help="Print JSON")

    queued_inputs_parser = config_subparsers.add_parser(
        "queued-inputs",
        help="Inspect or set queued input consumption policy",
    )
    add_home_option(queued_inputs_parser)
    queued_inputs_parser.add_argument(
        "--consumption-mode",
        type=canonical_choice({"one-by-one": "one_by_one", "all-at-once": "all_at_once"}),
        choices=("one_by_one", "all_at_once"),
        metavar="{one-by-one,all-at-once}",
        help="Send one eligible input per model request or all eligible inputs together",
    )
    queued_inputs_parser.add_argument("--json", action="store_true", help="Print JSON")

    run_budget_parser = config_subparsers.add_parser(
        "run-budget",
        help="Inspect or set optional per-run soft limits",
    )
    add_home_option(run_budget_parser)
    run_budget_parser.add_argument("--max-model-rounds", type=int, default=None)
    run_budget_parser.add_argument("--max-input-tokens", type=int, default=None)
    run_budget_parser.add_argument("--max-output-tokens", type=int, default=None)
    run_budget_parser.add_argument("--max-elapsed-seconds", type=float, default=None)
    run_budget_parser.add_argument(
        "--clear",
        action="store_true",
        help="Remove all run soft limits",
    )
    run_budget_parser.add_argument("--json", action="store_true", help="Print JSON")

    agents_parser = config_subparsers.add_parser(
        "agents",
        help="Inspect or set first-release subagent policy",
    )
    add_home_option(agents_parser)
    agents_parser.add_argument(
        "--allow-agent",
        dest="allowed_agent_id_patterns",
        action="append",
        default=None,
        help="Allowed Agent id or glob pattern (repeatable)",
    )
    agents_parser.add_argument(
        "--allow-model",
        dest="allowed_model_patterns",
        action="append",
        default=None,
        help="Allowed provider/endpoint key or glob pattern (repeatable)",
    )
    agents_parser.add_argument(
        "--execution-mode",
        dest="allowed_execution_modes",
        action="append",
        choices=("sync", "async"),
        default=None,
        help="Allowed subagent execution mode (repeatable)",
    )
    for flag, dest, help_text in (
        ("--write", "allow_write", "Allow state-changing tools"),
        ("--mcp", "allow_mcp", "Allow MCP tools"),
    ):
        agents_parser.add_argument(
            flag,
            dest=dest,
            action=argparse.BooleanOptionalAction,
            default=None,
            help=help_text,
        )
    agents_parser.add_argument("--json", action="store_true", help="Print JSON")

    compaction_parser = config_subparsers.add_parser(
        "compaction",
        help="Inspect or set compaction model routing and request parameters",
        description=(
            "Inspect or update the model route and request overrides used for context "
            "compaction.\nOmitted options retain their current values."
        ),
        epilog="""Examples:
  ouro config compaction
  ouro config compaction --provider openai --endpoint gpt-5.6 --thinking-effort low
  ouro config compaction --runtime-endpoint
  ouro config compaction --clear

Summary request settings apply to every selected route.
The automatic summary output limit uses the compaction target and summary model window.
--runtime-endpoint keeps summary request settings; --clear resets the route and settings.""",
    )
    add_home_option(compaction_parser)
    compaction_parser.add_argument("--provider", dest="provider_id", help="Provider id")
    compaction_parser.add_argument("--endpoint", dest="endpoint_id", help="Endpoint id")
    compaction_parser.add_argument(
        "--default-model", action="store_true", help="Use the system default endpoint"
    )
    compaction_parser.add_argument(
        "--runtime-endpoint",
        action="store_true",
        help="Use each Session's runtime endpoint while keeping summary request settings",
    )
    compaction_parser.add_argument(
        "--temperature",
        type=float,
        default=None,
        metavar="FLOAT",
        help="Summary sampling temperature",
    )
    compaction_parser.add_argument(
        "--max-output-tokens",
        type=partial(parse_output_limit, empty="auto"),
        default=argparse.SUPPRESS,
        metavar="TOKENS|auto",
        help="Summary output limit in tokens (positive integer or auto)",
    )
    compaction_parser.add_argument(
        "--thinking-mode",
        choices=("default", "enabled", "disabled"),
        default=None,
        help="Summary reasoning intent",
    )
    compaction_parser.add_argument(
        "--thinking-effort",
        choices=REASONING_EFFORTS,
        default=None,
        help="Dedicated-model reasoning effort; implies enabled when mode is omitted",
    )
    compaction_parser.add_argument(
        "--clear",
        action="store_true",
        help="Clear the dedicated endpoint and all compaction model overrides",
    )
    compaction_parser.add_argument("--json", action="store_true", help="Print JSON")


def show_permissions_config(
    *,
    home: str | Path | None = None,
    tool_name: str | None = None,
    plugin_id: str | None = None,
    policy: Literal["allow", "ask", "deny", "clear"] | None = None,
    reviewer_id: str | None = None,
    reviewer_timeout: float | None = None,
    json_mode: bool = False,
) -> int:
    from ouro.bootstrap import build_configuration

    facade = build_configuration(home)
    if tool_name is not None and plugin_id is not None:
        raise ConfigError("--tool and --plugin are mutually exclusive")
    if policy is not None and tool_name is None and plugin_id is None:
        raise ConfigError("--policy requires --tool or --plugin")
    if (tool_name is not None or plugin_id is not None) and policy is None:
        raise ConfigError("--tool and --plugin require --policy {allow,ask,deny,clear}")

    has_update = (
        tool_name is not None
        or plugin_id is not None
        or reviewer_id is not None
        or reviewer_timeout is not None
    )
    if has_update:
        tool_update: tuple[str, ToolPolicyOverride | None] | None = None
        plugin_update: tuple[str, ToolPolicyOverride | None] | None = None
        if tool_name is not None:
            assert policy is not None
            from ouro.kernel.host_tools import host_tool_identity
            from ouro.tools.builtin import builtin_tool_names

            identity = (
                host_tool_identity(tool_name) if tool_name in builtin_tool_names() else tool_name
            )
            tool_update = (identity, None if policy == "clear" else policy)
        elif plugin_id is not None:
            assert policy is not None
            plugin_update = (plugin_id, None if policy == "clear" else policy)
        config = facade.execution.update_permissions(
            tool_policy=tool_update,
            plugin_policy=plugin_update,
            reviewer_id=reviewer_id,
            timeout_seconds=reviewer_timeout,
        )
    else:
        config = facade.execution.snapshot().permissions

    if json_mode:
        print_json(
            {
                "status": "ok",
                "config_path": str(facade.execution.file.path),
                **config.model_dump(),
            }
        )
        return 0

    print(
        f"Approval reviewer: {config.reviewer_id} (timeout: {config.reviewer_timeout_seconds:g}s)"
    )
    if not config.tools and not config.plugins:
        print("No tool permission overrides configured.")
        return 0

    if config.plugins:
        print("Plugin tool policies:")
        for pid, policy_value in sorted(config.plugins.items()):
            print(f"- {pid}: {policy_value}")
    if config.tools:
        print("Tool policy overrides:")
        for name, policy_value in sorted(config.tools.items()):
            print(f"- {name}: {policy_value}")
    return 0


def show_skill_discovery_config(
    *,
    home: str | Path | None = None,
    workspace: str | Path = ".",
    enable_domains: list[str] | None = None,
    disable_domains: list[str] | None = None,
    enable_granularities: list[str] | None = None,
    disable_granularities: list[str] | None = None,
    json_mode: bool = False,
) -> int:
    from ouro.bootstrap import build_configuration

    def updates(on: list[str] | None, off: list[str] | None) -> dict[str, bool]:
        enabled, disabled = set(on or ()), set(off or ())
        conflicts = enabled & disabled
        if conflicts:
            raise ConfigError(
                "skill switches cannot be enabled and disabled together: "
                + ", ".join(sorted(conflicts))
            )
        return {**dict.fromkeys(enabled, True), **dict.fromkeys(disabled, False)}

    config = build_configuration(home, workspace=workspace).skills.policy(
        domains=updates(enable_domains, disable_domains),
        granularities=updates(enable_granularities, disable_granularities),
    )

    if json_mode:
        return _print_config_section("skills", config, config.config_path)

    for group, switches in (("Domains", config.domains), ("Granularity", config.granularities)):
        print(f"{group}: " + ", ".join(f"{k}={'on' if v else 'off'}" for k, v in switches.items()))
    print("Skill directory sources:")
    for source in config.sources:
        state = "enabled" if source.enabled else "disabled"
        print(f"- {source.scope}: {source.path} ({state})")
    for issue in config.diagnostics:
        print(f"[{issue.scope}] {issue.path}: {issue.message}")
    print(f"Config: {config.config_path}")
    return 0


def show_compaction_config(
    *,
    home: str | Path | None = None,
    provider_id: str | None = None,
    endpoint_id: str | None = None,
    runtime_endpoint: bool = False,
    default_model: bool = False,
    clear: bool = False,
    json_mode: bool = False,
    **request: Unpack[CompactionRequestChanges],
) -> int:
    from ouro.bootstrap import build_configuration

    facade = build_configuration(home)
    has_update = any(
        (
            provider_id is not None,
            endpoint_id is not None,
            runtime_endpoint,
            default_model,
            clear,
            bool(request),
        )
    )
    if has_update:
        config = facade.execution.update_compaction_model(
            provider_id=provider_id,
            endpoint_id=endpoint_id,
            use_runtime_endpoint=runtime_endpoint,
            use_default_model=default_model,
            clear=clear,
            **request,
        )
    else:
        config = facade.execution.snapshot().compaction

    if json_mode:
        return _print_config_section(
            "compaction", config, str(facade.execution.file.path), exclude_none=True
        )

    model = config.model
    route = (
        f"{model.provider_id}/{model.endpoint_id}"
        if model.has_dedicated_endpoint
        else "system default endpoint"
        if model.use_default_model
        else "session runtime endpoint"
    )
    thinking_mode = model.reasoning.mode if model.reasoning is not None else "Endpoint default"
    thinking_effort = model.reasoning.effort if model.reasoning is not None else None
    print(
        "\n".join(
            [
                f"Compaction model route: {route}",
                f"Temperature: {model.temperature if model.temperature is not None else '-'}",
                f"Max output tokens: {model.max_output_tokens or 'auto'}",
                f"Thinking mode: {thinking_mode}",
                f"Thinking effort: {thinking_effort or 'Endpoint default'}",
                f"Config: {facade.execution.file.path}",
            ]
        )
    )
    return 0


def _ptc_override(raw: str) -> tuple[str, bool | None]:
    key, _, route = raw.rpartition("=")
    choices = {"ptc": True, "native": False, "inherit": None}
    if not key.strip() or route not in choices:
        raise ValueError("expected IDENTITY=ptc|native|inherit")
    return key, choices[route]


def show_tool_execution_config(
    *,
    home: str | Path | None = None,
    mode: ToolExecutionMode | None = None,
    max_concurrency: int | None = None,
    max_output_chars: int | None = None,
    ptc_enabled: bool | None = None,
    ptc_tools: dict[str, bool | None] | None = None,
    json_mode: bool = False,
) -> int:
    from ouro.bootstrap import build_configuration

    facade = build_configuration(home)
    config = (
        facade.execution.update_tool_execution(
            mode=mode,
            max_concurrency=max_concurrency,
            max_output_chars=max_output_chars,
            ptc_enabled=ptc_enabled,
            ptc_tools=ptc_tools,
        )
        if ptc_tools
        or any(
            value is not None for value in (mode, max_concurrency, max_output_chars, ptc_enabled)
        )
        else facade.execution.snapshot().tool_execution
    )

    if json_mode:
        return _print_config_section("tool_execution", config, str(facade.execution.file.path))
    print(
        "\n".join(
            [
                f"Tool execution mode: {config.mode}",
                f"Max concurrency: {config.max_concurrency}",
                f"Max output chars: {config.max_output_chars}",
                f"PTC: {'on' if config.ptc.enabled else 'off'}",
                *(
                    f"  {key} = {'ptc' if enabled else 'native'}"
                    for key, enabled in sorted(config.ptc.tools.items())
                ),
                f"Config: {facade.execution.file.path}",
            ]
        )
    )
    return 0


def show_queued_input_config(
    *,
    home: str | Path | None = None,
    consumption_mode: QueuedInputConsumptionMode | None = None,
    json_mode: bool = False,
) -> int:
    from ouro.bootstrap import build_configuration

    facade = build_configuration(home)
    config = (
        facade.execution.update_queued_inputs(consumption_mode=consumption_mode)
        if consumption_mode is not None
        else facade.execution.snapshot().queued_inputs
    )

    if json_mode:
        return _print_config_section("queued_inputs", config, str(facade.execution.file.path))
    print(
        "\n".join(
            [
                f"Queued input consumption mode: {config.consumption_mode}",
                f"Config: {facade.execution.file.path}",
            ]
        )
    )
    return 0


def show_run_budget_config(
    *,
    home: str | Path | None = None,
    max_model_rounds: int | None = None,
    max_input_tokens: int | None = None,
    max_output_tokens: int | None = None,
    max_elapsed_seconds: float | None = None,
    clear: bool = False,
    json_mode: bool = False,
) -> int:
    from ouro.bootstrap import build_configuration

    facade = build_configuration(home)
    has_update = clear or any(
        value is not None
        for value in (
            max_model_rounds,
            max_input_tokens,
            max_output_tokens,
            max_elapsed_seconds,
        )
    )
    policy = (
        facade.execution.update_run_budget(
            max_model_rounds=max_model_rounds,
            max_input_tokens=max_input_tokens,
            max_output_tokens=max_output_tokens,
            max_elapsed_seconds=max_elapsed_seconds,
            clear=clear,
        )
        if has_update
        else facade.execution.snapshot().run_budget
    )

    if json_mode:
        return _print_config_section(
            "run_budget", policy, str(facade.execution.file.path), exclude_none=True
        )
    print(
        "\n".join(
            [
                "Run soft budget:",
                f"- max model rounds: {policy.max_model_rounds or 'unlimited'}",
                f"- max input tokens: {policy.max_input_tokens or 'unlimited'}",
                f"- max output tokens: {policy.max_output_tokens or 'unlimited'}",
                f"- max elapsed seconds: {policy.max_elapsed_seconds or 'unlimited'}",
                f"Config: {facade.execution.file.path}",
            ]
        )
    )
    return 0


def show_agent_runtime_config(
    *,
    home: str | Path | None = None,
    allowed_agent_id_patterns: list[str] | None = None,
    allowed_model_patterns: list[str] | None = None,
    allowed_execution_modes: list[ExecutionMode] | None = None,
    allow_write: bool | None = None,
    allow_mcp: bool | None = None,
    json_mode: bool = False,
) -> int:
    from ouro.bootstrap import build_configuration

    facade = build_configuration(home)
    has_update = any(
        value is not None
        for value in (
            allowed_agent_id_patterns,
            allowed_model_patterns,
            allowed_execution_modes,
            allow_write,
            allow_mcp,
        )
    )
    config = (
        facade.agents.update_runtime_policy(
            allowed_agent_id_patterns=(
                tuple(allowed_agent_id_patterns) if allowed_agent_id_patterns is not None else None
            ),
            allowed_model_patterns=(
                tuple(allowed_model_patterns) if allowed_model_patterns is not None else None
            ),
            allowed_execution_modes=(
                tuple(allowed_execution_modes) if allowed_execution_modes is not None else None
            ),
            allow_write=allow_write,
            allow_mcp=allow_mcp,
        ).runtime
        if has_update
        else facade.agents.snapshot().runtime
    )

    if json_mode:
        change = (
            {"effective_from": "next_request", "action": "runtime_updated", "section": "agents"}
            if has_update
            else None
        )
        print_json(
            {
                "status": "ok",
                "config_path": str(facade.agents.file.path),
                "agents": config.model_dump(mode="json"),
                "change": change,
            }
        )
        return 0
    print(
        "\n".join(
            [
                "Allowed agent ids: " + ", ".join(config.spawn_policy.allowed_agent_id_patterns),
                "Allowed models: " + ", ".join(config.spawn_policy.allowed_model_patterns),
                "Execution modes: " + ", ".join(config.spawn_policy.allowed_execution_modes),
                f"Allow write: {config.spawn_policy.allow_write}",
                f"Allow MCP: {config.spawn_policy.allow_mcp}",
                "Root budget: inherited from config run-budget and frozen parent Run.",
                f"Config: {facade.agents.file.path}",
            ]
        )
    )
    return 0


def _print_config_section(
    section: str, config: BaseModel | RunBudget, path: str, *, exclude_none: bool = False
) -> int:
    values = TypeAdapter(type(config)).dump_python(
        config, mode="json", exclude={"change", "config_path"}, exclude_none=exclude_none
    )
    print_json({"status": "ok", "config_path": path, section: values})
    return 0


def run_config_command(args: argparse.Namespace) -> int:
    if args.config_command == "prompt":
        from ouro.cli.commands.prompts import run_prompt_command

        return run_prompt_command(args)

    common = output_options(args)
    if args.config_command == "permissions":
        return show_permissions_config(
            tool_name=args.tool,
            plugin_id=args.plugin,
            policy=args.policy,
            reviewer_id=args.reviewer,
            reviewer_timeout=args.reviewer_timeout,
            **common,
        )

    if args.config_command == "skills":
        return show_skill_discovery_config(
            workspace=args.workspace,
            enable_domains=args.enable_domain,
            disable_domains=args.disable_domain,
            enable_granularities=args.enable_granularity,
            disable_granularities=args.disable_granularity,
            **common,
        )

    if args.config_command == "compaction":
        request = {}
        if args.temperature is not None:
            request["temperature"] = args.temperature
        reasoning = reasoning_request(args)
        if reasoning is not None:
            request["reasoning"] = reasoning
        if hasattr(args, "max_output_tokens"):
            request["max_output_tokens"] = args.max_output_tokens
        return show_compaction_config(
            provider_id=args.provider_id,
            endpoint_id=args.endpoint_id,
            runtime_endpoint=args.runtime_endpoint,
            default_model=args.default_model,
            clear=args.clear,
            **common,
            **request,
        )

    if args.config_command == "tool-execution":
        return show_tool_execution_config(
            mode=args.mode,
            max_concurrency=args.max_concurrency,
            max_output_chars=args.max_output_chars,
            ptc_enabled={"on": True, "off": False}.get(args.ptc),
            ptc_tools=dict(args.ptc_tool),
            **common,
        )

    if args.config_command == "queued-inputs":
        return show_queued_input_config(consumption_mode=args.consumption_mode, **common)

    if args.config_command == "run-budget":
        return show_run_budget_config(
            max_model_rounds=args.max_model_rounds,
            max_input_tokens=args.max_input_tokens,
            max_output_tokens=args.max_output_tokens,
            max_elapsed_seconds=args.max_elapsed_seconds,
            clear=args.clear,
            **common,
        )

    if args.config_command == "agents":
        return show_agent_runtime_config(
            allowed_agent_id_patterns=args.allowed_agent_id_patterns,
            allowed_model_patterns=args.allowed_model_patterns,
            allowed_execution_modes=args.allowed_execution_modes,
            allow_write=args.allow_write,
            allow_mcp=args.allow_mcp,
            **common,
        )

    raise AssertionError(f"unknown config command: {args.config_command}")
