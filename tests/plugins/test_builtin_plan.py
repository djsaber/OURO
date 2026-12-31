from dataclasses import replace
from pathlib import Path

import pytest

from ouro.bootstrap import build_engine
from ouro.builtin_plugins.plan.plugin import register
from ouro.kernel.session import SessionMeta, SessionUiMeta
from ouro.sdk.plugins import PluginContext, Question, Session, ToolCall


@pytest.mark.parametrize("action", ["revise", "reject", "accept"])
async def test_review_applies_to_the_exact_plan_and_keeps_unaccepted_work(tmp_path, action):
    context = PluginContext("plan", tmp_path, tmp_path, {}, lambda: None, tmp_path)
    plugin = register(context)
    start = Session("main", "primary", str(tmp_path), {}, "ask", False, None, lambda key: 0, {})
    tools = {tool.name: tool.invoke for tool in plugin.capabilities.tools}
    enter = tools["EnterPlanMode"]
    leave = tools["ExitPlanMode"]
    assert (await enter(ToolCall(replace(start, kind="subagent"), {}))).is_error
    assert (await leave(ToolCall(start, {}))).is_error
    result = await enter(ToolCall(start, {}))
    state = result.edits[0].state
    active = replace(start, modes={"plan": state})
    assert not (await enter(ToolCall(active, {}))).edits
    call = ToolCall(active, {})
    assert (await leave(call)).is_error
    path = Path(state["plan_path"])
    path.parent.mkdir(parents=True)
    path.write_text("Review the patch", encoding="utf8")
    question = await leave(call)
    assert isinstance(question, Question) and question.data["body"] == "Review the patch"
    answered = replace(
        call,
        question=question.data,
        answer={
            "kind": "answer",
            "value": {"action": action, **({"feedback": "Details"} if action == "revise" else {})},
        },
    )
    result = await leave(answered)
    if action == "accept":
        assert result.edits[0].state is None and result.data["phase"] == "inactive"
    else:
        assert (
            result.is_error
            and not result.edits
            and result.data["feedback"] == ("Details" if action == "revise" else None)
        )
    path.write_text("Different plan", encoding="utf8")
    stale = await leave(answered)
    assert stale.is_error and not stale.edits and "changed" in stale.content


async def test_plan_activation_survives_restart_and_release_retains_document(tmp_path):
    async with build_engine(tmp_path) as engine:
        sid = engine.sessions.create(SessionMeta(), SessionUiMeta()).meta.session_id
        response = await engine.plugins.command(sid, "plan", "on")
        assert not response["input_ids"] and not engine.sessions.get(sid).state.active_run_id
        path = Path(response["data"]["plan_path"])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("Keep this plan")
    async with build_engine(tmp_path) as engine:
        status = await engine.plugins.command(sid, "plan", "status")
        assert status["data"] == {"phase": "active", "plan_path": str(path)}
        for _ in range(2):
            await engine.plugins.command(sid, "plan", "off")
            assert not engine.sessions.get(sid).modes.modes
        assert path.read_text() == "Keep this plan"
        assert not engine.sessions.query.list_queued_inputs(sid)
