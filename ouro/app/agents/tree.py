from dataclasses import dataclass

from ouro.kernel.ports.storage import DelegationStorePort, SessionQueryPort
from ouro.kernel.session import SessionCatalogIssue, SessionListQuery, SessionSnapshot
from ouro.kernel.tool import ToolCallRecord


@dataclass(frozen=True, slots=True)
class PendingInteraction:
    delegation_id: str
    session_id: str
    run_id: str
    call: ToolCallRecord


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
