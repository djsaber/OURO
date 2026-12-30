"""Delegated session ownership, frozen authority and root-scoped queries."""

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from typing import cast

from ouro.app.events import EventBus
from ouro.app.execution.engine import SessionScheduler
from ouro.app.sessions.inputs import input_message
from ouro.kernel.delegation import (
    MAX_DELEGATION_RESOURCES,
    AgentDefinition,
    DelegatedAuthority,
    DelegationRecord,
    SpawnPolicy,
)
from ouro.kernel.errors import ConflictError, MissingRecordError
from ouro.kernel.host_tools import AGENT_CONTROL_TOOL_NAMES
from ouro.kernel.permissions import AuthorizationRequirement, restrict_requirement
from ouro.kernel.ports.storage import (
    DelegationStorePort,
    ResourceStorePort,
    SessionLedgerPort,
    SessionQueryPort,
    UsageLedgerPort,
)
from ouro.kernel.run import RunBudget, RunRecord
from ouro.kernel.session import (
    ApprovalMode,
    QueuedInput,
    SessionMeta,
    SessionSnapshot,
    SessionUiMeta,
)
from ouro.kernel.tool import ToolCallRecord, ToolDefinition
from ouro.kernel.values import Json, JsonObject, new_id, now

from .tree import (
    PendingInteraction,
    delegation_handle,
    interactions,
    latest_run,
    navigation_node,
    read_delegation,
    sessions,
    terminal_status,
    tree_snapshot,
)

__all__ = ["AgentConfiguration", "Agents", "remaining_budget", "terminal_status"]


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
    profiles: Callable[[], tuple[Mapping[str, AgentDefinition], SpawnPolicy]]
    requirement: Callable[[SessionSnapshot, ToolDefinition], AuthorizationRequirement]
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
    ) -> AuthorizationRequirement:
        link = self.authority(session)
        if link is None:
            return "allow"
        return link.authority.requirement(definition)

    def requirement(
        self, session: SessionSnapshot, tool: ToolDefinition
    ) -> AuthorizationRequirement:
        return restrict_requirement(
            self.config.requirement(session, tool), self.ceiling(session, tool)
        )

    def available(
        self, session: SessionSnapshot, tools: Mapping[str, ToolDefinition]
    ) -> Iterable[ToolDefinition]:
        link = self.authority(session)
        if link is None:
            if session.can_delegate:
                return tools.values()
            return (tool for name, tool in tools.items() if name not in AGENT_CONTROL_TOOL_NAMES)
        return (
            tools[name]
            for grant in link.authority.effective_tools
            if isinstance(name := grant.get("name"), str)
            and name in tools
            and link.authority.matches(grant, tools[name])
            and grant.get("requirement") != "deny"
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
                    unattended=authority.unattended,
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
        allowed_fields = {"agent_id", "task", "execution_mode", "resource_refs", "description"}
        if origin.batch_id is None:
            allowed_fields.add("nickname")
        if args.keys() - allowed_fields:
            raise ValueError("unsupported delegation argument")
        agent_id, task = args.get("agent_id"), args.get("task")
        if not isinstance(agent_id, str) or not isinstance(task, str) or not task.strip():
            raise ValueError("a known agent and a task are required")
        if "execution_mode" in args and args["execution_mode"] not in ("sync", "async"):
            raise ValueError("execution_mode must be sync or async")
        run_id = origin.run_id
        session.require_delegation_parent()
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
                or prior.execution_mode != args.get("execution_mode", prior.execution_mode)
                or prior.authority.constraints.get("resource_refs", [])
                != args.get("resource_refs", [])
            ):
                raise ConflictError("delegation arguments changed")
            return self.prepare_child(prior) if prior.status == "requested" else prior
        definitions, policy = self.config.profiles()
        mode = args.get("execution_mode", policy.default_execution_mode)
        definition = definitions.get(agent_id)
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
        raw_approval = definition.get("approval_mode")
        if raw_approval is not None and raw_approval not in {"ask", "review", "full_auto"}:
            raise ValueError(f"invalid agent approval_mode: {raw_approval!r}")
        child_approval_mode: ApprovalMode = (
            cast(ApprovalMode, raw_approval)
            if raw_approval is not None
            else session.meta.approval_mode
        )
        raw_unattended = definition.get("unattended")
        if raw_unattended is not None and type(raw_unattended) is not bool:
            raise ValueError("agent unattended must be a boolean or None")
        child_unattended: bool = (
            raw_unattended if raw_unattended is not None else session.meta.unattended
        )
        child_policy_view = replace(
            session,
            meta=replace(
                session.meta,
                approval_mode=child_approval_mode,
                unattended=child_unattended,
            ),
        )
        grants: tuple[JsonObject, ...] = tuple(
            DelegatedAuthority.tool_identity(d) | {"requirement": grant}
            for d in catalog.values()
            if d.name not in AGENT_CONTROL_TOOL_NAMES
            and (allowed is None or isinstance(allowed, list) and d.name in allowed)
            and policy.allows_tool(d)
            and (grant := self.config.requirement(child_policy_view, d)) != "deny"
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
            child_approval_mode,
            child_unattended,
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
        return delegation_handle(link, latest_run(self.query, link))

    def result_error(self, run: RunRecord) -> str | None:
        return self.config.redact_error(run.error)[:4000] if run.error else None

    def read(self, link: DelegationRecord) -> JsonObject:
        return read_delegation(self.query, link, self.result_error)

    def navigation(
        self, parent: str, run_id: str, call_id: str, batch_id: str | None
    ) -> JsonObject | None:
        return navigation_node(self.query, self.relations, parent, run_id, call_id, batch_id)

    def tree_snapshot(self, root: str) -> JsonObject:
        return tree_snapshot(self.query, self.relations, self.usage, root)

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
