import argparse
import asyncio
import json
import sys
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import quote

from ouro.adapters.sqlite import SQLiteStore
from ouro.cli.arguments import (
    add_command_options,
    add_home_option,
    canonical_choice,
    output_options,
)
from ouro.cli.io import print_json, report_error
from ouro.kernel.errors import (
    MissingRecordError,
    OuroError,
    SessionNotFoundError,
    TreeMembershipChanged,
)
from ouro.kernel.permissions import SESSION_APPROVAL_MODES
from ouro.kernel.session import ApprovalMode as SessionApprovalMode
from ouro.kernel.session import (
    CatalogEntry,
    SessionCatalogIssue,
    SessionListQuery,
    SessionMetaPatch,
    SessionUiMetaPatch,
    TrashedTree,
)
from ouro.local import resolve_home

if TYPE_CHECKING:
    from ouro.server.client import EngineClient


def add_session_parser(subparsers: argparse._SubParsersAction) -> None:
    session_parser = subparsers.add_parser("session", help="Manage sessions")
    session_subparsers = session_parser.add_subparsers(
        dest="session_command",
        required=True,
    )

    list_parser = session_subparsers.add_parser("list", help="List sessions")
    add_command_options(list_parser)
    list_parser.add_argument("--search", help="Search title, preview, workspace, model, and tags")
    list_parser.add_argument(
        "--status",
        dest="statuses",
        action="append",
        type=canonical_choice(
            {
                "idle": "idle",
                "active": "active",
                "waiting-approval": "waiting_approval",
                "waiting-user": "waiting_user",
                "failed": "failed",
                "paused": "paused",
                "recoverable": "recoverable",
                "completed": "completed",
            }
        ),
        choices=(
            "idle",
            "active",
            "waiting_approval",
            "waiting_user",
            "failed",
            "paused",
            "recoverable",
            "completed",
        ),
        metavar="STATUS",
        help="Filter by catalog status; repeat to select multiple statuses",
    )
    list_parser.add_argument(
        "--archived",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Filter by archive state",
    )
    list_parser.add_argument(
        "--pinned",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Filter by pinned state",
    )
    list_parser.add_argument("--workspace", help="Filter by exact workspace")
    list_parser.add_argument("--model", help="Filter by exact model route")
    list_parser.add_argument("--tag", dest="tags", action="append", help="Require a tag")
    list_parser.add_argument(
        "--sort",
        type=canonical_choice(
            {"updated-desc": "updated_desc", "created-desc": "created_desc", "title": "title"}
        ),
        choices=("updated_desc", "created_desc", "title"),
        default="updated-desc",
        metavar="{updated-desc,created-desc,title}",
    )

    show_parser = session_subparsers.add_parser("show", help="Show session details")
    show_parser.add_argument("session_id", help="Session id")
    add_command_options(show_parser)

    summary_parser = session_subparsers.add_parser(
        "summary", help="Show all saved session compaction summaries"
    )
    summary_parser.add_argument("session_id", help="Session id")
    add_command_options(summary_parser)

    context_parser = session_subparsers.add_parser(
        "context",
        help="Show the latest prepared Provider request context",
    )
    context_parser.add_argument("session_id", help="Session id")
    context_parser.add_argument(
        "--content",
        action="store_true",
        help="Include the exact provider-neutral content from that request",
    )
    add_command_options(context_parser)

    rename_parser = session_subparsers.add_parser("rename", help="Rename a session")
    rename_parser.add_argument("session_id", help="Session id")
    rename_parser.add_argument("title", help="New title")
    add_command_options(rename_parser)

    tags_parser = session_subparsers.add_parser(
        "tags",
        help="Replace a session's tags; omit TAG to clear them",
    )
    tags_parser.add_argument("session_id", help="Session id")
    tags_parser.add_argument("tags", nargs="*", metavar="TAG", help="Complete replacement tag set")
    add_command_options(tags_parser)

    approval_mode_parser = session_subparsers.add_parser(
        "approval-mode",
        help="Set the approval mode for a session",
    )
    approval_mode_parser.add_argument("session_id", help="Session id")
    approval_mode_parser.add_argument(
        "mode",
        choices=SESSION_APPROVAL_MODES,
        help="Session approval mode",
    )
    add_command_options(approval_mode_parser)

    unattended_parser = session_subparsers.add_parser(
        "unattended",
        help="Change how future approvals and questions are handled without changing approval mode",
    )
    unattended_parser.add_argument("session_id", help="Session id")
    unattended_parser.add_argument(
        "state",
        choices=["on", "off"],
        help=(
            "On declines new approvals and handles new questions automatically. "
            "Existing requests stay pending."
        ),
    )
    add_command_options(unattended_parser)

    afk_parser = session_subparsers.add_parser(
        "afk",
        help="Set full_auto + unattended (on) or ask + interactive (off)",
    )
    afk_parser.add_argument("session_id", help="Session id")
    afk_parser.add_argument(
        "state",
        choices=["on", "off"],
        help=("Use on for full_auto + unattended, off for ask + interactive prompts"),
    )
    add_command_options(afk_parser)

    for command, help_text in (
        ("archive", "Archive a session"),
        ("unarchive", "Restore an archived session to the catalog"),
        ("pin", "Pin a session"),
        ("unpin", "Unpin a session"),
    ):
        state_parser = session_subparsers.add_parser(command, help=help_text)
        state_parser.add_argument("session_id", help="Session id")
        add_command_options(state_parser)

    branch_parser = session_subparsers.add_parser("branch", help="Branch at a message boundary")
    branch_parser.add_argument("session_id", help="Source session id")
    branch_parser.add_argument("message_id", help="Canonical source message id")
    add_command_options(branch_parser)

    remove_parser = session_subparsers.add_parser("remove", help="Remove a session")
    remove_parser.add_argument("session_id", help="Session id")
    add_home_option(remove_parser)

    remove_parser.add_argument("--force", action="store_true", help="Skip confirmation")
    remove_parser.add_argument("--json", action="store_true", help="Print JSON")

    messages_parser = session_subparsers.add_parser("messages", help="Show session messages")
    messages_parser.add_argument("session_id", help="Session id")
    add_home_option(messages_parser)

    messages_parser.add_argument("--cursor", type=int, default=0, help="Opaque page cursor")
    messages_parser.add_argument("--limit", type=int, default=100, help="Page size (1-1000)")
    messages_parser.add_argument("--json", action="store_true", help="Print JSON")

    compact_parser = session_subparsers.add_parser(
        "compact",
        help="Summarize and compress older session context",
    )
    compact_parser.add_argument("session_id", help="Session id")
    add_command_options(compact_parser)


def list_sessions(
    *,
    home: str | Path | None = None,
    json_mode: bool = False,
    search: str | None = None,
    statuses: list[str] | None = None,
    archived: bool | None = None,
    pinned: bool | None = None,
    workspace: str | None = None,
    model: str | None = None,
    tags: list[str] | None = None,
    sort: Literal["updated_desc", "created_desc", "title"] = "updated_desc",
) -> int:
    from dataclasses import replace

    query = SessionListQuery(
        archived=archived,
        text=search,
        statuses=tuple(statuses or ()),
        pinned=pinned,
        workspace=workspace,
        model=model,
        tags=tuple(tags or ()),
        sort=sort,
    )
    with SQLiteStore(resolve_home(home)) as store:
        rows = []
        while page := store.query.list_sessions(query):
            rows.extend(page)
            if len(page) < query.limit:
                break
            query = replace(query, offset=query.offset + len(page))
    if json_mode:
        print_json({"status": "ok", "sessions": [_entry(s) for s in rows]})
    elif rows:
        print("Sessions:")
        for row in rows:
            if isinstance(row, SessionCatalogIssue):
                print(f"{row.session_id} unavailable {row.title}: {row.catalog_error}")
                continue
            print(
                f"{row.session_id} {row.catalog_status} {row.meta.model_route or '-'} {row.title}"
            )
    else:
        print("No sessions.")
    return 0


def _entry(row: CatalogEntry) -> dict[str, Any]:
    if isinstance(row, SessionCatalogIssue):
        return asdict(row) | {"health": "corrupt", "status": "unavailable"}
    return _summary(asdict(row))


def _summary(row: dict[str, Any]) -> dict[str, Any]:
    meta, ui, lineage = row["meta"], row["ui"], row.get("lineage") or {}
    return (
        meta
        | ui
        | {
            "session_kind": meta["kind"],
            "context_source_session_id": lineage["source_id"]
            if lineage.get("kind") == "side"
            else None,
            "parent_session_id": lineage["source_id"]
            if lineage.get("kind") == "branch"
            else meta["parent_session_id"],
            "forked_from_message_id": lineage.get("fork_message_id"),
            "forked_from_run_id": lineage.get("fork_run_id"),
            "status": row["catalog_status"],
            "current_model": meta["model_route"],
            **{
                key: row[key]
                for key in (
                    "active_run_id",
                    "last_activity_at",
                    "updated_at",
                    "message_count",
                    "run_count",
                    "resource_count",
                    "last_message_preview",
                )
            },
            "pending_interaction": {"waiting_approval": "approval", "waiting_user": "user"}.get(
                row["catalog_status"]
            ),
            "health": "ok",
        }
    )


async def _session_summary(client: EngineClient, sid: str) -> dict[str, Any]:
    rows = await client.request(
        "GET", "/v1/sessions?archived=all&session_id=" + quote(sid, safe="")
    )
    if not rows:
        raise SessionNotFoundError(f"session not found: {sid}")
    return _summary(rows[0])


def _update(
    home: str | Path | None,
    sid: str,
    json_mode: bool,
    description: str,
    *,
    meta: SessionMetaPatch | None = None,
    ui: SessionUiMetaPatch | None = None,
) -> int:
    from ouro.server.client import EngineClient

    async def apply() -> None:
        async with await EngineClient.connect(resolve_home(home)) as client:
            target = "/v1/sessions/" + quote(sid, safe="")
            if meta is not None:
                await client.request("PATCH", target + "/meta", **meta)
            if ui is not None:
                await client.request("PATCH", target + "/ui", **ui)
            if json_mode:
                print_json({"status": "ok", "session": await _session_summary(client, sid)})
            else:
                print(description)

    asyncio.run(apply())
    return 0


def rename_session(
    session_id: str,
    title: str,
    *,
    home: str | Path | None = None,
    json_mode: bool = False,
) -> int:
    return _update(
        home,
        session_id,
        json_mode,
        f"Session renamed: {session_id} -> {title}",
        ui={"title": title, "title_source": "user"},
    )


def set_session_tags(
    session_id: str,
    tags: list[str],
    *,
    home: str | Path | None = None,
    json_mode: bool = False,
) -> int:
    return _update(
        home,
        session_id,
        json_mode,
        f"Session tags: {session_id}",
        ui={"tags": tuple(dict.fromkeys(tags))},
    )


def set_session_approval_mode(
    session_id: str,
    approval_mode: SessionApprovalMode,
    *,
    home: str | Path | None = None,
    json_mode: bool = False,
) -> int:
    return _update(
        home,
        session_id,
        json_mode,
        f"Session approval mode: {session_id} -> {approval_mode}",
        meta={"approval_mode": approval_mode},
    )


def set_session_unattended(
    session_id: str,
    *,
    enabled: bool,
    home: str | Path | None = None,
    json_mode: bool = False,
) -> int:
    return _update(
        home,
        session_id,
        json_mode,
        f"Session unattended mode: {session_id} -> {'on' if enabled else 'off'}",
        meta={"unattended": enabled},
    )


def set_session_afk_mode(
    session_id: str,
    *,
    enabled: bool,
    home: str | Path | None = None,
    json_mode: bool = False,
) -> int:
    return _update(
        home,
        session_id,
        json_mode,
        f"Session AFK preset: {session_id} -> "
        f"{'full_auto + unattended' if enabled else 'ask + interactive'}",
        meta={
            "approval_mode": "full_auto" if enabled else "ask",
            "unattended": enabled,
        },
    )


def archive_session(
    session_id: str,
    *,
    archived: bool,
    home: str | Path | None = None,
    json_mode: bool = False,
) -> int:
    return _update(
        home,
        session_id,
        json_mode,
        f"Session {'archived' if archived else 'unarchived'}: {session_id}",
        ui={"archived": archived},
    )


def pin_session(
    session_id: str,
    *,
    pinned: bool,
    home: str | Path | None = None,
    json_mode: bool = False,
) -> int:
    return _update(
        home,
        session_id,
        json_mode,
        f"Session {'pinned' if pinned else 'unpinned'}: {session_id}",
        ui={"pinned": pinned},
    )


def branch_session(
    session_id: str,
    message_id: str,
    *,
    home: str | Path | None = None,
    json_mode: bool = False,
) -> int:
    from ouro.server.client import EngineClient

    async def fork() -> dict[str, Any]:
        async with await EngineClient.connect(resolve_home(home)) as client:
            result = await client.request(
                "POST", f"/v1/sessions/{quote(session_id, safe='')}/fork", point=message_id
            )
            sid = result["session"]["meta"]["session_id"]
            result["session"] = await _session_summary(client, sid)
            return result

    try:
        result = asyncio.run(fork())
        sid = result["session"]["session_id"]
    except (OuroError, FileNotFoundError, ValueError) as exc:
        return report_error(exc, json_mode=json_mode)
    if json_mode:
        print_json({"status": "ok", **result, "diagnostics": []})
    else:
        print(f"Session branched: {session_id} -> {sid}")
    return 0


def show_session(
    session_id: str,
    *,
    home: str | Path | None = None,
    json_mode: bool = False,
) -> int:
    with SQLiteStore(resolve_home(home)) as store:
        rows = store.query.list_sessions(SessionListQuery(session_id=session_id, archived=None))
        if not rows:
            raise MissingRecordError(f"session not found: {session_id}")
        row = rows[0]
        if isinstance(row, SessionCatalogIssue):
            return report_error(ValueError(row.catalog_error), json_mode=json_mode)
        recent = store.query.get_run(session_id, row.recent_run_id) if row.recent_run_id else None
        if json_mode:
            print_json(
                {
                    "status": "ok",
                    "session": _entry(row) | asdict(store.query.get_session(session_id).state),
                    "recent_run": recent,
                }
            )
        else:
            print(
                f"Session: {session_id}\nTitle: {row.title}\n"
                f"Status: {row.status}\nModel: {row.meta.model_route or '-'}"
            )
    return 0


def show_session_summaries(
    session_id: str,
    *,
    home: str | Path | None = None,
    json_mode: bool = False,
) -> int:
    with SQLiteStore(resolve_home(home)) as store:
        try:
            active = store.query.get_session(session_id).state.active_compaction_id
        except MissingRecordError:
            return report_error(
                SessionNotFoundError(f"session not found: {session_id}"), json_mode=json_mode
            )
        summaries = [
            asdict(record) | {"active": record.compaction_id == active}
            for record in store.query.list_compactions(session_id)
        ]
    if json_mode:
        print_json({"status": "ok", "session_id": session_id, "summaries": summaries})
    elif summaries:
        print(f"Summaries for session {session_id}:")
        for index, item in enumerate(summaries, 1):
            state = "active" if item["active"] else "inactive"
            print(
                f"#{index} {item['compaction_id']} [{state}] {item['created_at']}\n"
                f"{item['summary']}"
            )
    else:
        print(f"No summaries for session {session_id}.")
    return 0


def show_session_context(
    session_id: str,
    *,
    include_content: bool = False,
    home: str | Path | None = None,
    json_mode: bool = False,
) -> int:
    from ouro.app.context.inspection import inspect_request

    try:
        with SQLiteStore(resolve_home(home)) as store:
            result = inspect_request(
                store.context_query, store.resources, session_id, content=include_content
            )
    except (OuroError, FileNotFoundError, ValueError) as exc:
        return report_error(exc, json_mode=json_mode)
    if json_mode:
        print_json({"status": "ok", **result})
    elif status := result["context_status"]:
        print(
            f"Context: {status['context_id']}\nRoute: {status['model_route']}\n"
            f"Size: {status['metrics']['estimated_input_tokens']} estimated input tokens\n"
            f"Prepared: {status['prepared_at']}"
        )
        if include_content:
            print(json.dumps(result["provider_context"], ensure_ascii=False, indent=2))
    else:
        print("No Provider context has been prepared for this Session.")
    return 0


def _confirm_session_removal(root_id: str, members: tuple[str, ...]) -> bool:
    answer = input(
        f"Move the complete Session tree {root_id} ({len(members)} Session(s): "
        f"{', '.join(members)}) to trash and discard unfinished runs? [y/N] "
    )
    return answer.strip().lower() in {"y", "yes"}


def remove_session(
    session_id: str,
    *,
    home: str | Path | None = None,
    force: bool = False,
    json_mode: bool = False,
) -> int:
    from ouro.server.client import EngineClient

    async def remove() -> TrashedTree | None:
        async with await EngineClient.connect(resolve_home(home)) as client:
            base = "/v1/sessions/" + quote(session_id, safe="")
            while True:
                scope = await client.request("GET", base + "/tree-members")
                members = tuple(scope["members"])
                if not force and not _confirm_session_removal(scope["session_id"], members):
                    return None
                try:
                    data = await client.request("POST", base + "/trash", confirmed=members)
                    return TrashedTree(
                        data["trash_id"], data["session_id"], tuple(data["session_ids"])
                    )
                except TreeMembershipChanged as exc:
                    print(str(exc), file=sys.stderr)

    try:
        result = asyncio.run(remove())
        if result is None:
            if json_mode:
                print_json({"status": "cancelled"})
            else:
                print("Cancelled.")
            return 0
    except Exception as exc:  # noqa: BLE001
        return report_error(exc, json_mode=json_mode)

    if json_mode:
        print_json(
            {
                "status": "ok",
                "removed": list(result.session_ids),
                "root_session_id": result.session_id,
                "trash_id": result.trash_id,
            }
        )
    else:
        print(
            "Session tree removed to trash: "
            f"{result.session_id} ({len(result.session_ids)} Session(s))"
        )
    return 0


def list_session_messages(
    session_id: str,
    *,
    home: str | Path | None = None,
    cursor: int = 0,
    limit: int = 100,
    json_mode: bool = False,
) -> int:
    with SQLiteStore(resolve_home(home)) as store:
        page = store.query.list_messages(session_id, after_seq=cursor, limit=limit)
    if json_mode:
        print_json({"status": "ok", "messages": page.messages, "next_cursor": page.next_after_seq})
    elif page.messages:
        for message in page.messages:
            print(f"[{message.role}] {message.content}")
        if page.next_after_seq is not None:
            print(f"Next cursor: {page.next_after_seq}")
    else:
        print("No messages.")
    return 0


async def compact_session(
    session_id: str,
    *,
    home: str | Path | None = None,
    json_mode: bool = False,
) -> int:
    from ouro.server.client import EngineClient

    try:
        async with await EngineClient.connect(resolve_home(home)) as client:
            result = await client.request(
                "POST", f"/v1/sessions/{quote(session_id, safe='')}/compact"
            )
    except MissingRecordError:
        return report_error(OuroError(f"session not found: {session_id}"), json_mode=json_mode)
    except (OuroError, ValueError, RuntimeError) as exc:
        return report_error(exc, json_mode=json_mode)
    return _print_compaction_result(result, json_mode=json_mode)


def _print_compaction_result(result: dict[str, Any], *, json_mode: bool) -> int:
    run = result["run"]
    record = result["compaction"] or {}
    status = run["termination_reason"] or ("skipped" if result["skipped"] else "ok")
    route = record.get("model_route")
    provider, _, endpoint = (route or "").partition("/")
    if json_mode:
        print_json(
            {
                "status": status,
                "session_id": run["session_id"],
                "run_id": run["run_id"],
                "skipped": result["skipped"],
                "compaction_id": record.get("compaction_id"),
                "covered_message_count": record.get("covered_message_count", 0),
                "model_route": route,
                "model_provider": provider or None,
                "model_endpoint_id": endpoint or None,
                "model_id": record.get("model_id"),
                "model_fallback_reason": record.get("model_fallback_reason"),
                **({"error": run["error"]} if run.get("error") else {}),
            }
        )
    elif status == "aborted":
        print(f"Compaction aborted: {run['run_id']}")
    elif status == "failed":
        print(f"Compaction failed: {run['error']}", file=sys.stderr)
    elif result["skipped"]:
        print("Compaction skipped: no complete older turn is eligible.")
    else:
        print(
            f"Compaction completed: {record['compaction_id']} "
            f"({record['covered_message_count']} messages covered)."
        )
    return 1 if status == "failed" else 0


def run_session_command(args: argparse.Namespace) -> int:

    command = args.session_command
    common = output_options(args)
    if command == "list":
        return list_sessions(
            **common,
            search=args.search,
            statuses=args.statuses,
            archived=args.archived,
            pinned=args.pinned,
            workspace=args.workspace,
            model=args.model,
            tags=args.tags,
            sort=args.sort,
        )
    if command == "show":
        return show_session(args.session_id, **common)
    if command == "summary":
        return show_session_summaries(args.session_id, **common)
    if command == "context":
        return show_session_context(args.session_id, include_content=args.content, **common)
    if command == "rename":
        return rename_session(args.session_id, args.title, **common)
    if command == "tags":
        return set_session_tags(args.session_id, args.tags, **common)
    if command == "approval-mode":
        return set_session_approval_mode(args.session_id, args.mode, **common)
    if command == "unattended":
        return set_session_unattended(args.session_id, enabled=args.state == "on", **common)
    if command == "afk":
        return set_session_afk_mode(args.session_id, enabled=args.state == "on", **common)
    if command in {"archive", "unarchive"}:
        return archive_session(args.session_id, archived=command == "archive", **common)
    if command in {"pin", "unpin"}:
        return pin_session(args.session_id, pinned=command == "pin", **common)
    if command == "branch":
        return branch_session(args.session_id, args.message_id, **common)
    if command == "remove":
        return remove_session(args.session_id, force=args.force, **common)
    if command == "messages":
        return list_session_messages(
            args.session_id, cursor=args.cursor, limit=args.limit, **common
        )
    if command == "compact":
        return asyncio.run(compact_session(args.session_id, **common))
    raise AssertionError(f"unknown session command: {command}")
