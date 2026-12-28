from collections.abc import Callable
from dataclasses import asdict, dataclass
from typing import Literal, cast

from ouro.kernel.delegation import DelegationRecord
from ouro.kernel.errors import PersistenceError
from ouro.kernel.ports.storage import (
    DelegationStorePort,
    SessionQueryPort,
    UsageLedgerPort,
    message_text,
)
from ouro.kernel.run import RunRecord
from ouro.kernel.session import SessionCatalogIssue, SessionListQuery, SessionSnapshot
from ouro.kernel.tool import ToolCallRecord
from ouro.kernel.values import Json, JsonObject


@dataclass(frozen=True, slots=True)
class PendingInteraction:
    delegation_id: str
    session_id: str
    run_id: str
    call: ToolCallRecord


def terminal_status(run: RunRecord) -> Literal["completed", "cancelled", "failed"]:
    if run.status == "completed":
        return "completed"
    return "cancelled" if run.termination_reason == "aborted" else "failed"


def current_result(link: DelegationRecord, run: RunRecord | None) -> JsonObject:
    result = link.result or {}
    if run is None or run.status not in {"completed", "terminated"}:
        return {}
    delivery_id = run.checkpoint_state.delivery_id
    if result.get("run_id") != run.run_id or result.get("delivery_id") != delivery_id:
        return {}
    return result


def latest_run(query: SessionQueryPort, link: DelegationRecord) -> RunRecord | None:
    return query.get_run(link.child_session_id) if link.child_session_id else None


def delegation_handle(link: DelegationRecord, run: RunRecord | None) -> JsonObject:
    rid = (link.result or {}).get("run_id")
    status: str = link.status
    # The child's latest run can be ahead of the parent's delivery record.
    if run:
        rid = run.run_id
        status = terminal_status(run) if run.status == "terminated" else run.public_status
    return {
        "revision": link.revision,
        "delegation_id": link.delegation_id,
        "root_session_id": link.root_session_id,
        "parent_session_id": link.parent_session_id,
        "parent_run_id": link.parent_run_id,
        "parent_batch_id": link.parent_batch_id,
        "parent_tool_call_id": link.parent_tool_call_id,
        "child_session_id": link.child_session_id,
        "child_run_id": rid,
        "agent_id": link.definition["agent_id"],
        "agent_name": link.definition["name"],
        "nickname": link.authority.constraints.get("nickname"),
        "status": "aborted" if status == "cancelled" else status,
        "execution_mode": link.execution_mode,
        "control_state": "closed" if link.closed else "open",
        "approval_mode": link.authority.approval_mode,
        "unattended": link.authority.unattended,
    }


def read_delegation(
    query: SessionQueryPort,
    link: DelegationRecord,
    result_error: Callable[[RunRecord], str | None],
) -> JsonObject:
    run = latest_run(query, link)
    terminal = run if run and run.status in {"completed", "terminated"} else None
    result = current_result(link, run)
    mid = cast(str | None, result.get("result_message_id"))
    if terminal and not result:
        mid = query.run_result(terminal.session_id, terminal.run_id).message_id
    return {
        "handle": delegation_handle(link, run),
        "result_message_id": mid,
        "error": result_error(terminal) if terminal else None,
        "terminal_status": terminal.termination_reason or terminal.status if terminal else None,
        "final_text": message_text(query, terminal.session_id, mid) if terminal else "",
    }


def delegation_node(
    query: SessionQueryPort,
    link: DelegationRecord,
    pending: tuple[PendingInteraction, ...],
) -> JsonObject:
    run = latest_run(query, link)
    result = current_result(link, run)
    return delegation_handle(link, run) | {
        "session_id": link.child_session_id,
        "task_description": link.authority.constraints.get("description") or link.task,
        "budget": asdict(link.budget) if link.budget else {},
        "usage": result.get("usage") or {},
        "delivery_status": "delivered" if result.get("delivered") else None,
        "pending_interactions": [
            {
                "kind": "approval" if i.call.status == "waiting_approval" else "user_input",
                "tool_call_id": i.call.tool_call_id,
                "tool_name": i.call.tool_name,
                "request_id": i.call.tool_call_id,
                "requested_at": (
                    i.call.started_at or query.get_run(i.session_id, i.run_id).updated_at
                ).isoformat(),
            }
            for i in pending
            if i.delegation_id == link.delegation_id
        ],
    }


def navigation_node(
    query: SessionQueryPort,
    relations: DelegationStorePort,
    parent: str,
    run_id: str,
    call_id: str,
    batch_id: str | None,
) -> JsonObject | None:
    root = query.get_session(parent).meta.root_session_id
    matches = [
        link
        for link in relations.list_delegations(root)
        if link.parent_session_id == parent
        and link.parent_run_id == run_id
        and link.parent_tool_call_id == call_id
        and (batch_id is None or link.parent_batch_id == batch_id)
    ]
    if len(matches) > 1:
        raise PersistenceError("The tool call belongs to multiple delegation batches")
    if not matches or not matches[0].child_session_id:
        return None
    return delegation_node(query, matches[0], interactions(query, relations, root))


def tree_snapshot(
    query: SessionQueryPort,
    relations: DelegationStorePort,
    usage_store: UsageLedgerPort,
    root: str,
) -> JsonObject:
    if query.get_session(root).meta.kind != "primary":
        raise ValueError("agent tree requires a primary session")
    pending = interactions(query, relations, root)
    nodes: list[Json] = []
    active = waiting = terminal = revision = 0
    for link in relations.list_delegations(root):
        node = delegation_node(query, link, pending)
        status = str(node["status"])
        if status in {"completed", "aborted", "failed"}:
            terminal += 1
        elif status.startswith("waiting"):
            waiting += 1
        else:
            active += 1
        revision += 1 + link.revision
        nodes.append(node)
    usage = usage_store.query_session_tree_usage(root)
    return {
        "root_session_id": root,
        "revision": revision,
        "nodes": nodes,
        "active_count": active,
        "waiting_count": waiting,
        "terminal_count": terminal,
        "pending_interaction_count": len(pending),
        "root_usage": asdict(usage) | {"billing_modes": list(usage.billing_modes)},
    }


def sessions(query: SessionQueryPort, root: str) -> tuple[SessionSnapshot, ...]:
    result: list[SessionSnapshot] = []
    for archived in (False, True):
        offset = 0
        while rows := query.list_sessions(
            SessionListQuery(archived=archived, root_session_id=root, offset=offset)
        ):
            result.extend(
                query.get_session(row.session_id)
                for row in rows
                if not isinstance(row, SessionCatalogIssue)
            )
            offset += len(rows)
    return tuple(result)


def interactions(
    query: SessionQueryPort, relations: DelegationStorePort, root: str
) -> tuple[PendingInteraction, ...]:
    result: list[PendingInteraction] = []
    for link in relations.list_delegations(root):
        if not link.child_session_id or link.closed:
            continue
        child = query.get_session(link.child_session_id)
        run_id = child.state.active_run_id
        if run_id and child.state.status == "suspended":
            batch = query.get_active_tool_batch(child.meta.session_id, run_id)
            if batch:
                result.extend(
                    PendingInteraction(link.delegation_id, child.meta.session_id, run_id, call)
                    for call in batch.calls
                    if call.status in {"waiting_user", "waiting_approval"}
                )
    return tuple(result)
