"""Engine-level session topology and cross-session evidence."""

import asyncio
import json

import pytest

from ouro.bootstrap import build_configuration, build_engine
from ouro.config.runtime import RuntimeSettingsResolver
from ouro.kernel.context import CompactionRecord
from ouro.kernel.errors import ConflictError
from ouro.kernel.host_tools import AGENT_CONTROL_TOOL_NAMES
from ouro.kernel.message import MessageRecord
from ouro.kernel.run import RunRecord
from ouro.kernel.session import HistoryEdit, QueuedInput, SessionFork
from ouro.server.routes import dispatch

from .support import Script
from .test_engine import call, reply
from .test_engine_extensions import measured, session
from .test_input_delivery import GatedModel


def fork(engine, source, kind="side"):
    return engine.sessions.fork(SessionFork(source, None, kind))[0].meta.session_id


async def test_flat_topology_and_delegation_authority(tmp_path):
    args = {"agent_id": "general", "task": "Work"}
    script = Script(reply("main"), measured(call("SpawnAgent", args)), reply("side"), reply("fork"))
    async with build_engine(tmp_path, providers={"default": lambda _: script}) as engine:
        root = await session(engine, "start")
        await engine.serve_one()
        side = fork(engine, root)
        await engine.sessions.enqueue(side, QueuedInput({"text": "aside"}))
        await engine.serve_one()
        assert not engine.agents.relations.list_delegations(side)
        assert AGENT_CONTROL_TOOL_NAMES.isdisjoint(t.name for t in script.requests[1].tools)
        with pytest.raises(ConflictError, match="side conversations"):
            engine.agents.spawn_host(side, "run", "request", args, {})
        result = await dispatch(
            engine, "POST", ["v1", "sessions", side, "fork"], {"kind": "side"}, {}
        )
        assert result["source_session_id"] == root
        sibling = result["session"].meta.session_id
        assert engine.sessions.get(sibling).side_owner == root
        messages = engine.sessions.query.list_messages(sibling).messages
        assert [m.text for m in messages if m.role == "user"] == ["start"]
        detached = fork(engine, side, "branch")
        await engine.sessions.enqueue(detached, QueuedInput({"text": "independent"}))
        await engine.serve_one()
        for request in (script.requests[0], script.requests[-1]):
            assert "SpawnAgent" in {t.name for t in request.tools}


def history(engine, sid):
    return engine.sessions.query.list_messages(sid).messages


def publish(engine, sid, *messages):
    ledger = engine.sessions.ledger
    epoch = engine.sessions.get(sid).state.history_epoch
    run = ledger.start_run(sid, RunRecord(sid, epoch), messages=messages, consumed_input_ids=())
    ledger.finish_run(sid, run.transition("completed"))


@pytest.mark.parametrize("mode", ["ask", "review", "full_auto"])
@pytest.mark.parametrize("ptc", [False, True])
async def test_read_tools_without_approval_and_stable_prefix(tmp_path, mode, ptc):
    config = build_configuration(tmp_path).execution
    if ptc:
        pytest.importorskip("pydantic_monty")
        config.update_tool_execution(ptc_enabled=True)
    script = Script(reply("main"))
    async with build_engine(tmp_path, providers={"default": lambda _: script}) as engine:
        root = await session(engine, "shared", approval_mode=mode, unattended=ptc)
        await engine.serve_one()
        side = fork(engine, root)
        publish(
            engine,
            side,
            MessageRecord("user", "unique"),
            MessageRecord("assistant", "answer", reasoning_text="private"),
        )
        args = {"session_id": side}
        if ptc:
            read = f'call("ReadSession", {args!r})["structured"]'
            code = f'return [call("ListSessions")["structured"], {read}, {read}]'
            script.rounds.append(measured(call("RunCode", {"code": code})))
        else:
            script.rounds.extend(
                [
                    measured(call("ListSessions")),
                    measured(call("ReadSession", args)),
                    measured(call("ReadSession", args)),
                ]
            )
        script.rounds.append(reply("done"))
        await engine.sessions.enqueue(root, QueuedInput({"text": "inspect"}))
        run = await engine.serve_one()
        assert run.status == "completed", run.error
        before, after = script.requests[:2]
        assert before.tools == after.tools and before.system_prompt == after.system_prompt
        results = [m.content[0] for m in history(engine, root) if m.role == "tool_result"]
        assert all(not r["is_error"] for r in results), results
        listing, first, second = (
            json.loads(results[0]["result"]["content"])
            if ptc
            else [r["result"]["structured"] for r in results]
        )
        assert [row["session_id"] for row in listing["sessions"]] == [side]
        assert listing["sessions"][0]["committed_seq"] == 4
        assert all("session_observation" not in r["result"] for r in results)
        assert "unique" in str(first) and "answer" in str(first)
        assert "private" not in str(first) and "shared" not in str(first)
        assert second["entries"] == []
        branch = fork(engine, root, "branch")
        query = engine.sessions.query
        with query.session_window(branch, side) as window:
            assert window.marks.delivered == 4
        with query.session_window(root, side) as window:
            assert window.marks.delivered == 4
        engine.sessions.ledger.commit_compaction(
            root, CompactionRecord(root, 0, history(engine, root)[-1].message_id, "summary")
        )
        with query.session_window(root, side) as window:
            assert window.marks.delivered == 0


def reference(text, *targets, mode="follow_up"):
    return QueuedInput(
        {"text": text, "sessions": [{"session_id": sid} for sid in targets]}, mode=mode
    )


def tagged(engine, sid, tag="session-reference"):
    return [m for m in history(engine, sid) if m.meta.get("semantic_tag") == tag]


@pytest.mark.parametrize("delivery", ["steer", "follow_up"])
@pytest.mark.parametrize("batch", ["all_at_once", "one_by_one"])
async def test_queued_references_observe_at_consumption_once(tmp_path, delivery, batch):
    RuntimeSettingsResolver(tmp_path).update_queued_inputs(consumption_mode=batch)
    model = GatedModel()
    async with build_engine(tmp_path, providers={"default": lambda _: model}) as engine:
        root = await session(engine, "start")
        async with asyncio.timeout(10):
            running = asyncio.create_task(engine.serve_one())
            await model.started.wait()
            side = fork(engine, root)
            for text in ("a", "b"):
                await engine.sessions.enqueue(root, reference(text, side, side, mode=delivery))
            pending = engine.sessions.query.list_queued_inputs(root)
            assert [q.payload["text"] for q in pending] == ["a", "b"]
            publish(engine, side, MessageRecord("assistant", "after acceptance"))
            model.release.set()
            await running
            while engine.sessions.query.list_queued_inputs(root):
                await engine.serve_one()
        assert model.users()[-1] == ["start", "a", "b"]
        first, second = tagged(engine, root)
        assert "after acceptance" in first.text and "start" not in first.text.split("\n", 1)[1]
        assert "No new messages" in second.text and "after acceptance" not in second.text
        assert not tagged(engine, root, "session-update")
        assert (
            sum(
                m.text.count("after acceptance")
                for frame in model.requests[-1].frames
                for m in frame.messages
            )
            == 1
        )


async def test_side_notices_references_and_revision_recovery(tmp_path):
    script = Script(*(reply("ok") for _ in range(12)))
    async with build_engine(tmp_path, providers={"default": lambda _: script}) as engine:
        root = await session(engine, "base")
        await engine.serve_one()
        side = fork(engine, root)
        sibling = fork(engine, side)
        other = fork(engine, root, "branch")
        with pytest.raises(ConflictError, match="related"):
            await engine.sessions.enqueue(side, reference("invalid", other))
        publish(engine, sibling, MessageRecord("assistant", "sibling finding"))
        initial = MessageRecord("user", "sensitive text")
        publish(engine, root, initial)

        async def ask(*refs):
            await engine.sessions.enqueue(side, reference("go", *refs))
            run = await engine.serve_one()
            assert run.status == "completed", run.error

        await ask()
        await ask(sibling)
        [notice] = tagged(engine, side, "session-update")
        assert json.loads(notice.text) == {
            "session_id": root,
            "status": "idle",
            "start_seq": history(engine, root)[-1].seq,
            "end_seq": history(engine, root)[-1].seq,
        }
        assert "sibling finding" in tagged(engine, side)[0].text
        publish(engine, root, MessageRecord("assistant", "more"))
        await ask("main")
        await ask()
        assert tagged(engine, side, "session-update") == [notice]
        preview = tagged(engine, side)[-1]
        assert "sensitive text" in preview.text and "more" in preview.text
        engine.sessions.truncate(root, initial.message_id, history(engine, root)[-1].message_id)
        publish(engine, root, MessageRecord("assistant", "replacement"))
        await ask()
        await ask()
        _, revision = tagged(engine, side, "session-update")
        assert json.loads(revision.text)["history_revised"] and "replacement" not in revision.text
        await ask(root)
        refreshed = tagged(engine, side)[-1]
        assert "replacement" in refreshed.text and "history_revised" in refreshed.text
        await ask(root)
        assert "No new messages" in tagged(engine, side)[-1].text
        assert preview in history(engine, side)


async def test_read_then_reference_edit_rewind_and_target_removal(tmp_path):
    script = Script(reply("start"))
    async with build_engine(tmp_path, providers={"default": lambda _: script}) as engine:
        root = await session(engine, "base")
        await engine.serve_one()
        side = fork(engine, root)
        publish(engine, side, MessageRecord("user", "first"))
        script.rounds.extend(
            [measured(call("ReadSession", {"session_id": side})), *(reply("ok") for _ in range(5))]
        )
        await engine.sessions.enqueue(root, QueuedInput({"text": "read"}))
        await engine.serve_one()
        publish(engine, side, MessageRecord("assistant", "new evidence"))
        await engine.sessions.enqueue(root, reference("go", side))
        await engine.serve_one()
        [preview] = tagged(engine, root)
        assert "first" not in preview.text and "new evidence" in preview.text
        messages = history(engine, root)
        user = next(m for m in messages if m.text == "go")
        await engine.sessions.enqueue(
            root, reference("change", side), edit=HistoryEdit(user.message_id, 0, len(messages))
        )
        assert not tagged(engine, root)
        await engine.serve_one()
        [edited] = tagged(engine, root)
        assert "new evidence" in edited.text and "first" not in edited.text
        await engine.sessions.enqueue(root, reference("last", side))
        await engine.trash_tree(side, (side,))
        await engine.serve_one()
        assert edited in history(engine, root)
        assert "unavailable" in tagged(engine, root)[-1].text


async def test_session_paging_and_bounded_opening_and_tail(tmp_path):
    from ouro.app.sessions.reading import discover, page
    from ouro.kernel.session import SessionMeta, SessionUiMeta

    script = Script(reply("ok"))
    async with build_engine(tmp_path, providers={"default": lambda _: script}) as engine:
        root = engine.sessions.create(SessionMeta(), SessionUiMeta()).meta.session_id
        side = fork(engine, root)
        other = engine.sessions.create(
            SessionMeta(workspace=str(tmp_path)), SessionUiMeta()
        ).meta.session_id
        query = engine.sessions.query
        reader = query.get_session(root)
        assert len(discover(query, reader, {"scope": "workspace"})["sessions"]) == 1
        assert (
            discover(query, reader, {"scope": "all", "query": other})["sessions"][0]["session_id"]
            == other
        )
        with query.session_window(root, side) as window:
            assert page(window, {})[0]["entries"] == []
        publish(
            engine,
            side,
            MessageRecord("user", "opening"),
            MessageRecord("assistant", "x" * 14000),
            MessageRecord("assistant", "conclusion"),
        )
        with query.session_window(root, side, start_seq=3) as window:
            assert page(window, {"start_seq": 3})[1] is None
        with query.session_window(root, side) as window:
            data, mark = page(window, {"limit": 1})
        assert data["next_seq"] == 2 and mark["through_seq"] == 1
        await engine.sessions.enqueue(root, reference("bring back", side))
        await engine.serve_one()
        [preview] = tagged(engine, root)
        assert len(preview.text) < 8500 and "omitted" in preview.text
        assert "opening" in preview.text and "conclusion" in preview.text


async def test_summary_scope_and_fork_of_side_preserve_only_shared_history(tmp_path):
    from ouro.kernel.session import SessionMeta, SessionUiMeta

    script = Script(reply("ok"))
    async with build_engine(tmp_path, providers={"default": lambda _: script}) as engine:
        root = engine.sessions.create(SessionMeta(), SessionUiMeta()).meta.session_id
        side = fork(engine, root)
        publish(engine, root, MessageRecord("user", "raw"), MessageRecord("assistant", "covered"))
        through = history(engine, root)[-1].message_id
        engine.sessions.ledger.commit_compaction(
            root, CompactionRecord(root, 0, through, "prior summary")
        )
        sibling = fork(engine, root)
        branch = fork(engine, sibling, "branch")
        publish(engine, root, MessageRecord("assistant", "tail"))
        await engine.sessions.enqueue(side, reference("use summary", root))
        await engine.serve_one()
        [entry] = tagged(engine, side)
        assert "prior summary" in entry.text and "tail" in entry.text and "raw" not in entry.text
        with engine.sessions.query.session_window(branch, root) as window:
            assert [m.text for g in window.groups for m in g] == ["tail"]


@pytest.mark.parametrize("text", ["", "  "])
async def test_standalone_session_references_encode_without_empty_user_turns(tmp_path, text):
    from ouro.kernel.provider_input import provider_message
    from ouro.kernel.session import SessionMeta, SessionUiMeta
    from ouro.providers.anthropic_messages.codec import messages_to_anthropic_messages
    from ouro.providers.openai_chat_completions.codec import messages_to_chat_completions
    from ouro.providers.openai_responses.codec import responses_input
    from ouro.serialization.messages import ModelMessage

    script = Script(reply("answer"), reply("edited"))
    async with build_engine(tmp_path, providers={"default": lambda _: script}) as engine:
        root = engine.sessions.create(SessionMeta(), SessionUiMeta()).meta.session_id
        sides = [fork(engine, root), fork(engine, root)]
        for i, side in enumerate(sides):
            publish(engine, side, MessageRecord("assistant", f"finding-{i}"))
        item = reference(text, *sides)
        await engine.sessions.enqueue(root, item)
        run = await engine.serve_one()
        assert run.status == "completed", run.error
        first, last, _ = history(engine, root)
        assert first.role == last.role == "harness"
        assert first.input_id is None and last.input_id == item.input_id
        assert last.meta["input"]["text"] == text
        assert first.meta["session_input_batch_id"] == last.meta["session_input_batch_id"]
        messages = [
            ModelMessage.model_validate(provider_message(m))
            for frame in script.requests[0].frames
            for m in frame.messages
        ]
        options = dict(system_prompt="", supports_image_input=False, provider_id="p", model_id="m")
        for wire in (
            messages_to_anthropic_messages(messages, **options)[1],
            messages_to_chat_completions(messages, **options),
            responses_input(messages, scope=(), **options)["input"],
        ):
            users = [row["content"] for row in wire if row.get("role") == "user"]
            assert len(users) == 2 and all(users)
            for i, content in enumerate(users):
                assert "<session-reference>" in str(content) and f"finding-{i}" in str(content)

        await engine.sessions.enqueue(
            root, reference("recheck", *sides), edit=HistoryEdit(last.message_id, 0, 3)
        )
        assert not history(engine, root)
        await engine.serve_one()
        assert [m.text for m in history(engine, root) if m.role == "user"] == ["recheck"]
        assert all(f"finding-{i}" in m.text for i, m in enumerate(tagged(engine, root)))


async def test_read_unrelated_fork_after_source_removal(tmp_path):
    script = Script(reply("inherited answer"))
    async with build_engine(tmp_path, providers={"default": lambda _: script}) as engine:
        source = await session(engine, "inherited question")
        await engine.serve_one()
        branch = fork(engine, source, "branch")
        side = fork(engine, branch)
        await engine.trash_tree(source, (source,))
        script.rounds.extend(
            [
                measured(call("ReadSession", {"session_id": branch})),
                measured(call("ReadSession", {"session_id": branch, "start_seq": 1})),
                measured(call("ReadSession", {"session_id": side, "start_seq": 1})),
                reply("done"),
            ]
        )
        other = await session(engine, "inspect both")
        run = await engine.serve_one()
        assert run.status == "completed", run.error
        default, explicit, side_page = [
            m.content[0]["result"]["structured"]["entries"]
            for m in history(engine, other)
            if m.role == "tool_result"
        ]
        assert len(default) == 2 and default == explicit
        assert "inherited question" in default[0]["text"]
        assert "inherited answer" in default[1]["text"]
        assert side_page == []


async def test_wide_session_discovery_labels_delegated_sessions(tmp_path):
    from contextlib import closing

    from ouro.app.sessions.reading import discover

    script = Script(reply("ready"))
    async with build_engine(tmp_path, providers={"default": lambda _: script}) as engine:
        root = await session(engine, "start", workspace=str(tmp_path))
        run = await engine.serve_one()
        with closing(engine.plugins.host.snapshot()) as catalog:
            link = engine.agents.spawn_host(
                root,
                run.run_id,
                "job",
                {"agent_id": "general", "task": "Work", "execution_mode": "async"},
                {},
            )
            from ouro.kernel.tool import ToolCallRecord

            child_session = engine.sessions.get(link.child_session_id)
            for name in ("ListSessions", "ReadSession"):
                runtime = catalog.tool_runtime(name)
                resolved = runtime.authorize(
                    child_session, ToolCallRecord("batch", "id", 0, name), catalog.tools[name]
                )
                assert resolved.requirement == "deny"
        reader = engine.sessions.get(root)
        assert discover(engine.sessions.query, reader, {})["sessions"] == []
        for scope in ("all", "workspace"):
            [child] = discover(engine.sessions.query, reader, {"scope": scope})["sessions"]
            assert child["session_id"] == link.child_session_id
            assert child["relationship"] == "subagent"


async def test_standalone_sibling_reference_owns_input_even_with_main_notice(tmp_path):
    script = Script(reply("initial"), reply("seen"))
    async with build_engine(tmp_path, providers={"default": lambda _: script}) as engine:
        root = await session(engine, "opening")
        await engine.serve_one()
        side, sibling = fork(engine, root), fork(engine, root)
        publish(engine, root, MessageRecord("assistant", "main update"))
        publish(engine, sibling, MessageRecord("assistant", "sibling update"))
        item = reference("", sibling, mode="steer")
        await engine.sessions.enqueue(side, item)
        run = await engine.serve_one()
        assert run.status == "completed", run.error
        notice, receipt, _ = history(engine, side)[-3:]
        assert notice.meta["semantic_tag"] == "session-update" and notice.input_id is None
        assert "main update" not in notice.text
        assert receipt.meta["semantic_tag"] == "session-reference"
        assert receipt.input_id == item.input_id and "sibling update" in receipt.text
        assert notice.meta["input_receipt_for"] == receipt.input_id
        draft, _ = engine.sessions.fork(
            SessionFork(side, receipt.message_id, "branch", before_input=True)
        )
        assert [m.text for m in history(engine, draft.meta.session_id)] == ["opening", "initial"]


async def test_discovery_pages_related_public_progress(tmp_path):
    from ouro.app.sessions.reading import discover
    from ouro.kernel.session import SessionListQuery

    async with build_engine(
        tmp_path, providers={"default": lambda _: Script(reply("ok"))}
    ) as engine:
        root = await session(engine, "shared")
        await engine.serve_one()
        side, sibling = fork(engine, root), fork(engine, root)
        fork(engine, root, "branch")
        query = engine.sessions.query
        publish(
            engine,
            side,
            MessageRecord("harness", "hidden"),
            MessageRecord("assistant", "partial", meta={"incomplete": True}),
        )
        for sid in (side, sibling):
            engine.sessions.ledger.update_metadata(sid, ui={"title": "Straße"})
        reader = query.get_session(root)
        first = discover(query, reader, {"limit": 1, "query": "STRASSE"})
        assert first["next_offset"] == 1
        second = discover(query, reader, {"limit": 1, "offset": 1, "query": "STRASSE"})
        assert second["next_offset"] is None
        assert {
            row["session_id"]: row["committed_seq"]
            for row in first["sessions"] + second["sessions"]
        } == {side: 0, sibling: 0}
        rows = query.list_sessions(SessionListQuery(related_to=side))
        assert {row.session_id for row in rows} == {root, sibling}
        assert query.list_sessions(SessionListQuery(related_to="missing")) == []


async def test_read_range_keeps_complete_tool_pairs_and_does_not_skip_unread(tmp_path):
    from ouro.app.sessions.reading import page
    from ouro.kernel.session import SessionMeta, SessionUiMeta

    async with build_engine(tmp_path) as engine:
        root = engine.sessions.create(SessionMeta(), SessionUiMeta()).meta.session_id
        side = fork(engine, root)
        calls = [
            {"type": "tool_call", "tool_call_id": key, "name": "Read", "arguments": {"path": key}}
            for key in ("one", "two")
        ]
        publish(
            engine,
            side,
            MessageRecord("user", "before"),
            MessageRecord("assistant", calls),
            *(
                MessageRecord(
                    "tool_result", [dict(c, type="tool_result", result={"content": "payload"})]
                )
                for c in calls
            ),
            MessageRecord("assistant", "after"),
        )
        query = engine.sessions.query
        for start in (2, 3, 4):
            for detail in ("brief", "full"):
                with query.session_window(
                    root, side, start_seq=start, end_seq=start, full=detail == "full"
                ) as window:
                    data, mark = page(
                        window, {"start_seq": start, "end_seq": start, "detail": detail}
                    )
                [item] = data["entries"]
                assert (item["start_seq"], item["end_seq"]) == (2, 4)
                assert item["text"].count("Read ok") == 2
                assert ("payload" in item["text"]) == (detail == "full")
                assert data["next_seq"] is None and mark is None
        with query.session_window(root, side, start_seq=1) as window:
            data, mark = page(window, {"start_seq": 1, "limit": 2})
            assert data["next_seq"] == 5 and mark["through_seq"] == 4


async def test_skills_are_resolved_at_admission_and_rechecked_before_history_edits(tmp_path):
    from ouro.kernel.errors import SkillActivationError
    from ouro.kernel.session import SessionMeta, SessionUiMeta

    doc = tmp_path / "skills" / "review" / "SKILL.md"
    doc.parent.mkdir(parents=True)
    original = "---\nname: review\ndescription: Review code.\n---\nReview original.\n"
    doc.write_text(original, encoding="utf-8")
    script = Script(reply("done"), reply("revised"))
    async with build_engine(tmp_path, providers={"default": lambda _: script}) as engine:
        sid = engine.sessions.create(SessionMeta(), SessionUiMeta()).meta.session_id
        payload = {"text": "run", "skills": [{"name": "review", "text_offset": 3}]}
        await engine.sessions.enqueue(sid, QueuedInput(payload))
        doc.unlink()
        assert (await engine.serve_one()).status == "completed"
        user, answer = history(engine, sid)
        assert user.content[-1]["instructions"] == original
        authored = user.meta["input"]
        assert authored["skills"][0]["package"]["folder"] == "review"
        assert "content" not in authored
        branch = fork(engine, sid, "branch")
        assert history(engine, branch)[0].content == user.content
        edit = HistoryEdit(user.message_id, 0, 2)
        with pytest.raises(SkillActivationError) as failure:
            await engine.sessions.enqueue(sid, QueuedInput(authored), edit=edit)
        assert failure.value.code == "unknown_skill"
        assert history(engine, sid) == (user, answer)
        with pytest.raises(ValueError, match="skill_activation"):
            await engine.sessions.enqueue(sid, QueuedInput({"content": user.content}))
        doc.write_text(original.replace("original", "new"), encoding="utf-8")
        await engine.sessions.enqueue(sid, QueuedInput(authored), edit=edit)
        assert (await engine.serve_one()).status == "completed"
        assert "Review new" in history(engine, sid)[0].content[-1]["instructions"]
        assert history(engine, branch)[0].content == user.content
