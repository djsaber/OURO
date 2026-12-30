from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path
from typing import Any, Literal

from ouro.cli.arguments import (
    add_home_option,
    canonical_choice,
    runtime_options,
)
from ouro.cli.commands.provider_parser import add_provider_args
from ouro.cli.io import print_json, report_error
from ouro.config.provider_models import ProviderRuntimeOptions
from ouro.kernel.errors import ConfigError, MissingRecordError, OuroError
from ouro.kernel.permissions import SESSION_APPROVAL_MODES
from ouro.kernel.run import TOOL_EXECUTION_FAILED, public_run_status
from ouro.kernel.session import ApprovalMode
from ouro.kernel.values import new_id
from ouro.local import resolve_home


def add_run_parser(subparsers: argparse._SubParsersAction) -> None:
    run_parser = subparsers.add_parser(
        "run",
        help="Run a single prompt",
        description=(
            "Run one prompt against a configured model route.\n"
            "The command creates a Session unless --session selects an existing one.\n"
            "Output defaults to final text on stdout."
        ),
        epilog="""Examples:
  ouro run "Summarize this project"
  ouro run --provider openai --endpoint gpt-5.6 "Review the architecture"
  ouro run --provider custom --endpoint reasoning --thinking-mode enabled \\
    --thinking-effort high "Solve this carefully"

Reasoning mode and effort are canonical OURO intents. The selected Endpoint must support
them exactly; unsupported requests fail before an HTTP request is sent.""",
    )
    mode = run_parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--print", dest="json", action="store_false", default=False, help="Print final text"
    )
    mode.add_argument("--json", action="store_true", help="Print JSON result")
    add_home_option(run_parser)

    run_parser.add_argument("--session", dest="session_id", help="Continue an existing session")
    run_parser.add_argument(
        "--resource",
        dest="resource_ids",
        action="append",
        default=[],
        metavar="RESOURCE_ID",
        help="Attach an imported Session resource to this input (repeatable)",
    )
    run_parser.add_argument(
        "--skill",
        action="append",
        default=[],
        metavar="NAME",
        help="Activate a skill by name (repeatable)",
    )
    run_parser.add_argument(
        "--session-ref",
        action="append",
        default=[],
        metavar="SESSION_ID",
        help="Attach a related session by ID or main (repeatable)",
    )
    run_parser.add_argument("--title", help="Title for a new session")
    run_parser.add_argument(
        "--approval-mode",
        choices=SESSION_APPROVAL_MODES,
        help="Set the session approval mode before running",
    )
    run_parser.add_argument(
        "--unattended",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Save unattended operation without changing approval mode",
    )
    run_parser.add_argument(
        "--afk",
        action="store_true",
        help="Save the AFK preset (--approval-mode full_auto --unattended) on this session",
    )
    run_parser.add_argument(
        "--queue-mode",
        type=canonical_choice({"follow-up": "follow_up", "steer": "steer"}),
        choices=("follow_up", "steer"),
        default="follow-up",
        metavar="{follow-up,steer}",
        help="Delivery mode if the target session already has an active run",
    )
    run_parser.add_argument(
        "--system-prompt",
        dest="run_system_prompt",
        help="Override the default system prompt",
    )
    add_provider_args(run_parser)
    run_parser.add_argument(
        "prompt",
        nargs="*",
        metavar="PROMPT",
        help="Prompt text, optional with a resource, skill or session reference",
    )


_DIM_ITALIC = "\x1b[2;3m"
_RESET = "\x1b[0m"


async def run_prompt(
    prompt: str,
    *,
    json_mode: bool = False,
    home: str | Path | None = None,
    session_id: str | None = None,
    title: str | None = None,
    provider_options: ProviderRuntimeOptions | None = None,
    system_prompt: str | None = None,
    queue_mode: Literal["follow_up", "steer"] = "follow_up",
    approval_mode: ApprovalMode | None = None,
    unattended: bool | None = None,
    resource_refs: list[str] | None = None,
    skills: list[str] | None = None,
    session_refs: list[str] | None = None,
) -> int:
    from ouro.server.client import EngineClient

    printer = None if json_mode else _RunPrinter()
    input_id = new_id()
    payload: dict[str, Any] = {"text": prompt, "resource_ids": resource_refs or []}
    if skills:
        payload["skills"] = [{"name": name, "text_offset": len(prompt)} for name in skills]
    if session_refs:
        payload["sessions"] = [
            {"session_id": target, "text_offset": len(prompt)} for target in session_refs
        ]
    options = {
        "input_id": input_id,
        "mode": queue_mode,
        "system_prompt": system_prompt,
        "provider_options": provider_options.model_dump(mode="json", exclude_unset=True)
        if provider_options
        else {},
    }
    settings: dict[str, Any] = {}
    if approval_mode is not None:
        settings["approval_mode"] = approval_mode
    if unattended is not None:
        settings["unattended"] = unattended
    try:
        async with await EngineClient.connect(resolve_home(home)) as client:
            startup = await client.request("GET", "/v1/startup")
            if not json_mode:
                for diagnostic in startup["diagnostics"]:
                    print(f"Warning: {diagnostic['message']}", file=sys.stderr)
                    if diagnostic.get("suggested_action"):
                        print(f"Action: {diagnostic['suggested_action']}", file=sys.stderr)
            if session_id is None:
                session = await client.request(
                    "POST",
                    "/v1/sessions",
                    input=payload,
                    workspace=str(Path.cwd()),
                    title=title,
                    **settings,
                    **options,
                )
                session_id = str(session["meta"]["session_id"])
            else:
                base = "/v1/sessions/" + session_id
                if settings:
                    await client.request("PATCH", base + "/meta", **settings)
                if title:
                    await client.request("PATCH", base + "/ui", title=title, title_source="user")
                session = await client.request("GET", base)
                await client.request("POST", base + "/inputs", payload=payload, **options)
            outcome = await client.follow_input(session_id, input_id, printer)
    except (OuroError, MissingRecordError, ValueError, OSError) as exc:
        return report_error(exc, json_mode=json_mode)
    run = outcome["run"]
    status = run_status(run)
    if printer is None:
        print_json(
            {
                "session_id": session_id,
                "run_id": run["run_id"],
                "status": status,
                "approval_mode": session["meta"]["approval_mode"],
                "unattended": session["meta"]["unattended"],
                "final_text": outcome["final_text"],
                "error": run["error"],
                "error_code": (run["checkpoint"] or {}).get("error_code"),
                "usage": outcome["usage"],
                "had_tool_error": outcome["had_tool_error"],
                "startup_diagnostics": startup["diagnostics"],
            }
        )
    else:
        printer.begin_request(outcome["final_request_id"])
        printer.finish(outcome["final_text"], outcome["final_reasoning"] or "")
        if status == "paused":
            print(f"Run stopped with status: paused\n{run['error'] or ''}", file=sys.stderr)
        elif status != "completed":
            print(f"Run {status}: {run['error'] or status}", file=sys.stderr)
    return _run_exit_code(status, (run["checkpoint"] or {}).get("error_code"))


def run_status(run: dict[str, Any]) -> str:
    return public_run_status(
        run["status"],
        run.get("suspend_reason"),
        run.get("termination_reason"),
    )


def _run_exit_code(status: str, error_code: str | None) -> int:
    if status == "completed":
        return 0
    if status in {"waiting_approval", "waiting_user", "waiting_child", "paused"}:
        return 4
    if status == "aborted":
        return 5
    return 6 if status == "failed" and error_code == TOOL_EXECUTION_FAILED else 1


class _RunPrinter:
    """Render the live stream with constant state, without retaining Run events."""

    def __init__(self) -> None:
        self.in_reasoning = False
        self.streamed_text = False
        self.saw_text = False
        self.request_id: str | None = None
        self.text_length = 0
        self.reasoning_length = 0

    def __call__(self, event: dict[str, Any]) -> None:
        if event["kind"] == "snapshot":
            stream = event["payload"]["stream"]
            self.begin_request(stream["request_id"])
            parts = (
                ("reasoning_delta", stream["reasoning"][self.reasoning_length :]),
                ("text_delta", stream["text"][self.text_length :]),
            )
            for kind, text in parts:
                if text:
                    self({"kind": kind, "payload": {"text": text}})
        elif event["kind"] == "state" and "request_id" in event["payload"]:
            self.begin_request(event["payload"]["request_id"])
        elif event["kind"] == "diagnostic":
            message = event["payload"].get("message") or event["payload"].get("error")
            if isinstance(message, str) and message:
                print(f"[{event['payload'].get('severity', 'error')}] {message}", file=sys.stderr)
        elif event["kind"] == "text_delta":
            text = event["payload"].get("text")
            if not isinstance(text, str) or not text:
                return
            if self.in_reasoning:
                sys.stdout.write(f"{_RESET}\n")
                self.in_reasoning = False
            self.text_length += len(text)
            self.streamed_text = self.saw_text = True
            sys.stdout.write(text)
        elif event["kind"] == "reasoning_delta":
            reasoning = event["payload"].get("text")
            if not isinstance(reasoning, str) or not reasoning:
                return
            if self.streamed_text:
                sys.stdout.write("\n")
                self.streamed_text = False
            if not self.in_reasoning:
                sys.stdout.write(_DIM_ITALIC)
                self.in_reasoning = True
            self.reasoning_length += len(reasoning)
            sys.stdout.write(reasoning)

    def begin_request(self, request_id: str | None) -> None:
        if request_id is not None and self.request_id != request_id:
            self.request_id = request_id
            self.text_length = self.reasoning_length = 0
            self.saw_text = False

    def finish(self, final_text: str, reasoning: str = "") -> None:
        if remaining := reasoning[self.reasoning_length :]:
            self({"kind": "reasoning_delta", "payload": {"text": remaining}})
        if not final_text and not self.saw_text and not self.in_reasoning:
            return
        if self.in_reasoning:
            sys.stdout.write(f"{_RESET}\n")
            self.in_reasoning = False
        sys.stdout.write(final_text[self.text_length :])
        sys.stdout.write("\n")
        sys.stdout.flush()


def run_run_command(args: argparse.Namespace) -> int:

    prompt = " ".join(args.prompt)
    if not (prompt.strip() or args.skill or args.session_ref or args.resource_ids):
        raise ConfigError("Provide a prompt, --resource, --skill or --session-ref")
    home = args.home
    provider_options = runtime_options(args)
    system_prompt = (
        args.run_system_prompt if args.run_system_prompt is not None else args.system_prompt
    )
    if args.afk and (args.approval_mode is not None or args.unattended is not None):
        raise ConfigError(
            "--afk cannot be combined with --approval-mode or --unattended/--no-unattended"
        )
    return asyncio.run(
        run_prompt(
            prompt,
            json_mode=args.json,
            home=home,
            session_id=args.session_id,
            title=args.title,
            provider_options=provider_options,
            system_prompt=system_prompt,
            queue_mode=args.queue_mode,
            approval_mode="full_auto" if args.afk else args.approval_mode,
            unattended=True if args.afk else args.unattended,
            resource_refs=args.resource_ids,
            skills=args.skill,
            session_refs=args.session_ref,
        )
    )
