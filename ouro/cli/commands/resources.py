from __future__ import annotations

import argparse
import asyncio
from pathlib import Path
from typing import Any
from urllib.parse import quote

from ouro.cli.arguments import (
    add_command_options,
    output_options,
)
from ouro.cli.io import print_json
from ouro.kernel.errors import MissingRecordError, OuroError
from ouro.local import is_managed_data_path, resolve_home
from ouro.server.client import EngineClient
from ouro.transfer.archive import archive_output


def add_resource_parser(subparsers: argparse._SubParsersAction) -> None:
    resource_parser = subparsers.add_parser("resource", help="Manage Session resources")
    resource_subparsers = resource_parser.add_subparsers(
        dest="resource_command",
        required=True,
    )

    import_parser = resource_subparsers.add_parser("import", help="Import a local file")
    import_parser.add_argument("session_id", help="Session id")
    import_parser.add_argument("path", help="Source file")
    import_parser.add_argument("--media-type", help="Override detected media type")
    add_command_options(import_parser)

    list_parser = resource_subparsers.add_parser("list", help="List Session resources")
    list_parser.add_argument("session_id", help="Session id")
    add_command_options(list_parser)

    show_parser = resource_subparsers.add_parser("show", help="Show resource metadata")
    show_parser.add_argument("session_id", help="Session id")
    show_parser.add_argument("resource_id", help="Resource id")
    add_command_options(show_parser)

    export_parser = resource_subparsers.add_parser("export", help="Export resource content")
    export_parser.add_argument("session_id", help="Session id")
    export_parser.add_argument("resource_id", help="Resource id")
    export_parser.add_argument("output", help="Destination file")
    export_parser.add_argument("--force", action="store_true", help="Replace destination")
    add_command_options(export_parser)

    remove_parser = resource_subparsers.add_parser("remove", help="Remove a Session reference")
    remove_parser.add_argument("session_id", help="Session id")
    remove_parser.add_argument("resource_id", help="Resource id")
    remove_parser.add_argument("--force", action="store_true", help="Skip confirmation")
    add_command_options(remove_parser)


def resource_info(resource: dict[str, Any]) -> dict[str, Any]:
    return resource | {
        "filename": resource["name"],
        "source": {"kind": "import", "name": resource["name"]},
    }


async def manage_resource(
    action: str,
    sid: str,
    *,
    home: str | Path | None,
    json_mode: bool,
    resource_id: str | None = None,
    path: str | None = None,
    media_type: str | None = None,
    force: bool = False,
) -> int:
    output: dict[str, Any] = {"status": "ok"}
    line = ""
    base = "/v1/sessions/" + quote(sid, safe="") + "/resources"
    async with await EngineClient.connect(resolve_home(home)) as client:
        if action == "import" and path:
            source = Path(path).expanduser().resolve(strict=True)
            ref = await client.request(
                "POST", base + "/import", path=str(source), media_type=media_type
            )
            output.update(created=True, resource=resource_info(ref), diagnostics=[])
            line = f"Imported resource: {ref['resource_id']}"
        elif action == "list":
            refs = await client.request("GET", base)
            output.update(session_id=sid, resources=[resource_info(r) for r in refs])
            line = (
                "\n".join(
                    f"{r['resource_id']}\t{r['media_type']}\t{r['size']}\t{r['name']}" for r in refs
                )
                or "No resources."
            )
        elif action == "remove" and resource_id:
            if not force and input(
                f"Remove resource {resource_id} from session {sid}? [y/N] "
            ).strip().lower() not in {"y", "yes"}:
                output["status"] = "cancelled"
                line = "Cancelled."
            else:
                result = await client.request("DELETE", base + "/" + quote(resource_id, safe=""))
                output.update(
                    session_id=sid,
                    resource_id=resource_id,
                    content_collected=result["content_collected"],
                    diagnostics=[],
                )
                line = f"Removed resource reference: {resource_id}"
        elif action in {"show", "export"} and resource_id:
            selected = await client.request("GET", base + "?ids=" + quote(resource_id, safe=""))
            if not selected:
                raise MissingRecordError(resource_id)
            [ref] = selected
            if action == "show":
                output.update(resource=resource_info(ref))
                line = (
                    f"Resource: {resource_id}\nMedia type: {ref['media_type']}\n"
                    f"Size: {ref['size']}\nSource: {ref['name']}\nCreated: {ref['created_at']}"
                )
            elif path:
                destination = Path(path).expanduser().resolve()
                if is_managed_data_path(home, destination):
                    raise OuroError("export destination must be outside OURO's managed data paths")
                with archive_output(destination, replace=force) as temp, temp.open("wb") as target:
                    await client.download_resource(sid, resource_id, target, size=ref["size"])
                output.update(resource_id=resource_id, path=str(destination))
                line = f"Exported resource to: {destination}"
        else:
            raise ValueError("invalid resource operation")
    if json_mode:
        print_json(output)
    else:
        print(line)
    return 0


def run_resource_command(args: argparse.Namespace) -> int:

    return asyncio.run(
        manage_resource(
            args.resource_command,
            args.session_id,
            resource_id=getattr(args, "resource_id", None),
            path=getattr(args, "path", None) or getattr(args, "output", None),
            force=getattr(args, "force", False),
            media_type=getattr(args, "media_type", None),
            **output_options(args),
        )
    )
