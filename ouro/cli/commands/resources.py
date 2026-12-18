from __future__ import annotations

import argparse
import mimetypes
import re
from dataclasses import asdict
from pathlib import Path
from shutil import copyfileobj
from typing import Any

from ouro.adapters.sqlite import SQLiteStore
from ouro.cli.arguments import add_command_options
from ouro.cli.io import print_json
from ouro.kernel.errors import MissingRecordError, OuroError, ResourceError
from ouro.kernel.message import ResourceRef
from ouro.local import is_managed_data_path, resolve_home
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


def resource_info(resource: ResourceRef) -> dict[str, Any]:
    return asdict(resource) | {
        "filename": resource.name,
        "source": {"kind": "import", "name": resource.name},
    }


def manage_resource(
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
    with SQLiteStore(resolve_home(home)) as store:
        if action == "import" and path:
            source = Path(path).expanduser().resolve(strict=True)
            if not source.is_file() or source.stat().st_size > 100 * 1024 * 1024:
                raise ResourceError("resource must be a regular file within the 100 MiB limit")
            mime = media_type or mimetypes.guess_file_type(source)[0] or "application/octet-stream"
            if not re.fullmatch(r"[A-Za-z0-9!#$&^_.+-]+/[A-Za-z0-9!#$&^_.+-]+", mime):
                raise ResourceError("invalid media type")
            with source.open("rb") as stream:
                ref = store.resources.put(sid, stream, name=source.name, media_type=mime)
            output.update(created=True, resource=resource_info(ref), diagnostics=[])
            line = f"Imported resource: {ref.resource_id}"
        elif action == "list":
            refs = store.resources.list(sid)
            output.update(session_id=sid, resources=[resource_info(r) for r in refs])
            line = (
                "\n".join(f"{r.resource_id}\t{r.media_type}\t{r.size}\t{r.name}" for r in refs)
                or "No resources."
            )
        elif action == "remove" and resource_id:
            if not force and input(
                f"Remove resource {resource_id} from session {sid}? [y/N] "
            ).strip().lower() not in {"y", "yes"}:
                output["status"] = "cancelled"
                line = "Cancelled."
            else:
                collected = store.remove_resource(sid, resource_id)
                output.update(
                    session_id=sid,
                    resource_id=resource_id,
                    content_collected=collected,
                    diagnostics=[],
                )
                line = f"Removed resource reference: {resource_id}"
        elif action == "show" and resource_id:
            with store.resources.open(sid, resource_id):
                selected = store.resources.list(sid, ids=(resource_id,))
                if not selected:
                    raise MissingRecordError(resource_id)
                [ref] = selected
                output.update(resource=resource_info(ref))
                line = (
                    f"Resource: {resource_id}\nMedia type: {ref.media_type}\n"
                    f"Size: {ref.size}\nSource: {ref.name}\nCreated: {ref.created_at.isoformat()}"
                )
        elif action == "export" and resource_id and path:
            destination = Path(path).expanduser().resolve()
            if is_managed_data_path(home, destination):
                raise OuroError("export destination must be outside OURO's managed data paths")
            with (
                store.resources.open(sid, resource_id) as stream,
                archive_output(destination, replace=force) as temp,
                temp.open("wb") as target,
            ):
                copyfileobj(stream, target)
            output.update(resource_id=resource_id, path=str(destination))
            line = f"Exported resource to: {destination}"
        else:
            raise ValueError("invalid resource operation")
    if json_mode:
        print_json(output)
    else:
        print(line)
    return 0
