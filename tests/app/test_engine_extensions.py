import sqlite3
from contextlib import closing
from dataclasses import replace
from io import BytesIO
from pathlib import Path

import pytest

from ouro.adapters.sqlite import SQLiteStore
from ouro.bootstrap import build_engine
from ouro.kernel.delegation import DelegationRecord
from ouro.kernel.errors import ConfigError, ConflictError, PersistenceError
from ouro.kernel.ports.provider import ProviderUsage, StreamChunk
from ouro.kernel.run import RunRecord
from ouro.kernel.session import QueuedInput, SessionMeta, SessionUiMeta

from .support import Script
from .test_engine import EXAMPLES, call, install, reply


async def session(engine, text, **meta):
    return (
        await engine.sessions.create_with_input(
            SessionMeta(**meta), SessionUiMeta(), QueuedInput({"text": text})
        )
    ).meta.session_id


def measured(*chunks):
    return [*chunks, StreamChunk("done", usage=ProviderUsage(2, 3))]


async def test_unreadable_delegation_does_not_prevent_other_roots_from_recovering(tmp_path, caplog):
    with SQLiteStore(tmp_path) as store:
        for sid in ("damaged", "healthy"):
            store.ledger.create_session(SessionMeta(sid), SessionUiMeta())
            parent = store.ledger.start_run(
                sid, RunRecord(sid, 0), consumed_input_ids=(), messages=()
            )
            link = store.delegations.create_delegation(
                DelegationRecord(
                    sid,
                    sid,
                    parent.run_id,
                    "spawn",
                    "review",
                    {"agent_id": "r", "name": "Review", "description": "review"},
                    child_session_id=sid + "_child",
                    status="running",
                    execution_mode="async",
                )
            )
            child = link.child_session_id
            store.ledger.create_session(
                SessionMeta(child, "subagent", sid, sid, link.delegation_id), SessionUiMeta()
            )
            run = store.ledger.start_run(
                child,
                RunRecord(child, 0, run_id=link.delegation_id),
                consumed_input_ids=(),
                messages=(),
            )
            store.ledger.finish_run(child, run.transition("completed"))
            store.ledger.finish_run(sid, parent.transition("completed"))
        store._db._conn.execute(
            "UPDATE delegations SET result_json='{' WHERE root_session_id='damaged'"
        )
    async with build_engine(tmp_path) as engine:
        assert "Could not recover delegation" in caplog.text
        assert engine.sessions.query.list_queued_inputs("healthy")[0].source == "delegation"
        with pytest.raises(PersistenceError):
            await engine.recovery.reconcile("damaged")


@pytest.mark.asyncio
async def test_registered_driver_configuration_skill_and_compaction(tmp_path):
    script = Script(reply("Review notes."), reply("Final decision."), reply("Recent answer."))
    providers = {"default": lambda _: script}
    async with build_engine(tmp_path, providers=providers) as engine:
        engine.settings.update({"compaction": {"strategy_id": "review-notes"}})
        await install(engine, "review-driver")
        host = engine.plugins.host
        host.install(EXAMPLES / "configuration-playground", "guide")
        config = {"mode": "basic", "label": "Local guide"}
        await host.configure(
            "guide",
            config=config,
            enabled=True,
            credentials={"example_key": {"type": "inline", "value": "test-key"}},
        )
        with pytest.raises(ConfigError, match="/values/"):
            await host.configure("guide", config={"mode": "bad", "label": ""})
    async with build_engine(tmp_path, providers=providers) as engine:
        sid = engine.sessions.create(SessionMeta(), SessionUiMeta()).meta.session_id
        effective = (await engine.plugins.command(sid, "show-config"))["data"]
        assert effective == engine.plugins.host.configuration("guide")["values"]
        assert effective.items() >= config.items()
        assert effective["attempts"] == 3
        [skill] = [s for s in engine.settings.skills() if s.name == "configuration-guide"]
        assert Path(skill.location).is_file()
        await engine.plugins.command(sid, "review", "Review the repository.")
        run = await engine.serve_one()
        assert (run.driver_id, run.status) == ("review", "completed"), run.error
        assert not script.requests[0].tools and script.requests[1].tools
        assert skill.location in script.requests[0].system_prompt
        await engine.sessions.enqueue(sid, QueuedInput({"text": "A new question"}))
        assert (await engine.serve_one()).status == "completed"
        await engine.runs.compact(sid)
        assert "Recent answer." not in engine.sessions.query.list_compactions(sid)[0].summary
        assert "Final decision." in engine.sessions.query.list_compactions(sid)[0].summary


async def test_review_driver_rechecks_a_corrected_file_after_approval(tmp_path):
    target = tmp_path / "report.txt"
    target.write_text("draft", encoding="utf-8")
    script = Script(
        reply("The report should contain the result."),
        measured(call("Read", {"path": str(target)})),
        measured(call("Write", {"path": str(target), "mode": "append", "content": " verified"})),
        measured(call("Read", {"path": str(target)})),
        reply("The report now contains the result."),
    )
    async with build_engine(tmp_path, providers={"default": lambda _: script}) as engine:
        await install(engine, "review-driver")
        sid = engine.sessions.create(SessionMeta(), SessionUiMeta()).meta.session_id
        await engine.plugins.command(sid, "review", "Check and fix the report.")
        run = await engine.serve_one()
        assert run.suspend_reason == "approval", run.error
        assert target.read_text(encoding="utf-8") == "draft"
        [pending] = engine.sessions.query.get_active_tool_batch(sid, run.run_id).calls
        done = await engine.answer_call(
            sid,
            run.run_id,
            pending.batch_id,
            pending.tool_call_id,
            pending.attempt,
            {"approved": True},
            wait_id=pending.wait_id,
        )
        assert done.status == "completed", done.error
        assert target.read_text(encoding="utf-8") == "draft verified"
        receipt = script.requests[-1].frames[-1].messages[-1].content[0]
        assert receipt["name"] == "Read" and "draft verified" in receipt["result"]["content"]
        messages = engine.sessions.query.list_messages(sid).messages
        assert messages[-1].text == "The report now contains the result."


async def test_delegating_driver_checks_both_reader_results_before_answering(tmp_path):
    script = Script(
        reply("Assess the release."),
        reply("Build passed."),
        reply("Coverage missing."),
        measured(call("Read", {"path": str(tmp_path / "coverage.xml")})),
        reply("The build passed but coverage is unverified."),
    )
    async with build_engine(tmp_path, providers={"default": lambda _: script}) as engine:
        await install(engine, "delegating-driver")
        sid = engine.sessions.create(SessionMeta(), SessionUiMeta()).meta.session_id
        await engine.sessions.enqueue(
            sid, QueuedInput({"text": "Assess the release.", "driver_id": "delegate"})
        )
        parent = await engine.serve_one()
        assert parent.suspend_reason == "child_wait", parent.error
        for _ in range(2):
            assert engine.busy
            child = await engine.serve_one()
            assert child.status == "completed", child.error
        done = engine.sessions.query.get_run(sid, parent.run_id)
        assert done.status == "completed", done.error
        assert len(engine.agents.relations.list_delegations(sid)) == 2
        review = script.requests[-2]
        results = [
            m.content[0]["result"]["content"]
            for frame in review.frames
            for m in frame.messages
            if m.role == "tool_result"
        ]
        assert any("Build passed." in result for result in results)
        assert any("Coverage missing." in result for result in results)
        messages = engine.sessions.query.list_messages(sid).messages
        assert messages[-1].text == "The build passed but coverage is unverified."


@pytest.mark.asyncio
async def test_release_multiple_activations_targets_only_owned_user_wait(tmp_path):
    plugin = tmp_path / "modes"
    plugin.mkdir()
    (plugin / "plugin.py").write_text(
        "from ouro.sdk.plugins import *\n"
        "async def start(s,a):\n"
        "    return Result('active',edits=(ModeEdit('alpha',{}),ModeEdit('beta',{})))\n"
        "async def stop(s,a):\n"
        "    return Result('released',edits=(ModeEdit('alpha',None),ModeEdit('beta',None)))\n"
        "async def ask(c): return Question({'prompt':'Choose a value'},'beta')\n"
        "def register(ctx):\n"
        "    return PluginRegistration(Capabilities(tools=(Tool('AskBeta','Ask.',ask,\n"
        "        effect='control',resumable=True),),commands=(Command('begin','Activate.',start),\n"
        "        Command('end','Release.',stop))),\n"
        "        modes=(SessionMode('alpha'),SessionMode('beta')))\n",
        encoding="utf-8",
    )
    script = Script([call("AskBeta"), StreamChunk("done")])
    async with build_engine(tmp_path, providers={"default": lambda _: script}) as engine:
        host = engine.plugins.host
        host.install(plugin, "modes")
        await host.configure("modes", enabled=True)
        sid = await session(engine, "Enter a value.")
        await engine.plugins.command(sid, "begin")
        run = await engine.serve_one()
        assert run.suspend_reason == "user_input"
        for mode in engine.sessions.get(sid).modes.modes:
            await engine.sessions.enqueue(
                sid, QueuedInput({"text": mode.mode_id}, owner_activation_id=mode.activation_id)
            )
        await engine.sessions.enqueue(sid, QueuedInput({"text": "Keep user input."}))
        await engine.plugins.command(sid, "end")
        assert not engine.sessions.get(sid).modes.modes
        assert engine.sessions.query.get_run(sid, run.run_id).termination_reason == "aborted"
        assert engine.sessions.query.get_active_tool_batch(sid, run.run_id) is None
        with closing(sqlite3.connect(tmp_path / "ouro.db")) as db:
            assert db.execute(
                "SELECT status FROM tool_calls WHERE run_id=?", (run.run_id,)
            ).fetchall() == [("aborted",)]
        assert [q.payload["text"] for q in engine.sessions.query.list_queued_inputs(sid)] == [
            "Keep user input."
        ]


@pytest.mark.asyncio
async def test_shared_budget_excludes_other_parent_runs_and_denies_nested_dispatch(tmp_path):
    script = Script(
        measured(StreamChunk("text_delta", "Previous run.")),
        measured(
            call(
                "SpawnAgent",
                {"agent_id": "general", "execution_mode": "sync", "task": "Read evidence."},
            )
        ),
        measured(StreamChunk("text_delta", "Done.")),
    )
    async with build_engine(tmp_path, providers={"default": lambda _: script}) as engine:
        sid = await session(engine, "Earlier work.")
        assert (await engine.serve_one()).status == "completed"
        engine.settings.update({"run_budget": {"max_model_rounds": 2, "max_input_tokens": 4}})
        await engine.sessions.enqueue(sid, QueuedInput({"text": "Delegate a task."}))
        parent = await engine.serve_one()
        assert parent.suspend_reason == "child_wait", parent
        link = engine.agents.relations.list_delegations(sid)[0]
        assert link.budget.max_model_rounds == 1
        assert link.budget.max_input_tokens == 2
        child = await engine.serve_one()
        assert child.status == "completed"
        assert "SpawnAgent" not in {t.name for t in script.requests[-1].tools}
        ended = engine.sessions.query.get_run(sid, parent.run_id)
        assert ended.termination_reason == "paused" and "budget" in ended.error
        assert len(script.requests) == 3


@pytest.mark.asyncio
async def test_unknown_goal_usage_pauses_without_fabricating_balance(tmp_path):
    script = Script(reply("No provider receipt."))
    async with build_engine(tmp_path, providers={"default": lambda _: script}) as engine:
        sid = engine.sessions.create(SessionMeta(), SessionUiMeta()).meta.session_id
        await engine.plugins.command(sid, "goal", "--token-budget 40 Test usage")
        assert (await engine.serve_one()).status == "completed"
        state = (await engine.plugins.command(sid, "goal", "status"))["data"]["goal"]
        assert state["status"] == "paused"
        assert state["tokens_used"] is None and state["tokens_remaining"] is None
        assert (await engine.plugins.command(sid, "goal", "resume"))["is_error"]
        assert any(
            m.meta.get("semantic_tag") == "goal-context"
            for m in script.requests[0].frames[-1].messages
        )


@pytest.mark.asyncio
async def test_owned_interaction_routes_exact_call_and_resource(tmp_path):
    script = Script()
    async with build_engine(tmp_path, providers={"default": lambda _: script}) as engine:
        sid = await session(engine, "Delegate.")
        ref = engine.agents.resources.put(
            sid, BytesIO(b"evidence"), name="evidence.txt", media_type="text/plain"
        )
        script.rounds.extend(
            [
                measured(
                    call(
                        "SpawnAgent",
                        {
                            "agent_id": "general",
                            "execution_mode": "sync",
                            "task": "Use the evidence.",
                            "resource_refs": [ref.resource_id],
                        },
                    )
                ),
                measured(call("GetGoal")),
                reply("Child done."),
                reply("Parent done."),
            ]
        )
        parent = await engine.serve_one()
        assert parent.suspend_reason == "child_wait"
        link = engine.agents.relations.list_delegations(sid)[0]
        assert engine.agents.resources.list(link.child_session_id) == [ref]
        from ouro.config.permissions import PermissionConfigManager

        PermissionConfigManager(tmp_path).set_tool_policy("goal:GetGoal", "ask")
        child = await engine.serve_one()
        assert child.suspend_reason == "approval", child
        [pending] = engine.agents.interactions(sid)
        assert pending.call.tool_name == "GetGoal"
        with pytest.raises(ConflictError):
            await engine.resolve_interaction(
                sid, replace(pending, call=replace(pending.call, attempt=9)), {"approved": True}
            )
        result = await engine.resolve_interaction(sid, pending, {"approved": True})
        assert result.status == "completed", result.error
        assert engine.sessions.query.get_run(sid, parent.run_id).status == "completed"
        assert engine.agents.close(sid, link.delegation_id).closed
        with pytest.raises(ConflictError):
            engine.agents.send(sid, link.delegation_id, "Follow up", steer=False, input_id="later")


async def test_answer_to_a_builtin_question_completes_the_call_after_restart(tmp_path):
    question = {
        "id": "scope",
        "header": "Scope",
        "question": "Which scope?",
        "options": [{"label": name, "description": name} for name in ("Local", "Global")],
    }
    provider = Script(
        [call("AskUser", {"questions": [question]}), StreamChunk("done")], reply("Local.")
    )
    providers = {"default": lambda _: provider}
    async with build_engine(tmp_path, providers=providers) as engine:
        sid = await session(engine, "Pick a scope", approval_mode="full_auto")
        await engine.serve_one()
        rid = engine.sessions.get(sid).state.active_run_id
        batch = engine.sessions.query.get_active_tool_batch(sid, rid)
        (pending,) = batch.calls
        assert pending.status == "waiting_user"
    async with build_engine(tmp_path, providers=providers) as engine:
        choice = {"answers": {"scope": ["Local"]}}
        run = await engine.answer_call(
            sid,
            rid,
            pending.batch_id,
            pending.tool_call_id,
            pending.attempt,
            {"kind": "answer", "value": choice},
            wait_id=pending.wait_id,
        )
        assert run.status == "completed"
        messages = engine.sessions.query.list_messages(sid).messages
        tool_message = next(m for m in messages if m.role == "tool_result")
        assert isinstance(tool_message.content, list)
        block = tool_message.content[0]
        assert block["is_error"] is False
        assert block["result"]["structured"] == {"answer": choice}
        assert messages[-1].text == "Local."


@pytest.mark.asyncio
async def test_session_upload_tracks_native_tool_edits_across_model_requests(tmp_path):
    script = Script()
    async with build_engine(tmp_path, providers={"default": lambda _: script}) as engine:
        sessions = engine.sessions
        meta = SessionMeta(approval_mode="full_auto", workspace=str(tmp_path))
        sid = sessions.create(meta, SessionUiMeta()).meta.session_id
        other = sessions.create(SessionMeta(), SessionUiMeta()).meta.session_id

        def upload(owner):
            return sessions.resources.put(
                owner, BytesIO(b"first draft"), name="notes.txt", media_type="text/plain"
            ).resource_id

        rid, other_rid = upload(sid), upload(other)
        path = tmp_path / "resources" / sid / rid / "notes.txt"
        script.rounds.extend(
            [
                measured(call("Edit", {"path": str(path), "old": "first", "new": "final"})),
                measured(call("Write", {"path": str(path), "content": "approved"})),
                measured(call("Read", {"path": str(path)})),
                reply("Saved."),
                reply("Verified."),
            ]
        )
        await sessions.enqueue(sid, QueuedInput({"text": "Edit notes", "resource_ids": [rid]}))
        first = await engine.serve_one()
        assert first.status == "completed", first.error
        assert not engine.run_result(sid, first.run_id)["had_tool_error"]
        await sessions.enqueue(sid, QueuedInput({"text": "Verify notes"}))
        assert (await engine.serve_one()).status == "completed"
        previews = [request.frames[0].messages[0].text for request in script.requests]
        assert all(str(path) in text for text in previews)
        assert "first draft" in previews[0]
        assert "final draft" in previews[1]
        assert all("approved" in text for text in previews[2:])
        assert list(path.parent.iterdir()) == [path]
        assert path.read_bytes() == b"approved"
        with sessions.resources.open(other, other_rid) as untouched:
            assert untouched.read() == b"first draft"
