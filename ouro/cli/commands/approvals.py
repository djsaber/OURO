from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path
from urllib.parse import quote

from ouro.cli.arguments import (
    add_command_options,
    output_options,
    parse_json_object,
)
from ouro.cli.commands.run import run_status
from ouro.cli.io import print_json, report_error
from ouro.kernel.errors import ConflictError, MissingRecordError, OuroError
from ouro.local import resolve_home


def add_approval_parsers(subparsers: argparse._SubParsersAction) -> None:
    approve_parser = subparsers.add_parser(
        "approve",
        help="Approve a pending tool call for a session",
    )
    approve_parser.add_argument("session_id", help="Session id")
    approve_parser.add_argument("--run", dest="run_id", help="Run id (default: active run)")
    approve_parser.add_argument(
        "--modify",
        type=parse_json_object,
        help="Modified tool arguments as a JSON object",
    )
    add_command_options(approve_parser)

    reject_parser = subparsers.add_parser(
        "reject",
        help="Reject a pending tool call for a session",
    )
    reject_parser.add_argument("session_id", help="Session id")
    reject_parser.add_argument("--run", dest="run_id", help="Run id (default: active run)")
    reject_parser.add_argument("--reason", default="User rejected", help="Rejection reason")
    add_command_options(reject_parser)

    abort_parser = subparsers.add_parser(
        "abort",
        help="Abort the active run for a session",
    )
    abort_parser.add_argument("session_id", help="Session id")
    abort_parser.add_argument("--run", dest="run_id", help="Run id (default: active run)")
    abort_parser.add_argument("--reason", default="User aborted", help="Abort reason")
    add_command_options(abort_parser)


async def control_run(
    action: str,
    session_id: str,
    *,
    home: str | Path | None = None,
    run_id: str | None = None,
    reason: str | None = None,
    arguments: dict[str, object] | None = None,
    json_mode: bool = False,
) -> int:
    from ouro.server.client import EngineClient

    base = "/v1/sessions/" + quote(session_id, safe="")
    try:
        async with await EngineClient.connect(resolve_home(home)) as client:
            if run_id is None:
                session = await client.request("GET", base)
                run_id = session["state"]["active_run_id"]
            if not run_id:
                raise ConflictError("Session has no active run")
            url = base + "/runs/" + quote(run_id, safe="")
            if action == "abort":
                await client.request("POST", url + "/abort", reason=reason)
            else:
                batch = await client.request("GET", url + "/tools")
                call = next(
                    (
                        c
                        for c in (batch or {}).get("calls", ())
                        if c["status"] == "waiting_approval"
                    ),
                    None,
                )
                if call is None:
                    raise ConflictError("Run has no pending approval")
                answer: dict[str, object] = {"approved": action == "approve"}
                if arguments is not None:
                    answer["arguments"] = arguments
                if reason:
                    answer["reason"] = reason
                await client.request(
                    "POST",
                    base + "/interactions/" + quote(call["tool_call_id"], safe="") + "/resolve",
                    run_id=run_id,
                    batch_id=call["batch_id"],
                    attempt=call["attempt"],
                    wait_id=call.get("wait_id"),
                    answer=answer,
                )
            outcome = await client.request("GET", url + "/result")
    except (OuroError, ValueError, MissingRecordError, OSError) as exc:
        return report_error(exc, json_mode=json_mode)
    run = outcome["run"]
    status = run_status(run)
    if json_mode:
        print_json(
            {
                "status": status,
                "session_id": session_id,
                "run_id": run_id,
                "final_text": outcome["final_text"],
                "error": run["error"],
                "error_code": (run["checkpoint"] or {}).get("error_code"),
                "usage": outcome["usage"],
                "had_tool_error": outcome["had_tool_error"],
            }
        )
    elif status == "completed":
        print(outcome["final_text"])
    elif status == "aborted":
        print(f"Run aborted: {run['error'] or 'User aborted'}")
    else:
        print(f"Run status: {status}", file=sys.stderr)
    return 0 if status in {"completed", "aborted"} else 1


def run_approval_command(args: argparse.Namespace) -> int:

    return asyncio.run(
        control_run(
            args.command,
            args.session_id,
            run_id=args.run_id,
            reason=getattr(args, "reason", None),
            arguments=getattr(args, "modify", None),
            **output_options(args),
        )
    )
