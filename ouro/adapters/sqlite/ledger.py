import json
import sqlite3
from contextlib import ExitStack
from dataclasses import asdict, replace

from ouro.kernel.context import CompactionRecord, ModelRequestHeader, RequestSettlement
from ouro.kernel.errors import ConflictError
from ouro.kernel.message import MessageMeta, MessageRecord, ResourceCapture, is_user_input
from ouro.kernel.program import abandoned_parent
from ouro.kernel.run import RunRecord, require_run_transition
from ouro.kernel.session import (
    HistoryEdit,
    InputDisposition,
    InputReceipt,
    ModeMutation,
    QueuedInput,
    SessionFork,
    SessionMeta,
    SessionMetaPatch,
    SessionModeState,
    SessionSnapshot,
    SessionToolGrant,
    SessionUiMeta,
    SessionUiMetaPatch,
    TrashedTree,
    TruncationResult,
    normalize_session_title,
)
from ouro.kernel.submission import Submission, close_requests, tool_receipt
from ouro.kernel.tool import ToolCallRecord, ToolOutcomeRecord, diagnostic
from ouro.kernel.values import new_id, now

from . import history, records, trash
from .database import Database, encode, required, stamp
from .fork import copy_history
from .resources import CapturedMedia, input_transaction, resource_transaction
from .tools import active_batch, discard_progress, load_call, load_calls, record_outcome, save_calls
from .usage import insert_usage


def enqueue(
    db: sqlite3.Connection,
    sid: str,
    item: QueuedInput,
    key: str | None = None,
    *,
    first: bool = False,
) -> InputReceipt:
    old = db.execute("SELECT * FROM queued_inputs WHERE input_id=?", (item.input_id,)).fetchone()
    if old:
        stored = records.queued(old)
        if (
            old["session_id"] != sid
            or stored != replace(item, created_at=stored.created_at)
            or old["coalesce_key"] != key
        ):
            raise ConflictError("input identity already used")
        return InputReceipt(item.input_id, old["status"], old["consumed_by_run_id"])
    s = records.session_row(db, sid)
    if item.history_epoch is not None and s["history_epoch"] != item.history_epoch:
        raise ConflictError("input belongs to a previous history epoch")
    refs = item.payload.get("resource_ids") or []
    if refs:
        missing = db.execute(
            "SELECT value FROM json_each(?) WHERE NOT EXISTS (SELECT 1 "
            "FROM session_resources WHERE session_id=? AND resource_id=value) LIMIT 1",
            (encode(refs), sid),
        ).fetchone()
        if missing is not None:
            raise ConflictError(f"resource does not belong to this session: {missing[0]}")
    seq = db.execute(
        "SELECT COALESCE(MAX(seq),0)+1 FROM queued_inputs WHERE session_id=?", (sid,)
    ).fetchone()[0]
    if key is not None:
        pending = db.execute(
            "SELECT input_id,seq FROM queued_inputs WHERE session_id=? "
            "AND source=? AND owner_activation_id IS ? AND coalesce_key=? AND status='pending'",
            (sid, item.source, item.owner_activation_id, key),
        ).fetchone()
        if pending:
            db.execute(
                "UPDATE queued_inputs SET seq=?,status='cancelled' WHERE input_id=?",
                (seq, pending["input_id"]),
            )
            seq = pending["seq"]
    if first:
        seq = db.execute(
            "SELECT COALESCE(MIN(seq),1)-1 FROM queued_inputs WHERE session_id=?", (sid,)
        ).fetchone()[0]
    if s["archived"]:
        db.execute("UPDATE sessions SET archived=0 WHERE session_id=?", (sid,))
    if s["queue_paused"] and item.source == "user":
        db.execute("UPDATE sessions SET queue_paused=0 WHERE session_id=?", (sid,))
    db.execute(
        "INSERT INTO queued_inputs VALUES (?,?,?,?,?,?,?,?,'pending',?,NULL,?)",
        (
            item.input_id,
            sid,
            seq,
            item.source,
            item.mode,
            item.owner_activation_id,
            item.history_epoch,
            key,
            encode(item.payload),
            stamp(item.created_at),
        ),
    )
    return InputReceipt(item.input_id, "pending")


def _abandon(db: sqlite3.Connection, sid: str, run: RunRecord) -> RunRecord:
    pending = history.pending_exchanges(db, sid, run_id=run.run_id)
    facts = run.checkpoint
    if pending and facts.program is not None:
        (request,) = pending.values()
        plan = Submission.restore(facts, request)
        parent = abandoned_parent(
            plan, facts, active_batch(db, sid, run.run_id, include_outcomes=False)
        )
        run = discard_progress(db, run)
        save_calls(db, sid, run.run_id, (parent,), (), complete_batch_id=parent.batch_id)
        receipt = tool_receipt(parent, diagnostic(parent), plan.turn_id)
        history.append_step(db, sid, run.run_id, (receipt,), ())
        return run
    if pending:
        messages = close_requests(
            pending,
            load_calls(db, sid, run.run_id),
            hook_interrupted=bool(facts.settling_batch_id),
        )
        history.append_step(db, sid, run.run_id, messages, ())
    return discard_progress(db, run)


def _advance(db: sqlite3.Connection, sid: str, run: RunRecord, *, finish: bool = False) -> None:
    # Ownership and transition checks never need the old checkpoint payload.
    epoch, active, previous, reason = required(
        db.execute(
            "SELECT s.history_epoch,s.active_run_id,r.status,r.suspend_reason "
            "FROM sessions s LEFT JOIN runs r ON r.session_id=s.session_id "
            "AND r.run_id=s.active_run_id WHERE s.session_id=?",
            (sid,),
        ).fetchone(),
        sid,
    )
    if (sid, epoch, active) != (run.session_id, run.history_epoch, run.run_id):
        raise ConflictError("run does not own current session history")
    if finish != (run.status in {"terminated", "completed"}) or run.status == "queued":
        raise ConflictError("run state does not match commit")
    if previous != run.status:
        require_run_transition(previous, run.status)
    elif previous == "suspended" and run.suspend_reason != reason:
        raise ConflictError("resume the run before changing its wait reason")
    if finish and run.termination_reason == "aborted":
        run = _abandon(db, sid, run)
    at = stamp(now())
    db.execute(
        "UPDATE runs SET status=?,suspend_reason=?,termination_reason=?,"
        "abort_requested=MAX(abort_requested,?), "
        "checkpoint_json=?,error=?,updated_at=? WHERE run_id=?",
        (
            run.status,
            run.suspend_reason,
            run.termination_reason,
            run.abort_requested,
            encode(asdict(run.checkpoint)),
            run.error,
            at,
            run.run_id,
        ),
    )
    status = ("failed" if run.termination_reason == "failed" else "idle") if finish else run.status
    db.execute(
        "UPDATE sessions SET status=?,active_run_id=?,updated_at=?,last_activity_at=? "
        "WHERE session_id=?",
        (status, None if finish else run.run_id, at, at, sid),
    )


class SessionLedger:
    def __init__(self, database: Database) -> None:
        self.db = database

    def create_session(
        self,
        meta: SessionMeta,
        ui: SessionUiMeta,
        initial_input: QueuedInput | None = None,
        *,
        fork: SessionFork | None = None,
    ) -> SessionSnapshot:
        at = stamp(meta.created_at)
        with resource_transaction(self.db) as (db, rollback):
            if fork:
                source = records.snapshot(db, fork.source_id)
                if fork.kind == "side" and source.side_owner:
                    fork = SessionFork(source.side_owner, None, "side")
                    source = records.snapshot(db, fork.source_id)
                original, display = source.meta, source.ui
                meta = replace(
                    meta,
                    namespace=original.namespace,
                    workspace=original.workspace,
                    model_route=original.model_route,
                    reasoning=original.reasoning,
                    approval_mode=original.approval_mode,
                    unattended=original.unattended,
                )
                ui = replace(
                    ui,
                    title=display.title if fork.kind == "branch" else ui.title,
                    title_source=display.title_source if fork.kind == "branch" else ui.title_source,
                    tags=display.tags,
                )
            if meta.kind == "subagent":
                link = db.execute(
                    "SELECT child_session_id FROM delegations WHERE delegation_id=? "
                    "AND parent_session_id=? AND root_session_id=?",
                    (meta.delegation_id, meta.parent_session_id, meta.root_session_id),
                ).fetchone()
                if link is None or link[0] not in (None, meta.session_id):
                    raise ConflictError("child does not match its delegation")
                if link[0] is None:
                    db.execute(
                        "UPDATE delegations SET child_session_id=?,revision=revision+1 "
                        "WHERE delegation_id=?",
                        (meta.session_id, meta.delegation_id),
                    )
            db.execute(
                "INSERT INTO sessions (session_id,kind,root_session_id,parent_session_id,"
                "delegation_id,"
                "workspace,model_route,reasoning_json,approval_mode,unattended,"
                "title,title_source,"
                "pinned,archived,tags_json,created_at,updated_at,last_activity_at,namespace)"
                " VALUES "
                "(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    meta.session_id,
                    meta.kind,
                    meta.root_session_id,
                    meta.parent_session_id,
                    meta.delegation_id,
                    meta.workspace,
                    meta.model_route,
                    encode(meta.reasoning),
                    meta.approval_mode,
                    meta.unattended,
                    ui.title,
                    ui.title_source,
                    ui.pinned,
                    ui.archived,
                    encode(ui.tags),
                    at,
                    at,
                    at,
                    meta.namespace,
                ),
            )
            if fork:
                copy_history(db, meta.session_id, fork, self.db.home / "resources", rollback)
            if initial_input is not None:
                refs = initial_input.payload.get("resource_ids")
                if refs:
                    selected = (
                        " WHERE session_id=? AND resource_id IN (SELECT value FROM json_each(?))"
                    )
                    params = (meta.session_id, encode(refs))
                    db.execute(
                        "INSERT INTO session_resources SELECT * FROM prepared_resources" + selected,
                        params,
                    )
                    db.execute("DELETE FROM prepared_resources" + selected, params)
                enqueue(db, meta.session_id, initial_input)
            return records.snapshot(db, meta.session_id)

    def update_metadata(
        self,
        session_id: str,
        *,
        meta: SessionMetaPatch | None = None,
        ui: SessionUiMetaPatch | None = None,
        generated_for_epoch: int | None = None,
    ) -> SessionSnapshot:
        if meta and meta.keys() - SessionMetaPatch.__annotations__.keys():
            raise ValueError("unsupported session metadata field")
        if meta and "unattended" in meta and type(meta["unattended"]) is not bool:
            raise ValueError("unattended must be a boolean")
        if (
            meta
            and "approval_mode" in meta
            and meta["approval_mode"] not in {"ask", "review", "full_auto"}
        ):
            raise ValueError("invalid approval_mode")
        if ui and ui.keys() - SessionUiMetaPatch.__annotations__.keys():
            raise ValueError("unsupported UI metadata field")
        values = dict(meta or {}) | dict(ui or {})
        if ui and "title" in ui:
            values["title"] = normalize_session_title(ui["title"])
        for name in ("reasoning", "tags"):
            if name in values:
                values[name + "_json"] = encode(values.pop(name))
        with self.db.transaction(write=True) as db:
            if meta and ("approval_mode" in meta or "unattended" in meta):
                current = records.session_row(db, session_id)
                if current["kind"] == "subagent":
                    raise ConflictError(
                        "subagent approval_mode and unattended are fixed at creation and "
                        "cannot be changed"
                    )
            if meta and "workspace" in meta:
                if records.session_row(db, session_id)["workspace"] != meta["workspace"]:
                    db.execute("DELETE FROM session_tool_grants WHERE session_id=?", (session_id,))
            if values:
                values["updated_at"] = stamp(now())
                assignments = ",".join(f"{key}=?" for key in values)
                where = "session_id=?"
                args: tuple[object, ...] = (*values.values(), session_id)
                if generated_for_epoch is not None:
                    where += (
                        " AND history_epoch=? AND title_source!='user' AND active_run_id IS NULL"
                    )
                    args += (generated_for_epoch,)
                db.execute(f"UPDATE sessions SET {assignments} WHERE {where}", args)
            return records.snapshot(db, session_id)

    def revoke_tool_grant(self, session_id: str, identity: str) -> bool:
        with self.db.transaction(write=True, durable=True) as db:
            deleted = db.execute(
                "DELETE FROM session_tool_grants WHERE session_id=? AND identity=?",
                (session_id, identity),
            )
            return deleted.rowcount == 1

    def trash_tree(
        self, session_id: str, confirmed: tuple[str, ...], *, from_catalog: bool = False
    ) -> TrashedTree:
        return trash.publish(self.db, session_id, confirmed, from_catalog=from_catalog)

    def enqueue_input(
        self,
        session_id: str,
        item: QueuedInput,
        *,
        coalesce_key: str | None = None,
        edit: HistoryEdit | None = None,
    ) -> InputReceipt:
        with self.db.transaction(write=True) as db:
            if (
                edit
                and not db.execute(
                    "SELECT 1 FROM queued_inputs WHERE input_id=?", (item.input_id,)
                ).fetchone()
            ):
                source = records.session_row(db, session_id)
                count = db.execute(
                    "SELECT count(*) FROM messages WHERE session_id=?", (session_id,)
                ).fetchone()[0]
                target = db.execute(
                    "SELECT role,input_id,meta_json FROM messages "
                    "WHERE session_id=? AND message_id=?",
                    (session_id, edit.message_id),
                ).fetchone()
                if (source["history_epoch"], count) != (edit.history_epoch, edit.message_count):
                    raise ConflictError("the conversation changed before the edit was submitted")
                if not target or not is_user_input(
                    target["role"],
                    target["input_id"],
                    MessageMeta(**json.loads(target["meta_json"] or "{}")),
                ):
                    raise ConflictError("the selected message is not a user input")
                history.truncate(db, session_id, edit.message_id, source["last_message_id"])
            return enqueue(db, session_id, item, coalesce_key, first=edit is not None)

    def cancel_queued_input(self, session_id: str, input_id: str) -> bool:
        with self.db.transaction(write=True) as db:
            return (
                db.execute(
                    "UPDATE queued_inputs SET status='cancelled' WHERE session_id=? AND "
                    "input_id=? AND status='pending'",
                    (session_id, input_id),
                ).rowcount
                == 1
            )

    def start_run(
        self,
        session_id: str,
        run: RunRecord,
        *,
        consumed_input_ids: tuple[str, ...],
        messages: tuple[MessageRecord, ...],
        captures: tuple[ResourceCapture, ...] = (),
        queued: bool = False,
        resume_if_pending: bool = False,
    ) -> RunRecord:
        with input_transaction(self.db, session_id, captures) as db:
            s = records.session_row(db, session_id)
            if (
                s["active_run_id"] is not None
                or run.session_id != session_id
                or run.history_epoch != s["history_epoch"]
                or run.status not in {"queued", "running", "terminated"}
            ):
                raise ConflictError("cannot start run on current session")
            latest = records.latest_agent_run(db, session_id) if run.kind == "agent" else None
            previous = (
                records.run_record(latest)
                if latest
                and latest["status"] == "terminated"
                and latest["history_epoch"] == run.history_epoch
                else None
            )
            if previous and run.status != "terminated":
                if consumed_input_ids:
                    closed = _abandon(db, session_id, previous)
                    if closed != previous:
                        db.execute(
                            "UPDATE runs SET checkpoint_json=? WHERE run_id=?",
                            (encode(asdict(closed.checkpoint)), closed.run_id),
                        )
                elif (
                    resume_if_pending
                    and previous.termination_reason in {"failed", "paused"}
                    and previous.checkpoint.has_active_tools
                ) or history.pending_exchanges(db, session_id, run_id=previous.run_id):
                    if not resume_if_pending:
                        raise ConflictError("continue the unfinished tool exchange")
                    run = previous
            if run.status == "terminated":
                if messages or consumed_input_ids or queued:
                    raise ConflictError("continuing an interrupted run cannot append input")
                if previous != run:
                    raise ConflictError("interrupted run changed")
                run = run.resume_interrupted()
                # Continuing keeps the run and its budget. A result already received
                # by the parent needs a fresh, durable input ID for the next reply.
                if (
                    s["delegation_id"]
                    and db.execute(
                        "SELECT 1 FROM delegations WHERE delegation_id=? "
                        "AND json_extract(result_json,'$.run_id')=? "
                        "AND json_extract(result_json,'$.delivered')=1",
                        (s["delegation_id"], run.run_id),
                    ).fetchone()
                ):
                    run = run.with_checkpoint(run.checkpoint.with_delivery(new_id("delivery")))
                db.execute(
                    "UPDATE runs SET status='running',termination_reason=NULL,error=NULL,"
                    "checkpoint_json=?,updated_at=? WHERE run_id=?",
                    (
                        encode(asdict(run.checkpoint)),
                        stamp(run.updated_at),
                        run.run_id,
                    ),
                )
            else:
                if run.status == "queued" and not queued:
                    run = run.transition("running")
                db.execute(
                    "INSERT INTO runs (run_id,session_id,history_epoch,kind,origin,driver_id,"
                    "status,abort_requested,budget_json,checkpoint_json,created_at,updated_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        run.run_id,
                        session_id,
                        run.history_epoch,
                        run.kind,
                        run.origin,
                        run.driver_id,
                        run.status,
                        run.abort_requested,
                        records.budget_json(run.budget),
                        encode(asdict(run.checkpoint)),
                        stamp(run.created_at),
                        stamp(run.updated_at),
                    ),
                )
            if {m.input_id for m in messages if m.input_id is not None} != set(consumed_input_ids):
                raise ConflictError("consumed inputs must match the new messages")
            for input_id in consumed_input_ids:
                changed = db.execute(
                    "UPDATE queued_inputs SET status='consumed',consumed_by_run_id=? "
                    "WHERE session_id=? AND input_id=? AND status='pending' AND "
                    "(history_epoch IS NULL OR history_epoch=?)",
                    (run.run_id, session_id, input_id, run.history_epoch),
                ).rowcount
                if not changed:
                    raise ConflictError(f"input no longer pending: {input_id}")
            at = stamp(run.updated_at)
            db.execute(
                "UPDATE sessions SET queue_paused=0,active_run_id=?,status='running',updated_at=?,"
                "last_activity_at=? WHERE session_id=?",
                (run.run_id, at, at, session_id),
            )
            history.append_step(db, session_id, run.run_id, messages, ())
            return run

    def commit_turn_step(
        self,
        session_id: str,
        run: RunRecord,
        *,
        messages: tuple[MessageRecord, ...],
        captures: tuple[ResourceCapture, ...] = (),
        request_header: ModelRequestHeader | RequestSettlement | None = None,
        mode_updates: tuple[ModeMutation, ...] = (),
    ) -> None:
        with input_transaction(self.db, session_id, captures) as db:
            if run.abort_requested and not (messages or request_header or mode_updates):
                changed = db.execute(
                    "UPDATE runs SET abort_requested=1,error=COALESCE(?,error) "
                    "WHERE session_id=? AND run_id=? "
                    "AND status IN ('queued','running','suspended') AND history_epoch=?",
                    (run.error, session_id, run.run_id, run.history_epoch),
                ).rowcount
                if not changed:
                    raise ConflictError("run is no longer active")
                return
            _advance(db, session_id, run)
            if run.checkpoint.phase == "request":
                boundary = run.checkpoint.media_elided_through_seq
                if isinstance(boundary, int):
                    db.execute(
                        "UPDATE sessions SET media_elided_through_seq=? WHERE session_id=? "
                        "AND media_elided_through_seq<>?",
                        (boundary, session_id, boundary),
                    )
            for message in messages:
                if message.input_id is not None:
                    changed = db.execute(
                        "UPDATE queued_inputs SET status='consumed',consumed_by_run_id=? "
                        "WHERE input_id=? AND session_id=? AND mode='steer' AND status='pending' "
                        "AND (history_epoch IS NULL OR history_epoch=?)",
                        (run.run_id, message.input_id, session_id, run.history_epoch),
                    ).rowcount
                    if not changed:
                        raise ConflictError("steering input is no longer pending")
            history.append_step(db, session_id, run.run_id, messages, mode_updates)
            if request_header is not None:
                h = request_header
                if h.usage is not None:
                    if (h.usage.request_id, h.usage.session_id, h.usage.run_id) != (
                        h.request_id,
                        session_id,
                        run.run_id,
                    ):
                        raise ConflictError("usage belongs to a different request")
                    insert_usage(db, h.usage)
                if isinstance(h, RequestSettlement):
                    changed = db.execute(
                        "UPDATE request_snapshots SET settled_at=?,interrupted=?,response_id=? "
                        "WHERE session_id=? AND run_id=? AND request_id=? AND settled_at IS NULL",
                        (
                            stamp(h.at),
                            h.interrupted,
                            h.response_id,
                            session_id,
                            run.run_id,
                            h.request_id,
                        ),
                    ).rowcount
                    if not changed:
                        raise ConflictError("request is not awaiting settlement")
                    return
                db.execute(
                    "INSERT INTO request_snapshots(request_id,session_id,run_id,history_epoch,"
                    "model_route,context_json,created_at) VALUES (?,?,?,?,?,?,?)",
                    (
                        h.request_id,
                        session_id,
                        run.run_id,
                        run.history_epoch,
                        h.model_route,
                        encode(h.context),
                        stamp(h.created_at),
                    ),
                )
                if h.usage_bindings:
                    db.executemany(
                        "INSERT OR IGNORE INTO usage_bindings VALUES (?,?,?)",
                        ((session_id, h.request_id, key) for key in h.usage_bindings),
                    )

    def commit_tool_batch(
        self,
        session_id: str,
        run: RunRecord,
        *,
        calls: tuple[ToolCallRecord, ...],
        outcomes: tuple[ToolOutcomeRecord, ...],
        complete_batch_id: str | None = None,
        tool_grant: SessionToolGrant | None = None,
        messages: tuple[MessageRecord, ...] = (),
        mode_updates: tuple[ModeMutation, ...] = (),
    ) -> None:
        if (messages or mode_updates) and complete_batch_id is None:
            raise ConflictError("tool publication requires an expected active batch")
        durable = bool(outcomes) or any(c.started_at is not None for c in calls)
        with ExitStack() as staging:
            media = CapturedMedia(self.db, staging)
            outcomes = tuple(media.tool_outcome(run.run_id, outcome) for outcome in outcomes)
            if messages and outcomes:
                messages = media.tool_messages(messages, outcomes)
            with media.transaction(session_id, durable=durable) as db:
                if outcomes and not (calls or complete_batch_id):
                    current = db.execute(
                        "SELECT active_batch_id,status FROM runs WHERE session_id=? AND run_id=?",
                        (session_id, run.run_id),
                    ).fetchone()
                    if current and (
                        current["status"] in {"completed", "terminated"}
                        or current["active_batch_id"] != outcomes[0].batch_id
                    ):
                        for outcome in outcomes:
                            call = load_call(db, session_id, run.run_id, outcome.key)
                            if (
                                call is None
                                or not call.was_dispatched
                                or call.status not in {"aborted", "unknown_outcome", "completed"}
                            ):
                                raise ConflictError("late tool outcome has no durable start")
                            record_outcome(db, session_id, run.run_id, outcome)
                        return
                _advance(db, session_id, run)
                if tool_grant is not None:
                    row = records.session_row(db, session_id)
                    if row["kind"] != "primary" or row["workspace"] != tool_grant.workspace:
                        raise ConflictError("session cannot accept this tool approval")
                    db.execute(
                        "INSERT OR REPLACE INTO session_tool_grants VALUES (?,?,?,?)",
                        (
                            session_id,
                            tool_grant.identity,
                            encode(tool_grant.binding),
                            tool_grant.base_dir,
                        ),
                    )
                save_calls(
                    db, session_id, run.run_id, calls, outcomes, complete_batch_id=complete_batch_id
                )
                history.append_step(db, session_id, run.run_id, messages, mode_updates)

    def finish_run(
        self,
        session_id: str,
        run: RunRecord,
        *,
        messages: tuple[MessageRecord, ...] = (),
        mode_updates: tuple[ModeMutation, ...] = (),
        next_input: QueuedInput | None = None,
    ) -> None:
        with self.db.transaction(write=True) as db:
            _advance(db, session_id, run, finish=True)
            if run.status == "completed":
                batch = db.execute(
                    "SELECT active_batch_id FROM runs WHERE run_id=?", (run.run_id,)
                ).fetchone()[0]
                if batch is not None:
                    raise ConflictError("publish the tool batch before completing its run")
            history.append_step(db, session_id, run.run_id, messages, mode_updates)
            if run.status == "completed" and history.pending_exchanges(
                db, session_id, run_id=run.run_id
            ):
                raise ConflictError("cannot complete a run with an unfinished tool exchange")
            if next_input is not None:
                enqueue(db, session_id, next_input)

    def commit_compaction(self, session_id: str, compaction: CompactionRecord) -> None:
        with self.db.transaction(write=True) as db:
            history.compact(db, session_id, compaction)

    def truncate_history(
        self, session_id: str, *, before_message_id: str, expected_last_id: str
    ) -> TruncationResult:
        with self.db.transaction(write=True) as db:
            return history.truncate(db, session_id, before_message_id, expected_last_id)

    def commit_mode_change(
        self,
        session_id: str,
        mutations: tuple[ModeMutation, ...],
        *,
        expected_epoch: int,
        inputs: tuple[QueuedInput, ...] = (),
        abort_run: str | None = None,
        command_inputs: InputDisposition | None = None,
        request_abort: str | None = None,
    ) -> SessionModeState:
        with self.db.transaction(write=True) as db:
            if records.history_epoch(db, session_id) != expected_epoch:
                raise ConflictError("stale history epoch")
            if any(m.after_message_id is not None for m in mutations):
                raise ConflictError("standalone mode change has no message boundary")
            state = history.change_modes(db, session_id, mutations)
            if command_inputs:
                status = command_inputs.status
                db.execute(
                    "UPDATE queued_inputs SET status=? WHERE session_id=? "
                    "AND source='plugin' AND status IN ('pending','held') "
                    "AND json_extract(payload_json,'$.command_owner')=? "
                    "AND (? IS NULL OR json_extract(payload_json,'$.command')=?)",
                    (
                        status,
                        session_id,
                        command_inputs.owner_id,
                        command_inputs.command,
                        command_inputs.command,
                    ),
                )
            if inputs or (command_inputs and command_inputs.status == "pending"):
                db.execute("UPDATE sessions SET queue_paused=0 WHERE session_id=?", (session_id,))
            if request_abort:
                db.execute(
                    "UPDATE runs SET abort_requested=1 WHERE session_id=? AND run_id=? "
                    "AND status IN ('running','suspended')",
                    (session_id, request_abort),
                )
            if abort_run:
                run = records.get_run(db, session_id, abort_run)
                batch = active_batch(db, session_id, abort_run, include_outcomes=False)
                released = {m.release_activation for m in mutations if m.release_activation}
                if (
                    run.status != "suspended"
                    or not batch
                    or not any(
                        c.status in {"waiting_user", "waiting_approval"}
                        and (c.interaction or {}).get("owner_activation_id") in released
                        for c in batch.latest
                    )
                ):
                    raise ConflictError("wait changed during mode release")
                _advance(
                    db,
                    session_id,
                    replace(
                        run.transition("terminated", termination_reason="aborted"),
                        abort_requested=True,
                    ),
                    finish=True,
                )
            for item in inputs:
                enqueue(db, session_id, item)
            return state
