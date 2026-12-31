from __future__ import annotations

import argparse
import asyncio
import json
import math
from dataclasses import asdict
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Literal, TypedDict, Unpack

from pydantic import TypeAdapter

from ouro.adapters.sqlite import SQLiteStore
from ouro.cli.arguments import (
    add_command_options,
    output_options,
)
from ouro.cli.io import print_json, report_error
from ouro.kernel.errors import OuroError
from ouro.kernel.usage import (
    BilledUsage,
    UsageCorrection,
    UsageDimension,
    UsageSelection,
    UsageSummary,
)
from ouro.local import resolve_home
from ouro.server.client import EngineClient


def add_usage_parser(subparsers: argparse._SubParsersAction) -> None:
    usage_parser = subparsers.add_parser(
        "usage",
        help="Inspect and manage global provider-reported token usage",
        description=(
            "Query the global provider usage ledger. Values come from provider responses; "
            "OURO context-size estimates are never recorded here."
        ),
    )
    commands = usage_parser.add_subparsers(dest="usage_command", required=True)

    summary = commands.add_parser("summary", help="Summarize matching usage")
    _add_usage_filter_args(summary)
    summary.add_argument(
        "--group-by",
        choices=(
            "date",
            "provider",
            "endpoint",
            "model",
            "workspace",
            "session",
            "run",
            "plugin",
            "purpose",
            "billing_mode",
        ),
        action="append",
        help="Repeat to group by several dimensions",
    )
    add_command_options(summary)

    list_parser = commands.add_parser("list", help="List provider request usage entries")
    _add_usage_filter_args(list_parser)
    list_parser.add_argument("--limit", type=int, default=100)
    list_parser.add_argument("--before", help="JSON next_cursor returned by usage list")
    add_command_options(list_parser)

    show = commands.add_parser("show", help="Show one usage entry")
    show.add_argument("entry_id")
    add_command_options(show)

    modify = commands.add_parser("modify", help="Append an audited correction to one entry")
    modify.add_argument("entry_id")
    modify.add_argument("--input-tokens", type=int)
    modify.add_argument("--output-tokens", type=int)
    modify.add_argument("--cache-read-tokens", type=int)
    modify.add_argument("--cache-write-tokens", type=int)
    cost = modify.add_mutually_exclusive_group()
    cost.add_argument("--estimated-cost", type=float)
    cost.add_argument("--clear-estimated-cost", action="store_true")
    modify.add_argument("--note", required=True, help="Reason retained in the audit log")
    add_command_options(modify)

    reset = commands.add_parser(
        "reset",
        help="Reset matching entries while retaining audit history",
    )
    _add_usage_filter_args(reset)
    reset.add_argument("--force", action="store_true", help="Skip confirmation")
    reset.add_argument("--note", required=True, help="Reason retained in the audit log")
    add_command_options(reset)

    audit = commands.add_parser("audit", help="Show recent ledger mutations")
    audit.add_argument("--limit", type=int, default=100)
    audit.add_argument("--before", type=int, help="next_cursor returned by usage audit")
    add_command_options(audit)


def _add_usage_filter_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--since",
        help="Inclusive ISO date/time; a bare date starts at UTC midnight",
    )
    parser.add_argument("--until", help="Inclusive ISO date or exclusive ISO date/time")
    parser.add_argument("--provider", dest="provider_ids", action="append")
    parser.add_argument("--endpoint", dest="endpoint_ids", action="append")
    parser.add_argument("--model", dest="model_ids", action="append")
    parser.add_argument("--session", dest="session_ids", action="append")
    parser.add_argument("--run", dest="run_ids", action="append")
    parser.add_argument("--plugin", dest="plugin_ids", action="append")
    parser.add_argument("--workspace", dest="workspaces", action="append")
    parser.add_argument(
        "--billing-mode",
        dest="billing_modes",
        action="append",
        choices=("unknown", "usage_based", "subscription"),
    )
    parser.add_argument(
        "--purpose",
        dest="purposes",
        action="append",
        choices=("agent", "compaction", "plugin"),
    )


class UsageFilterArgs(TypedDict, total=False):
    since: str | None
    until: str | None
    provider_ids: list[str] | None
    endpoint_ids: list[str] | None
    model_ids: list[str] | None
    session_ids: list[str] | None
    run_ids: list[str] | None
    plugin_ids: list[str] | None
    purposes: list[Literal["agent", "compaction", "plugin"]] | None
    workspaces: list[str] | None
    billing_modes: list[Literal["unknown", "usage_based", "subscription"]] | None


def summarize_usage(
    *,
    home: str | Path | None = None,
    group_by: tuple[UsageDimension, ...] = (),
    json_mode: bool = False,
    **filters: Unpack[UsageFilterArgs],
) -> int:
    try:
        selection = _usage_filter(**filters)
        with SQLiteStore(resolve_home(home)) as store:
            result = store.usage.summarize(selection, group_by)
    except (OuroError, ValueError) as exc:
        return report_error(exc, json_mode=json_mode)
    if json_mode:
        print_json(
            {
                "status": "ok",
                "usage_filter": _filter_output(selection),
                "group_by": group_by,
                "totals": _totals(result.totals),
                "groups": [
                    {"key": key, "totals": _totals(totals)} for key, totals in result.groups.items()
                ],
            }
        )
        return 0

    print("Usage summary:")
    _print_totals(result.totals, prefix="  ")
    if result.groups:
        print(f"By {', '.join(group_by)}:")
        for key, totals in result.groups.items():
            label = ", ".join(
                f"{name}={value if value is not None else '<none>'}"
                for name, value in zip(group_by, key, strict=True)
            )
            print(
                f"  {label}: {totals.requests} requests, "
                f"{(totals.input_tokens + totals.output_tokens)} tokens "
                f"({totals.input_tokens} input, {totals.output_tokens} output)"
            )
    return 0


def list_usage(
    *,
    home: str | Path | None = None,
    limit: int = 100,
    before: str | None = None,
    json_mode: bool = False,
    **filters: Unpack[UsageFilterArgs],
) -> int:
    try:
        cursor = None
        if before:
            raw = json.loads(before)
            if not isinstance(raw, dict) or not isinstance(raw.get("entry_id"), str):
                raise ValueError("invalid usage page cursor")
            when = raw.get("occurred_at")
            if not isinstance(when, str):
                raise ValueError("usage cursor requires an occurrence time")
            cursor = datetime.fromisoformat(when), raw["entry_id"]
        selection = _usage_filter(**filters)
        with SQLiteStore(resolve_home(home)) as store:
            result = store.usage.list_entries(selection, limit, cursor)
        after = (
            {"occurred_at": result.next_cursor[0].isoformat(), "entry_id": result.next_cursor[1]}
            if result.next_cursor
            else None
        )
    except (OuroError, ValueError) as exc:
        return report_error(exc, json_mode=json_mode)
    if json_mode:
        print_json(
            {
                "status": "ok",
                "usage_filter": _filter_output(selection),
                "entries": [_entry(item) for item in result.rows],
                "next_cursor": after,
                "total_matching": result.count,
                "truncated": after is not None,
            }
        )
        return 0
    if not result.rows:
        print("No provider usage entries.")
        return 0
    for item in result.rows:
        entry = item.entry
        route = "/".join(part for part in (entry.provider, entry.endpoint_id, entry.model) if part)
        print(
            f"{item.entry_id} {entry.occurred_at.isoformat()} {entry.purpose} {route} "
            f"in={entry.input_tokens} out={entry.output_tokens} "
            f"cache_read={entry.cache_read_tokens} cache_write={entry.cache_write_tokens} "
            f"billing_mode={entry.billing_mode} workspace={entry.workspace or '<none>'}"
        )
    if after is not None:
        print(f"Showing {len(result.rows)} of {result.count} matching entries.")
        print(f"Next cursor: {json.dumps(after)}")
    return 0


def show_usage_entry(
    entry_id: str,
    *,
    home: str | Path | None = None,
    json_mode: bool = False,
) -> int:
    try:
        with SQLiteStore(resolve_home(home)) as store:
            entry = store.usage.get_entry(entry_id)
    except KeyError:
        return report_error(ValueError(f"usage entry not found: {entry_id}"), json_mode=json_mode)
    except OuroError as exc:
        return report_error(exc, json_mode=json_mode)
    payload = _entry(entry)
    if json_mode:
        print_json({"status": "ok", "entry": payload})
    else:
        print_json(payload, indent=2)
    return 0


async def _correct(home: Path, entry_id: str, correction: UsageCorrection) -> BilledUsage:
    async with EngineClient.when_running(home) as client:
        if client is None:
            with SQLiteStore(home) as store:
                return store.usage.correct(entry_id, correction)
        result = await client.request(
            "POST", "/v1/usage/modify", entry_id=entry_id, correction=asdict(correction)
        )
        return TypeAdapter(BilledUsage).validate_python(result)


async def _reset(home: Path, selection: UsageSelection, note: str) -> UsageSummary:
    async with EngineClient.when_running(home) as client:
        if client is None:
            with SQLiteStore(home) as store:
                return store.usage.reset(selection, note)
        result = await client.request(
            "POST",
            "/v1/usage/reset",
            selection=TypeAdapter(UsageSelection).dump_python(selection, mode="json"),
            note=note,
        )
        return TypeAdapter(UsageSummary).validate_python(result)


def modify_usage_entry(
    entry_id: str,
    *,
    home: str | Path | None = None,
    input_tokens: int | None = None,
    output_tokens: int | None = None,
    cache_read_tokens: int | None = None,
    cache_write_tokens: int | None = None,
    estimated_cost: float | None = None,
    clear_estimated_cost: bool = False,
    note: str,
    json_mode: bool = False,
) -> int:
    try:
        if estimated_cost is not None and (not math.isfinite(estimated_cost) or estimated_cost < 0):
            raise ValueError("estimated cost must be finite and nonnegative")
        correction = UsageCorrection(
            note,
            input_tokens,
            output_tokens,
            cache_read_tokens,
            cache_write_tokens,
            round(estimated_cost * 1_000_000) if estimated_cost is not None else None,
            clear_estimated_cost,
        )
        item = asyncio.run(_correct(resolve_home(home), entry_id, correction))
    except KeyError:
        return report_error(ValueError(f"usage entry not found: {entry_id}"), json_mode=json_mode)
    except (OuroError, ValueError) as exc:
        return report_error(exc, json_mode=json_mode)
    if json_mode:
        entry = item.entry
        totals = UsageSummary(
            1,
            entry.input_tokens,
            entry.output_tokens,
            entry.cost_microusd,
            int(entry.cost_microusd is not None),
            entry.cache_read_tokens,
            entry.cache_write_tokens,
            (entry.billing_mode,),
        )
        print_json(
            {
                "status": "ok",
                "action": "replace",
                "affected_count": 1,
                "affected_totals": _totals(totals),
                "entry": _entry(item),
            }
        )
    else:
        print(f"Usage entry updated: {item.entry_id} revision {item.revision}")
    return 0


def reset_usage(
    *,
    home: str | Path | None = None,
    force: bool = False,
    note: str,
    json_mode: bool = False,
    **filters: Unpack[UsageFilterArgs],
) -> int:
    try:
        usage_filter = _usage_filter(**filters)
        if not force:
            if json_mode:
                raise ValueError("--force is required for a non-interactive JSON reset")
            confirm = input("Reset matching provider usage entries? [y/N] ").strip().lower()
            if confirm not in {"y", "yes"}:
                print("Cancelled.")
                return 0
        totals = asyncio.run(_reset(resolve_home(home), usage_filter, note))
    except (OuroError, ValueError) as exc:
        return report_error(exc, json_mode=json_mode)
    if json_mode:
        print_json(
            {
                "status": "ok",
                "action": "reset",
                "affected_totals": _totals(totals),
                "affected_count": totals.requests,
                "entry": None,
            }
        )
    else:
        print(
            f"Usage reset: {totals.requests} entries, "
            f"{totals.input_tokens + totals.output_tokens} tokens removed from active totals."
        )
    return 0


def audit_usage(
    *,
    home: str | Path | None = None,
    limit: int = 100,
    before: int | None = None,
    json_mode: bool = False,
) -> int:
    try:
        with SQLiteStore(resolve_home(home)) as store:
            result = store.usage.audit(limit, before)
    except (OuroError, ValueError) as exc:
        return report_error(exc, json_mode=json_mode)
    if json_mode:
        print_json(
            {
                "status": "ok",
                "total_events": result.count,
                "next_cursor": result.next_cursor,
                "truncated": result.next_cursor is not None,
                "events": [
                    {
                        "event_id": str(e.sequence),
                        "event_type": e.kind,
                        "recorded_at": e.recorded_at,
                        "entry_id": e.entry.entry_id if e.entry else None,
                        "entry": _entry(e.entry) if e.entry else None,
                        "note": e.note,
                        "usage_filter": _filter_output(e.selection) if e.selection else None,
                    }
                    for e in result.rows
                ],
            }
        )
        return 0
    if not result.rows:
        print("No usage ledger events.")
    for event in result.rows:
        target = event.entry.entry_id if event.entry else "filtered entries"
        print(f"{event.recorded_at.isoformat()} {event.kind} {target} {event.note or ''}".rstrip())
    if result.next_cursor is not None:
        print(f"Showing {len(result.rows)} of {result.count} events.")
        print(f"Next cursor: {result.next_cursor}")
    return 0


def _usage_filter(
    *,
    since: str | None = None,
    until: str | None = None,
    provider_ids: list[str] | None = None,
    endpoint_ids: list[str] | None = None,
    model_ids: list[str] | None = None,
    session_ids: list[str] | None = None,
    run_ids: list[str] | None = None,
    plugin_ids: list[str] | None = None,
    purposes: list[Literal["agent", "compaction", "plugin"]] | None = None,
    workspaces: list[str] | None = None,
    billing_modes: list[Literal["unknown", "usage_based", "subscription"]] | None = None,
) -> UsageSelection:
    values: dict[UsageDimension, tuple[str, ...]] = {
        "provider": tuple(provider_ids or ()),
        "endpoint": tuple(endpoint_ids or ()),
        "model": tuple(model_ids or ()),
        "session": tuple(session_ids or ()),
        "run": tuple(run_ids or ()),
        "plugin": tuple(plugin_ids or ()),
        "purpose": tuple(purposes or ()),
        "workspace": tuple(str(Path(value).expanduser().resolve()) for value in workspaces or ()),
        "billing_mode": tuple(billing_modes or ()),
    }
    return UsageSelection(
        _parse_boundary(since, inclusive_date_end=False),
        _parse_boundary(until, inclusive_date_end=True),
        {key: args for key, args in values.items() if args},
    )


def _filter_output(selection: UsageSelection) -> dict[str, Any]:
    result = {name: selection.matches.get(key, ()) for key, name in _FILTER_NAMES}
    return {**result, "occurred_from": selection.start, "occurred_to": selection.end}


_FILTER_NAMES: tuple[tuple[UsageDimension, str], ...] = (
    ("provider", "provider_ids"),
    ("endpoint", "endpoint_ids"),
    ("model", "model_ids"),
    ("session", "session_ids"),
    ("run", "run_ids"),
    ("plugin", "plugin_ids"),
    ("purpose", "purposes"),
    ("workspace", "workspaces"),
    ("billing_mode", "billing_modes"),
)


def _entry(item: BilledUsage) -> dict[str, Any]:
    data = asdict(item.entry) | {"entry_id": item.entry_id}
    for old, new in (("provider", "provider_id"), ("model", "model_id"), ("owner_id", "plugin_id")):
        data[new] = data.pop(old)
    cost = data.pop("cost_microusd")
    data.update(
        estimated_cost=cost / 1_000_000 if cost is not None else None,
        revision=item.revision,
        modified_at=item.modified_at,
        modification_note=item.note,
        run_kind=item.entry.run_kind or ("agent" if item.entry.run_id else None),
        metadata={
            "token_source": "provider_response",
            "billing_mode": item.entry.billing_mode,
            **({"manually_corrected": True} if item.revision > 1 else {}),
        },
    )
    return data


def _totals(row: UsageSummary) -> dict[str, Any]:
    return {
        "request_count": row.requests,
        "priced_request_count": row.priced_requests,
        "unpriced_request_count": row.requests - row.priced_requests,
        "total_tokens": row.input_tokens + row.output_tokens,
        "input_tokens": row.input_tokens,
        "output_tokens": row.output_tokens,
        "cache_read_tokens": row.cache_read_tokens,
        "cache_write_tokens": row.cache_write_tokens,
        "billing_modes": row.billing_modes,
        "estimated_cost": (row.cost_microusd or 0) / 1_000_000,
    }


def _parse_boundary(value: str | None, *, inclusive_date_end: bool) -> datetime | None:
    if value is None:
        return None
    normalized = value.strip()
    if not normalized:
        return None
    try:
        if len(normalized) == 10:
            parsed_date = date.fromisoformat(normalized)
            if inclusive_date_end:
                parsed_date += timedelta(days=1)
            return datetime.combine(parsed_date, time.min, tzinfo=UTC)
        # The CLI treats Z immediately after a date as midnight. fromisoformat
        # would instead treat it as a separator before an arbitrary time.
        if "Z" in normalized[:11]:
            normalized = normalized.replace("Z", "+00:00", 1)
        parsed = datetime.fromisoformat(normalized)
        return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed
    except ValueError as exc:
        raise ValueError(f"invalid ISO usage date/time: {value}") from exc


def _print_totals(totals: UsageSummary, *, prefix: str = "") -> None:
    print(f"{prefix}Requests: {totals.requests}")
    print(f"{prefix}Unpriced requests: {(totals.requests - totals.priced_requests)}")
    print(f"{prefix}Billing modes: {', '.join(totals.billing_modes) or '-'}")
    print(f"{prefix}Input tokens: {totals.input_tokens}")
    print(f"{prefix}Output tokens: {totals.output_tokens}")
    print(f"{prefix}Total tokens: {(totals.input_tokens + totals.output_tokens)}")
    print(f"{prefix}Cache read tokens: {totals.cache_read_tokens}")
    print(f"{prefix}Cache write tokens: {totals.cache_write_tokens}")
    if totals.priced_requests:
        suffix = " (partial)" if (totals.requests - totals.priced_requests) else ""
        print(
            f"{prefix}Estimated cost (USD): {(totals.cost_microusd or 0) / 1_000_000:.8f}{suffix}"
        )
    else:
        print(f"{prefix}Estimated cost (USD): -")


def run_usage_command(args: argparse.Namespace) -> int:

    command = args.usage_command
    common = output_options(args)
    if command == "summary":
        return summarize_usage(
            **common,
            **_usage_filters(args),
            group_by=tuple(args.group_by or ()),
        )
    if command == "list":
        return list_usage(
            **common,
            **_usage_filters(args),
            limit=args.limit,
            before=args.before,
        )
    if command == "show":
        return show_usage_entry(args.entry_id, **common)
    if command == "modify":
        return modify_usage_entry(
            args.entry_id,
            **common,
            input_tokens=args.input_tokens,
            output_tokens=args.output_tokens,
            cache_read_tokens=args.cache_read_tokens,
            cache_write_tokens=args.cache_write_tokens,
            estimated_cost=args.estimated_cost,
            clear_estimated_cost=args.clear_estimated_cost,
            note=args.note,
        )
    if command == "reset":
        return reset_usage(
            **common,
            **_usage_filters(args),
            force=args.force,
            note=args.note,
        )
    if command == "audit":
        return audit_usage(**common, limit=args.limit, before=args.before)
    raise AssertionError(f"unknown usage command: {command}")


def _usage_filters(args: argparse.Namespace) -> UsageFilterArgs:
    return {
        "since": args.since,
        "until": args.until,
        "provider_ids": args.provider_ids,
        "endpoint_ids": args.endpoint_ids,
        "model_ids": args.model_ids,
        "session_ids": args.session_ids,
        "run_ids": args.run_ids,
        "plugin_ids": args.plugin_ids,
        "purposes": args.purposes,
        "workspaces": args.workspaces,
        "billing_modes": args.billing_modes,
    }
