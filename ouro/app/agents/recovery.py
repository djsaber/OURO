"""Reconcile child runs and deliver each result to its owning parent."""

import logging
from collections.abc import Callable
from dataclasses import asdict, replace
from typing import cast

from ouro.app.execution.engine import RunEngine
from ouro.kernel.delegation import DelegationRecord
from ouro.kernel.errors import ConflictError, MissingRecordError, PersistenceError
from ouro.kernel.ports.storage import message_text
from ouro.kernel.run import RunRecord
from ouro.kernel.session import QueuedInput
from ouro.kernel.values import JsonObject

from .delegation import Agents


class Recovery:
    def __init__(self, agents: Agents, runs: RunEngine, redact_error: Callable[[str], str]) -> None:
        self.redact_error = redact_error
        self.agents = agents
        self.runs = runs

    def _load(self, identity: str, root: str | None) -> DelegationRecord | None:
        try:
            return self.agents.relations.get_delegation(identity)
        except PersistenceError:
            if root is not None:
                raise
            logging.getLogger(__name__).exception("Could not recover delegation %s", identity)
            return None

    async def reconcile(self, root: str | None) -> list[RunRecord]:
        parents: list[RunRecord] = []
        for identity in self.agents.relations.pending_delegations(root):
            link = self._load(identity, root)
            if link is None:
                continue
            if link.status == "requested":
                link = self.agents.prepare_child(link)
            if link.child_session_id is None:
                continue
            try:
                run = self.agents.query.get_run(link.child_session_id, link.delegation_id)
            except MissingRecordError:
                continue
            if run.status not in {"completed", "terminated"}:
                continue
            if link.status == "running":
                result = self._collect(link, run)
                link = self.agents.relations.update_delegation(
                    replace(
                        link,
                        result=result,
                        status="completed"
                        if run.status == "completed"
                        else "cancelled"
                        if run.termination_reason == "aborted"
                        else "failed",
                    ),
                    expected_rev=link.revision,
                )
            if link.result and link.result.get("delivered") is not True:
                if link.execution_mode == "async":
                    self._deliver(link, run, link.result)
                elif link.parent_batch_id is not None:
                    resumed = await self._resume(link)
                    if resumed is None:
                        continue
                    parents.append(resumed)
                latest = self.agents.relations.get_delegation(link.delegation_id)
                if latest.result and latest.result.get("delivered"):
                    continue
                self.agents.relations.update_delegation(
                    replace(latest, result=link.result | {"delivered": True}),
                    expected_rev=latest.revision,
                )

        for handle, followup in self.agents.relations.undelivered_followups(root):
            link = self._load(handle, root)
            if link is None:
                continue
            result = self._collect(link, followup)
            if not link.result or link.result.get("run_id") != followup.run_id:
                self.agents.relations.update_delegation(
                    replace(link, result=result | {"delivered": True}), expected_rev=link.revision
                )
            self._deliver(link, followup, result)
        return parents

    def _collect(self, link: DelegationRecord, run: RunRecord) -> JsonObject:
        outcome = self.agents.query.run_result(run.session_id, run.run_id)
        self.agents.relations.share_resources(
            run.session_id, link.parent_session_id, outcome.resource_ids
        )
        return {
            "usage": asdict(self.agents.usage.query_run_usage(run.run_id)),
            "result_ready_at": run.updated_at.isoformat(),
            "run_id": run.run_id,
            "result_message_id": outcome.message_id,
            "resource_refs": list(outcome.resource_ids),
            "error": self.redact_error(run.error)[:4000] if run.error else None,
        }

    def _deliver(self, link: DelegationRecord, run: RunRecord, result: JsonObject) -> None:
        attributes = {
            "agent_id": link.definition["agent_id"],
            "agent_name": link.definition["name"],
            "delegation_id": link.delegation_id,
            "status": "completed"
            if run.status == "completed"
            else "aborted"
            if run.termination_reason == "aborted"
            else "failed",
        }
        refs = cast(list[str], result["resource_refs"])
        if refs:
            attributes["resource_refs"] = " ".join(refs)
        if isinstance(error := result["error"], str):
            attributes["error"] = error
        entry = QueuedInput(
            {
                "text": message_text(
                    self.agents.query, run.session_id, cast(str | None, result["result_message_id"])
                ),
                "semantic_tag": "subagent-result",
                "semantic_attributes": {**attributes},
                "resource_ids": list(refs),
                "delegation_id": link.delegation_id,
            },
            source="delegation",
            mode="steer",
            input_id="delivery/" + run.run_id,
            created_at=run.updated_at,
        )
        self.agents.ledger.enqueue_input(link.parent_session_id, entry)
        self.runs.scheduler.wake(link.parent_session_id)

    async def _resume(self, link: DelegationRecord) -> RunRecord | None:
        parent = self.agents.query.get_run(link.parent_session_id, link.parent_run_id)
        if parent.status in {"completed", "terminated"}:
            return parent
        batch = self.agents.query.get_active_tool_batch(link.parent_session_id, link.parent_run_id)
        if batch is None:
            return None
        for call in batch.calls:
            if (
                call.batch_id == link.parent_batch_id
                and call.tool_call_id == link.parent_tool_call_id
                and call.status == "waiting_child"
                and (call.interaction or {}).get("delegation_id") == link.delegation_id
            ):
                try:
                    return await self.runs.resume(
                        link.parent_session_id,
                        link.parent_run_id,
                        answers={call.tool_call_id: {"delegation_id": link.delegation_id}},
                        expected_call=call,
                    )
                except ConflictError:
                    current = self.agents.query.get_active_tool_batch(
                        link.parent_session_id, link.parent_run_id
                    )
                    if current and any(c == call for c in current.calls):
                        raise
                return self.agents.query.get_run(link.parent_session_id, link.parent_run_id)
        return None

    async def wait(self, handle: str) -> DelegationRecord:
        link = self.agents.relations.get_delegation(handle)
        child = link.child_session_id
        if child:
            with self.agents.events.subscribe(child, {}, include_deltas=False) as updates:
                while True:
                    state = self.agents.query.get_session(child).state
                    if state.status == "suspended" or (
                        state.active_run_id is None
                        and not self.agents.query.list_queued_inputs(child)
                    ):
                        break
                    await updates.get()
        await self.reconcile(link.root_session_id)
        return self.agents.relations.get_delegation(handle)

    async def recover(self) -> None:
        await self.reconcile(None)
