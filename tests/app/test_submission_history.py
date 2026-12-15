"""The committed prefix, continuation and abandonment of a model exchange."""

from dataclasses import replace

import pytest

from ouro.adapters.sqlite import history as sqlite_history
from ouro.kernel.errors import ConflictError
from ouro.kernel.message import pending_requests
from ouro.kernel.ports.extensions import SessionModeSpec
from ouro.kernel.session import QueuedInput, SessionFork
from ouro.kernel.tool import ToolDefinition, ToolOutcomeRecord

from .support import Runtime, Script, reply
from .test_tool_submissions import receipts, request


class ChangeMode(Runtime):
    async def invoke(self, session, call, *, answer):
        self.invocations.append((call.tool_name, bool(session.modes.modes)))
        change = {"owner_id": "owner", "edits": [{"mode_id": "m", "state": {"ok": True}}]}
        return ToolOutcomeRecord(
            *call.key, {"content": "ok"}, control=change if call.tool_name == "A" else None
        )


def configure(h):
    h.host.tools = {n: ToolDefinition(n, n) for n in "ABC"}
    h.host.modes["m"] = SessionModeSpec("m", "owner", branch_policy="copy")


async def pause_between_groups(h, *, earlier=False):
    configure(h)
    sid = h.create()
    if earlier:
        await h.sessions.enqueue(sid, QueuedInput({"text": "earlier"}))
        assert (await h.engine.serve_one()).status == "completed"
    await h.sessions.enqueue(sid, QueuedInput({"text": "first"}))
    h.pipeline.limits = replace(
        h.pipeline.limits,
        root_limit=lambda session, run, model: (
            "time" if not model and run.checkpoint["next_index"] == 1 else None
        ),
    )
    run = await h.engine.serve_one()
    assert run.termination_reason == "paused", run.error
    assert h.store.query.get_active_tool_batch(sid, run.run_id) is None
    assert run.checkpoint["next_index"] == run.checkpoint["tool_count"] == 1
    first, assistant, a = h.store.query.list_messages(sid).messages[-3:]
    mode = h.sessions.get(sid).modes.modes[0]
    assert a.meta["mode_context"] == f"{mode.activation_id}/{mode.revision}"
    assert assistant.turn_id == a.turn_id and a.content[0]["name"] == "A"
    return sid, run, first, assistant, a


@pytest.mark.parametrize("plugin", [True, False])
async def test_continue_between_groups_after_compaction_and_retracting_input(
    home, plugin, monkeypatch
):
    runtime = ChangeMode()
    with home(Script(reply(), request("A", "B", "C")), runtime) as h:
        sid, run, user, assistant, a = await pause_between_groups(h, earlier=True)
        prefix = h.store.query.list_messages(sid).messages[:2]
        with pytest.raises(ConflictError, match="incomplete"):
            h.sessions.fork(SessionFork(sid, a.message_id))
        side, _ = h.sessions.fork(SessionFork(sid, None, "side"))
        assert not side.modes.modes
        await h.engine.compact(sid)
        [summary] = h.host.compactions
        assert [m.message_id for f in summary.frames for m in f.messages] == [
            m.message_id for m in prefix
        ]
        [entry] = summary.header.context["manifest"]["messages"]
        assert entry["message_id"] == prefix[0].message_id
        assert entry["through_message_id"] == prefix[1].message_id
        item = QueuedInput({"text": "retract"})
        await h.sessions.enqueue(sid, item)
        assert h.store.ledger.cancel_queued_input(sid, item.input_id)
        assert receipts(h, sid) == [a]
    with home(Script(reply()), runtime) as h:
        configure(h)
        if plugin:
            with monkeypatch.context() as patch:
                patch.setattr(
                    h.store.query,
                    "list_messages",
                    lambda *a, **kw: pytest.fail("unscoped history scan"),
                )
                h.engine.schedule_continuation(sid)
            done = await h.engine.serve_one()
        else:
            done = await h.engine.run_next(sid, continuation_epoch=run.history_epoch)
        assert done.status == "completed" and done.run_id == run.run_id, done.error
        assert runtime.invocations == [("A", False), ("B", True), ("C", True)]
        assert done.checkpoint["tool_count"] == 3
        results = receipts(h, sid)
        assert results[0] == a and len(results) == 3
        assert all(m.turn_id == assistant.turn_id for m in results)
        branch, _ = h.sessions.fork(SessionFork(sid, a.message_id))
        assert branch.modes.modes[0].state == {"ok": True}
        assert len(receipts(h, branch.meta.session_id)) == 3


@pytest.mark.parametrize("discard", ["undo", "replacement"])
async def test_removed_exchange_is_never_completed_but_replacement_closes_it_atomically(
    home, monkeypatch, discard
):
    with home(Script(request("A", "B", "C"), reply()), ChangeMode()) as h:
        sid, run, user, assistant, a = await pause_between_groups(h)
        if discard == "undo":
            with pytest.raises(ConflictError, match="exchange"):
                h.store.ledger.truncate_history(
                    sid, before_message_id=a.message_id, expected_last_id=a.message_id
                )
            h.store.ledger.truncate_history(
                sid, before_message_id=assistant.message_id, expected_last_id=a.message_id
            )
            assert not h.sessions.get(sid).modes.modes
        item = QueuedInput({"text": "replacement"})
        await h.sessions.enqueue(sid, item)
        if discard == "replacement":
            original = sqlite_history.append_step

            def fail_after_closure(db, session_id, run_id, messages, changes):
                original(db, session_id, run_id, messages, changes)
                if run_id == run.run_id:
                    raise RuntimeError("rollback")

            with monkeypatch.context() as patch, pytest.raises(RuntimeError, match="rollback"):
                patch.setattr(sqlite_history, "append_step", fail_after_closure)
                await h.engine.run_next(sid)
            assert h.store.query.list_messages(sid).messages == (user, assistant, a)
            assert h.store.query.get_run(sid) == run
            assert h.store.query.list_queued_inputs(sid)[0].input_id == item.input_id
        done = await h.engine.run_next(
            sid, continuation_epoch=h.sessions.get(sid).state.history_epoch
        )
        assert done.status == "completed", done.error
        assert done.run_id != run.run_id and h.runtime.invocations == [("A", False)]
        messages = h.store.query.list_messages(sid).messages
        assert not pending_requests(messages)
        assert messages[-2].text == "replacement"
        if discard == "replacement":
            assert messages[2] == a
            assert [m.content[0]["name"] for m in messages[2:-2]] == list("ABC")
            assert all(m.run_id == run.run_id for m in messages[2:-2])
        else:
            assert not receipts(h, sid)


@pytest.mark.parametrize("acknowledged", [False, True])
async def test_mode_receipt_cursor_and_count_commit_together(home, monkeypatch, acknowledged):
    with home(Script(request("A", "B"), reply()), ChangeMode()) as h:
        configure(h)
        sid = h.create()
        await h.sessions.enqueue(sid, QueuedInput({"text": "start"}))
        original = h.store.ledger.commit_tool_batch

        def commit(*args, **kwargs):
            if kwargs.get("complete_batch_id") and kwargs["mode_updates"]:
                if acknowledged:
                    original(*args, **kwargs)
                else:
                    with monkeypatch.context() as patch:
                        append = sqlite_history.append_step

                        def interrupt(*args, **kwargs):
                            append(*args, **kwargs)
                            raise RuntimeError("before commit")

                        patch.setattr(sqlite_history, "append_step", interrupt)
                        original(*args, **kwargs)
                raise RuntimeError("lost acknowledgement")
            original(*args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(h.store.ledger, "commit_tool_batch", commit)
            run = await h.engine.serve_one()
        assert run.termination_reason == "failed"
        assert (
            run.checkpoint["next_index"] == run.checkpoint.get("tool_count", 0) == int(acknowledged)
        )
        assert bool(receipts(h, sid)) == bool(h.sessions.get(sid).modes.modes) == acknowledged
        assert h.runtime.invocations == [("A", False)]
        run = await h.engine.run_next(sid, continuation_epoch=0)
        assert run.status == "completed", run.error
        assert run.checkpoint["tool_count"] == 2
        assert h.runtime.invocations == [("A", False), ("B", True)]
        assert len(receipts(h, sid)) == 2
