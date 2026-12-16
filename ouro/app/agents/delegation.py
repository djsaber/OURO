"""Delegated session ownership, frozen authority and root-scoped queries."""

from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, dataclass, replace
from typing import Literal, cast

from ouro.app.events import EventBus
from ouro.app.execution.engine import SessionScheduler
from ouro.app.sessions.inputs import input_message
from ouro.kernel.delegation import (
    AGENT_CONTROL_TOOL_NAMES,
    MAX_DELEGATION_RESOURCES,
    AgentDefinition,
    DelegatedAuthority,
    DelegationRecord,
    SpawnPolicy,
)
from ouro.kernel.errors import ConflictError, MissingRecordError, PersistenceError
from ouro.kernel.permissions import PermissionMode, restrict_tool_permission
from ouro.kernel.ports.storage import (
    DelegationStorePort,
    ResourceStorePort,
    SessionLedgerPort,
    SessionQueryPort,
    UsageLedgerPort,
    message_text,
)
from ouro.kernel.run import RunBudget, RunRecord
from ouro.kernel.session import (
    QueuedInput,
    SessionMeta,
    SessionSnapshot,
    SessionUiMeta,
)
from ouro.kernel.tool import ToolCallRecord, ToolDefinition
from ouro.kernel.values import Json, JsonObject, new_id, now

from .tree import PendingInteraction, interactions, sessions


def terminal_status(run: RunRecord) -> Literal["completed", "cancelled", "failed"]:
    if run.status == "completed":
        return "completed"
    return "cancelled" if run.termination_reason == "aborted" else "failed"


def _current_result(link: DelegationRecord, run: RunRecord | None) -> JsonObject:
    result = link.result or {}
    if run is None or run.status not in {"completed", "terminated"}:
        return {}
    delivery_id = (run.checkpoint or {}).get("delivery_id")
    if result.get("run_id") != run.run_id or result.get("delivery_id") != delivery_id:
        return {}
    return result


def remaining_budget(usage: UsageLedgerPort, root: RunRecord) -> RunBudget | None:
    budget = root.budget
    if not budget or budget == RunBudget():
        return None
    measured = usage.tree_consumption(
        root.run_id, tokens=bool(budget.max_input_tokens or budget.max_output_tokens)
    )
    if not measured.usage_known:
        raise ConflictError("usage_unavailable")
    return budget.remaining(
        rounds=measured.rounds,
        inputs=measured.input_tokens,
        outputs=measured.output_tokens,
        elapsed=(now() - root.created_at).total_seconds(),
    )


@dataclass(frozen=True, slots=True)
class AgentConfiguration:
    definitions: Callable[[], Mapping[str, AgentDefinition]]
    spawn_policy: SpawnPolicy
    permission: Callable[[SessionSnapshot, ToolDefinition], PermissionMode]
    redact_error: Callable[[str], str]


@dataclass(frozen=True, slots=True)
class SpawnOrigin:
    run_id: str
    request_id: str
    batch_id: str | None = None
    call_id: str | None = None


class Agents:
    def __init__(
        self,
        relations: DelegationStorePort,
        ledger: SessionLedgerPort,
        query: SessionQueryPort,
        usage: UsageLedgerPort,
        scheduler: SessionScheduler,
        events: EventBus,
        config: AgentConfiguration,
        resources: ResourceStorePort,
    ) -> None:
        self.relations = relations
        self.ledger = ledger
        self.query = query
        self.usage = usage
        self.scheduler = scheduler
        self.events = events
        self.config = config
        self.resources = resources

    def tree(self, root: str) -> tuple[SessionSnapshot, ...]:
        return sessions(self.query, root)

    def interactions(self, root: str) -> tuple[PendingInteraction, ...]:
        return interactions(self.query, self.relations, root)

    def authority(self, session: SessionSnapshot) -> DelegationRecord | None:
        return (
            self.relations.get_delegation(session.meta.delegation_id)
            if session.meta.delegation_id
            else None
        )

    def ceiling(
        self, session: SessionSnapshot, definition: ToolDefinition
    ) -> Literal["auto", "approval", "deny"]:
        link = self.authority(session)
        if link is None:
            return "auto"
        return link.authority.permission(definition)

    def permission(self, session: SessionSnapshot, tool: ToolDefinition) -> PermissionMode:
        return restrict_tool_permission(
            self.config.permission(session, tool), self.ceiling(session, tool)
        )

    def available(
        self, session: SessionSnapshot, tools: Mapping[str, ToolDefinition]
    ) -> Iterable[ToolDefinition]:
        link = self.authority(session)
        if link is None:
            return tools.values()
        return (
            tools[name]
            for grant in link.authority.effective_tools
            if isinstance(name := grant.get("name"), str)
            and name in tools
            and link.authority.matches(grant, tools[name])
            and grant["permission"] != "deny"
        )

    def prepare_child(self, link: DelegationRecord) -> DelegationRecord:
        child = link.child_session_id
        assert child
        try:
            session = self.query.get_session(child)
        except MissingRecordError:
            authority = link.authority
            session = self.ledger.create_session(
                SessionMeta(
                    child,
                    "subagent",
                    link.root_session_id,
                    link.parent_session_id,
                    link.delegation_id,
                    namespace=self.query.get_session(link.parent_session_id).meta.namespace,
                    workspace=authority.workspace,
                    model_route=authority.model,
                    approval_mode=authority.approval_mode,
                    interaction_mode=authority.interaction_mode,
                ),
                SessionUiMeta(link.definition["name"]),
            )
        if link.status == "requested":
            refs = link.authority.constraints.get("resource_refs")
            ids = tuple(r for r in refs if isinstance(r, str)) if isinstance(refs, list) else ()
            self.relations.share_resources(link.parent_session_id, child, ids)
            payload: JsonObject = {"text": link.task, "semantic_tag": "delegated-task"}
            if ids:
                resource_map = {ref.resource_id: ref for ref in self.resources.list(child, ids=ids)}
                payload["resource_ids"] = list(ids)
                blocks: list[Json] = [{"type": "text", "text": link.task}]
                for identity in ids:
                    ref = resource_map[identity]
                    kind = ref.media_type.partition("/")[0]
                    if kind in {"image", "video", "audio"}:
                        blocks.append(
                            {"type": kind, "resource_id": identity, "media_type": ref.media_type}
                        )
                    else:
                        blocks.append(
                            {"type": "text", "text": f"Attached resource {identity}: {ref.name}"}
                        )
                payload["content"] = blocks
            self.ledger.enqueue_input(
                child,
                QueuedInput(
                    payload,
                    input_id=link.delegation_id,
                    source="delegation",
                    created_at=session.meta.created_at,
                ),
            )
            link = self.relations.update_delegation(
                replace(link, status="running"), expected_rev=link.revision
            )
        self.scheduler.wake(child)
        self.changed(link.root_session_id)
        return link

    def spawn(
        self,
        session: SessionSnapshot,
        call: ToolCallRecord,
        catalog: Mapping[str, ToolDefinition],
    ) -> DelegationRecord:
        rid = session.state.active_run_id
        if rid is None:
            raise ConflictError("delegation requires an active parent")
        origin = SpawnOrigin(
            rid, f"{rid}/{call.batch_id}/{call.tool_call_id}", call.batch_id, call.tool_call_id
        )
        return self._spawn(session, origin, call.arguments, catalog)

    def spawn_host(
        self,
        parent: str,
        run_id: str,
        request_id: str,
        args: JsonObject,
        catalog: Mapping[str, ToolDefinition],
    ) -> DelegationRecord:
        if not request_id.strip() or len(request_id) > 256:
            raise ValueError("request_id must contain between 1 and 256 characters")
        return self._spawn(
            self.query.get_session(parent), SpawnOrigin(run_id, "host/" + request_id), args, catalog
        )

    def _spawn(
        self,
        session: SessionSnapshot,
        origin: SpawnOrigin,
        args: JsonObject,
        catalog: Mapping[str, ToolDefinition],
    ) -> DelegationRecord:
        policy = self.config.spawn_policy
        allowed_fields = {"agent_id", "task", "execution_mode", "resource_refs", "description"}
        if origin.batch_id is None:
            allowed_fields.add("nickname")
        if args.keys() - allowed_fields:
            raise ValueError("unsupported delegation argument")
        agent_id, task = args.get("agent_id"), args.get("task")
        if not isinstance(agent_id, str) or not isinstance(task, str) or not task.strip():
            raise ValueError("a known agent and a task are required")
        mode = args.get("execution_mode", policy.default_execution_mode)
        if mode not in ("sync", "async"):
            raise ValueError("execution_mode must be sync or async")
        run_id = origin.run_id
        if session.meta.kind != "primary":
            raise ConflictError("only primary sessions can delegate")
        root = session.meta.root_session_id
        key = origin.request_id
        if prior := self.relations.find_by_idempotency(root, key):
            if (
                prior.parent_session_id != session.meta.session_id
                or prior.parent_run_id != run_id
                or prior.task != task
                or prior.authority.constraints.get("description") != args.get("description")
                or prior.authority.constraints.get("nickname") != args.get("nickname")
                or prior.definition["agent_id"] != agent_id
                or prior.execution_mode != mode
                or prior.authority.constraints.get("resource_refs", [])
                != args.get("resource_refs", [])
            ):
                raise ConflictError("delegation arguments changed")
            return self.prepare_child(prior) if prior.status == "requested" else prior
        definition = self.config.definitions().get(agent_id)
        if definition is None:
            raise ValueError("a known agent and a task are required")
        route = definition.get("model") or session.meta.model_route or "default"
        if not policy.permits(agent_id, route, str(mode)):
            raise ConflictError("delegation is outside the configured spawn policy")
        refs = args.get("resource_refs", [])
        if (
            not isinstance(refs, list)
            or len(refs) > MAX_DELEGATION_RESOURCES
            or not all(isinstance(r, str) for r in refs)
        ):
            raise ValueError("invalid resource references")
        ids = tuple(cast(list[str], refs))
        if ids and set(ids) - {
            r.resource_id for r in self.resources.list(session.meta.session_id, ids=ids)
        }:
            raise ValueError("the parent session does not own the requested resources")
        selected = definition.get("tool_selection", {})
        allowed = selected.get("names") if selected.get("mode") == "selected" else None
        if isinstance(allowed, list) and any(
            name not in catalog for name in allowed if isinstance(name, str)
        ):
            raise ConflictError("selected agent tools are unavailable")
        grants: tuple[JsonObject, ...] = tuple(
            DelegatedAuthority.tool_identity(d) | {"permission": grant}
            for d in catalog.values()
            if d.name not in AGENT_CONTROL_TOOL_NAMES
            and (allowed is None or isinstance(allowed, list) and d.name in allowed)
            and policy.allows_tool(d)
            and (grant := self.permission(session, d)) != "deny"
        )
        parent = self.query.get_run(session.meta.session_id, run_id)
        budget = (
            RunBudget(**cast(dict[str, int], definition["default_budget"]))
            if definition.get("default_budget")
            else parent.budget
        )
        remaining = remaining_budget(self.usage, parent)
        if remaining:
            budget = (budget or RunBudget()).constrained_by(remaining)
        authority = DelegatedAuthority(
            session.meta.workspace,
            definition.get("model") or session.meta.model_route,
            session.meta.approval_mode,
            "unattended" if origin.batch_id is None else session.meta.interaction_mode,
            grants,
            {
                "resource_refs": refs,
                "description": args.get("description"),
                "nickname": args.get("nickname"),
            },
        )
        link = self.relations.create_delegation(
            DelegationRecord(
                root,
                session.meta.session_id,
                run_id,
                key,
                task,
                definition,
                execution_mode="async" if mode == "async" else "sync",
                budget=budget,
                child_session_id=new_id("ses"),
                authority=authority,
                parent_batch_id=origin.batch_id,
                parent_tool_call_id=origin.call_id,
            )
        )
        return self.prepare_child(link)

    def changed(self, root: str) -> None:
        with self.events.session(root) as activity:
            activity.publish("agents", {})

    def handle(self, link: DelegationRecord) -> JsonObject:
        return self._handle(link, self._latest_run(link))

    def _latest_run(self, link: DelegationRecord) -> RunRecord | None:
        return self.query.get_run(link.child_session_id) if link.child_session_id else None

    @staticmethod
    def _handle(link: DelegationRecord, run: RunRecord | None) -> JsonObject:
        rid = (link.result or {}).get("run_id")
        status: str = link.status
        # The child's latest run can be ahead of the parent's delivery record.
        if run:
            rid = run.run_id
            status = run.status
            if run.status == "suspended":
                status = {
                    "approval": "waiting_approval",
                    "user_input": "waiting_user",
                    "child_wait": "waiting_child",
                }.get(str(run.suspend_reason), "paused")
            elif run.status == "terminated":
                status = terminal_status(run)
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
        }

    def result_error(self, run: RunRecord) -> str | None:
        return self.config.redact_error(run.error)[:4000] if run.error else None

    def read(self, link: DelegationRecord) -> JsonObject:
        run = self._latest_run(link)
        terminal = run if run and run.status in {"completed", "terminated"} else None
        result = _current_result(link, run)
        mid = cast(str | None, result.get("result_message_id"))
        if terminal and not result:
            mid = self.query.run_result(terminal.session_id, terminal.run_id).message_id
        return {
            "handle": self._handle(link, run),
            "result_message_id": mid,
            "error": self.result_error(terminal) if terminal else None,
            "terminal_status": terminal.termination_reason or terminal.status if terminal else None,
            "final_text": message_text(self.query, terminal.session_id, mid) if terminal else "",
        }

    def navigation(
        self, parent: str, run_id: str, call_id: str, batch_id: str | None
    ) -> JsonObject | None:
        root = self.query.get_session(parent).meta.root_session_id
        matches = [
            link
            for link in self.relations.list_delegations(root)
            if link.parent_session_id == parent
            and link.parent_run_id == run_id
            and link.parent_tool_call_id == call_id
            and (batch_id is None or link.parent_batch_id == batch_id)
        ]
        if len(matches) > 1:
            raise PersistenceError("The tool call belongs to multiple delegation batches")
        if not matches or not matches[0].child_session_id:
            return None
        link = matches[0]
        return self._node(link, self.interactions(root))

    def _node(self, link: DelegationRecord, pending: tuple[PendingInteraction, ...]) -> JsonObject:
        run = self._latest_run(link)
        result = _current_result(link, run)
        return self._handle(link, run) | {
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
                        i.call.started_at or self.query.get_run(i.session_id, i.run_id).updated_at
                    ).isoformat(),
                }
                for i in pending
                if i.delegation_id == link.delegation_id
            ],
        }

    def tree_snapshot(self, root: str) -> JsonObject:
        if self.query.get_session(root).meta.kind != "primary":
            raise ValueError("agent tree requires a primary session")
        pending = self.interactions(root)
        nodes: list[Json] = []
        active = waiting = terminal = revision = 0
        for link in self.relations.list_delegations(root):
            node = self._node(link, pending)
            status = str(node["status"])
            if status in {"completed", "aborted", "failed"}:
                terminal += 1
            elif status.startswith("waiting"):
                waiting += 1
            else:
                active += 1
            revision += 1 + link.revision
            nodes.append(node)
        usage = self.usage.query_session_tree_usage(root)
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

    def owned(self, parent: str, handle: str) -> DelegationRecord:
        link = self.relations.get_delegation(handle)
        if link.parent_session_id != parent:
            raise ConflictError("the delegation belongs to another parent")
        return link

    def close(self, parent: str, handle: str) -> DelegationRecord:
        link = self.owned(parent, handle)
        if link.closed:
            return link
        if (
            not link.child_session_id
            or link.status in {"requested", "running"}
            or self.query.get_session(link.child_session_id).state.active_run_id
            or self.query.list_queued_inputs(link.child_session_id)
        ):
            raise ConflictError("active child must be interrupted before close")
        link = self.relations.update_delegation(
            replace(link, closed=True), expected_rev=link.revision
        )
        self.changed(link.root_session_id)
        return link

    def send(self, parent: str, handle: str, text: str, *, steer: bool, input_id: str) -> None:
        link = self.owned(parent, handle)
        if link.child_session_id is None or link.closed:
            raise ConflictError("child is unavailable")
        child = self.query.get_session(link.child_session_id)
        self.ledger.enqueue_input(
            child.meta.session_id,
            QueuedInput(
                {"text": text},
                input_id=input_id,
                source="delegation",
                mode="steer" if steer else "follow_up",
                created_at=child.meta.created_at,
            ),
        )
        if child.state.active_run_id is None:
            self.scheduler.wake(child.meta.session_id)

    def interrupt(self, parent: str, handle: str, reason: str | None = None) -> RunRecord | None:
        """Return a child stopped inline. An executing child settles on cancellation."""
        link = self.owned(parent, handle)
        if not link.child_session_id:
            return None
        child = self.query.get_session(link.child_session_id)
        if rid := child.state.active_run_id:
            self.events.abort(child.meta.session_id, rid)
            run = self.query.get_run(child.meta.session_id, rid)
            if run.status in {"completed", "terminated"}:
                return run
            try:
                if run.status == "suspended":
                    self.ledger.finish_run(
                        child.meta.session_id,
                        replace(
                            run.transition("terminated", termination_reason="aborted"),
                            abort_requested=True,
                            error=reason,
                        ),
                    )
                else:
                    self.ledger.commit_turn_step(
                        child.meta.session_id,
                        replace(run, abort_requested=True, error=reason),
                        messages=(),
                    )
                if run.status == "suspended":
                    with self.events.session(child.meta.session_id) as channel:
                        channel.set_state(
                            {
                                "active_run_id": None,
                                "status": "idle",
                                "tools": [],
                                "reason": None,
                                "last_message_id": self.query.get_session(
                                    child.meta.session_id
                                ).state.last_message_id,
                            }
                        )
                    return self.query.get_run(child.meta.session_id, rid)
            except ConflictError:
                latest = self.query.get_run(child.meta.session_id, rid)
                if latest.status not in {"completed", "terminated"}:
                    raise
                return latest
        else:
            stopped = None
            for item in self.query.list_queued_inputs(child.meta.session_id):
                if item.input_id == link.delegation_id and link.status == "running":
                    run = self.ledger.start_run(
                        child.meta.session_id,
                        RunRecord(
                            child.meta.session_id,
                            child.state.history_epoch,
                            run_id=item.input_id,
                            origin="delegation",
                        ),
                        messages=(input_message(item),),
                        consumed_input_ids=(item.input_id,),
                    )
                    self.ledger.finish_run(
                        child.meta.session_id,
                        replace(
                            run.transition("terminated", termination_reason="aborted"),
                            abort_requested=True,
                            error=reason,
                        ),
                    )
                    stopped = self.query.get_run(child.meta.session_id, run.run_id)
                else:
                    self.ledger.cancel_queued_input(child.meta.session_id, item.input_id)
            return stopped
        return None

    def root_limit(
        self, session: SessionSnapshot, run: RunRecord, model: bool = True
    ) -> str | None:
        link = self.authority(session)
        root = self.query.get_run(link.parent_session_id, link.parent_run_id) if link else run
        if not model:
            if (
                root.budget
                and root.budget.max_elapsed_seconds
                and (now() - root.created_at).total_seconds() >= root.budget.max_elapsed_seconds
            ):
                return "elapsed_time"
            return None
        try:
            remaining_budget(self.usage, root)
        except ConflictError as exc:
            return str(exc)
        return None
