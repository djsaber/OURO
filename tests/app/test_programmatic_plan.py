"""Exercise one real interactive, mode-changing plugin through both paths."""

from pathlib import Path

import pytest

from ouro.app.execution.programmatic import Programs
from ouro.bootstrap import build_engine
from ouro.kernel.ports.tools import ToolRequest
from ouro.kernel.session import SessionMeta, SessionUiMeta
from ouro.kernel.tool import use_ptc
from tests.app.test_programmatic import DONE, Program, seed


@pytest.mark.parametrize("route", ["native", "return", "continue"])
@pytest.mark.parametrize("action", ["accept", "revise", "reject"])
async def test_real_plan_confirmation(tmp_path, route, action):
    async with build_engine(tmp_path) as engine:
        sid = engine.sessions.create(SessionMeta(), SessionUiMeta()).meta.session_id
        response = await engine.plugins.command(sid, "plan", "on")
        path = Path(response["data"]["plan_path"])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("PRIVATE PLAN BODY")
        request = ToolRequest("ExitPlanMode", {"options": [{"label": "A"}, {"label": "B"}]})
        program = Program(
            request, ToolRequest("EnterPlanMode", {}) if route == "continue" else DONE, DONE
        )
        pipeline = engine.runs.pipeline
        pipeline.programs = Programs(lambda: program)
        query = pipeline.query
        async with engine.runs.open_attempt(sid) as attempt:
            tools = attempt.snapshot.tools
            for name in ("EnterPlanMode", "ExitPlanMode", "CreateGoal", "UpdateGoal"):
                assert not use_ptc(tools[name], True, {})
                assert use_ptc(tools[name], True, {tools[name].identity: True})
            active = tuple(m.activation_id for m in query.get_session(sid).modes.modes)
            _, rid = seed(
                pipeline.ledger, sid, tools, active, request if route == "native" else None
            )
            attempt.attach(query.get_run(sid, rid))
            result = await pipeline.execute_tool_batch(attempt, (), None, source="recovery")
            assert result.suspended, result
            [call] = query.get_active_tool_batch(sid, rid).latest
            assert call.status == "waiting_user"
            assert call.interaction["request"]["plan"] == "PRIVATE PLAN BODY"
            assert call.wait_id
        async with engine.runs.open_attempt(sid) as attempt:
            run = query.get_run(sid, rid).transition("running")
            pipeline.ledger.commit_turn_step(sid, run, messages=())
            attempt.attach(run)
            event = {"action": action, "option": "B", "feedback": "Change the scope"}
            result = await pipeline.execute_tool_batch(
                attempt, (), None, answers={call.tool_call_id: event}, source="recovery"
            )
            assert not result.suspended
            assert attempt.run.checkpoint["tool_count"] == 1
            assert bool(query.get_session(sid).modes.modes) == (action != "accept")
            [message] = [m for m in query.list_messages(sid).messages if m.role == "tool_result"]
            [block] = message.content
            assert block["tool_call_id"] == "p"
            if route == "native":
                assert "decision_summary" not in block["result"]
                assert block["is_error"] == (action != "accept") and not program.starts
                return
            assert block["is_error"] == (route == "continue")
            assert program.starts == program.closes == 2
            [value] = program.inputs
            assert value["is_error"] == (action != "accept")
            assert "PRIVATE PLAN BODY" not in str(block) and str(path) not in str(block)
            if route == "continue":
                text = block["result"]["content"]
                assert "committed" in text and "not executed" in text and "new decision" in text
                if action == "accept":
                    assert "Plan mode ended" in text and "Selected option: B" in text
                else:
                    assert (
                        "business error" in text and action in text and "Change the scope" in text
                    )


@pytest.mark.parametrize("unattended", [True, False])
async def test_policy_decision_and_external_mode_release_close_only_the_parent(
    tmp_path, unattended
):
    async with build_engine(tmp_path) as engine:
        meta = SessionMeta(interaction_mode="unattended" if unattended else "interactive")
        sid = engine.sessions.create(meta, SessionUiMeta()).meta.session_id
        path = Path((await engine.plugins.command(sid, "plan", "on"))["data"]["plan_path"])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("PRIVATE")
        program = Program(ToolRequest("ExitPlanMode", {}), ToolRequest("EnterPlanMode", {}), DONE)
        pipeline = engine.runs.pipeline
        pipeline.programs = Programs(lambda: program)
        async with engine.runs.open_attempt(sid) as attempt:
            [mode] = engine.sessions.get(sid).modes.modes
            _, rid = seed(pipeline.ledger, sid, attempt.snapshot.tools, (mode.activation_id,))
            attempt.attach(pipeline.query.get_run(sid, rid))
            result = await pipeline.execute_tool_batch(attempt, (), None, source="recovery")
            assert result.suspended != unattended
        if not unattended:
            await engine.plugins.command(sid, "plan", "off")
        assert not engine.sessions.get(sid).modes.modes
        assert pipeline.query.get_active_tool_batch(sid, rid) is None
        [message] = [
            m for m in pipeline.query.list_messages(sid).messages if m.role == "tool_result"
        ]
        [block] = message.content
        assert block["tool_call_id"] == "p" and block["is_error"]
        assert program.starts == program.closes == 1
        if unattended:
            assert "Host policy" in str(block) and "User accepted" not in str(block)
        else:
            assert block["status"] == "aborted" and not program.inputs
