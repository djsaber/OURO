from __future__ import annotations

from dataclasses import replace
from threading import get_ident

import pytest

from ouro.application.plugins.commands import execute_plugin_command
from ouro.application.runs.tool_batches import load_tool_batch
from ouro.application.session_controls import (
    SessionControlConflictError,
    SessionControlCoordinator,
    SessionControlError,
)
from ouro.core.session_controller_registry import (
    SessionController,
    SessionControllerCall,
    SessionControllerOutput,
    SessionControllerRegistry,
)
from ouro.core.session_controls import (
    AttributedSessionControlTransition,
    SessionControlClaim,
    SessionControlTransitionRequest,
)
from ouro.core.state import RunRecord, SessionRecord
from ouro.core.tool_batches import ToolBatchCall, ToolCallBatchRecord
from ouro.core.tools import ToolCallRequest, ToolInputRequest, ToolInvocation
from ouro.plugins.registry import PluginCommand, PluginCommandRegistry, PluginCommandResult
from ouro.sessions.backends.files.store import LocalSessionStore
from ouro.sessions.backends.sqlite.store import SQLiteSessionStore
from tests.tool_batches import persist_tool_batch

_CONTRACT = "c" * 64


def _store(tmp_path, backend: str):
    store = (
        LocalSessionStore(tmp_path / "files")
        if backend == "files"
        else SQLiteSessionStore(tmp_path / "sessions.sqlite3")
    )
    store.initialize()
    return store


def _controller(
    plugin_id: str,
    controller_id: str,
    domain: str,
    events: list[str],
    *,
    fail_activate: bool = False,
) -> SessionController:
    async def activate(call):
        events.append(f"activate:{call.controller_id}:{call.activation_id}")
        if fail_activate:
            raise RuntimeError("activation failed")
        return SessionControllerOutput(
            output=f"activated {call.controller_id}",
            data={"activation_id": call.activation_id},
        )

    async def deactivate(call):
        events.append(f"deactivate:{call.controller_id}:{call.activation_id}")
        return SessionControllerOutput(output=f"deactivated {call.controller_id}")

    return SessionController(
        controller_id=controller_id,
        description=f"Controller {controller_id}",
        claims=(SessionControlClaim(domain=domain, access="exclusive"),),
        activate_handler=activate,
        deactivate_handler=deactivate,
        plugin_id=plugin_id,
        plugin_class="user",
        release_id=f"release-{controller_id}",
        package_digest=f"release-{controller_id}",
        generation_id=f"generation-{controller_id}",
        execution_contract_hash=_CONTRACT,
    )


def _transition(
    plugin_id: str,
    generation_id: str,
    controller_id: str,
    action: str,
) -> AttributedSessionControlTransition:
    return AttributedSessionControlTransition(
        action=action,
        controller_id=controller_id,
        plugin_id=plugin_id,
        generation_id=generation_id,
        execution_contract_hash=_CONTRACT,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["files", "sqlite"])
async def test_session_control_persistence_phases_run_outside_the_event_loop(
    tmp_path,
    backend,
    monkeypatch,
) -> None:
    store = _store(tmp_path, backend)
    session = SessionRecord()
    store.create_session(session)
    events: list[str] = []
    controller = _controller(
        "dev.example.thread-boundary",
        "main",
        "dev.example.thread-boundary",
        events,
    )
    registry = SessionControllerRegistry()
    registry.replace_owner("thread-boundary", (controller,))
    coordinator = SessionControlCoordinator(store)
    event_loop_thread = get_ident()
    reader_threads: list[int] = []
    load_session_harness = store.load_session_harness

    def recording_load_session_harness(session_id: str):
        reader_threads.append(get_ident())
        return load_session_harness(session_id)

    monkeypatch.setattr(store, "load_session_harness", recording_load_session_harness)

    acquired = await coordinator.apply(
        _transition(
            "dev.example.thread-boundary",
            "generation-main",
            "main",
            "acquire",
        ),
        session_id=session.session_id,
        controllers=registry,
    )

    assert acquired.changed is True
    assert reader_threads
    assert event_loop_thread not in reader_threads


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["files", "sqlite"])
async def test_session_control_claims_arbitrate_unknown_plugins_without_business_rules(
    tmp_path,
    backend,
) -> None:
    store = _store(tmp_path, backend)
    session = SessionRecord()
    store.create_session(session)
    events: list[str] = []
    first = _controller(
        "dev.example.first",
        "main",
        "dev.example.shared-domain",
        events,
    )
    second = _controller(
        "dev.example.second",
        "main",
        "dev.example.shared-domain",
        events,
    )
    independent = _controller(
        "dev.example.third",
        "main",
        "dev.example.independent-domain",
        events,
    )
    registry = SessionControllerRegistry()
    registry.replace_owner("first", (first,))
    registry.replace_owner("second", (second,))
    registry.replace_owner("third", (independent,))
    registry.freeze()
    coordinator = SessionControlCoordinator(store)

    acquired = await coordinator.apply(
        _transition("dev.example.first", "generation-main", "main", "acquire"),
        session_id=session.session_id,
        controllers=registry,
    )
    replayed = await coordinator.apply(
        _transition("dev.example.first", "generation-main", "main", "acquire"),
        session_id=session.session_id,
        controllers=registry,
    )
    assert acquired.changed is True
    assert replayed.changed is False

    with pytest.raises(SessionControlConflictError, match="shared-domain"):
        await coordinator.apply(
            _transition("dev.example.second", "generation-main", "main", "acquire"),
            session_id=session.session_id,
            controllers=registry,
        )

    third = await coordinator.apply(
        _transition("dev.example.third", "generation-main", "main", "acquire"),
        session_id=session.session_id,
        controllers=registry,
    )
    snapshot = store.load_runtime_session(session.session_id)
    assert third.changed is True
    assert {item.plugin_id for item in snapshot.session.controls.activations} == {
        "dev.example.first",
        "dev.example.third",
    }
    assert not any("dev.example.second" in event for event in events)

    released = await coordinator.apply(
        _transition("dev.example.first", "generation-main", "main", "release"),
        session_id=session.session_id,
        controllers=registry,
    )
    replayed_release = await coordinator.apply(
        _transition("dev.example.first", "generation-main", "main", "release"),
        session_id=session.session_id,
        controllers=registry,
    )
    assert released.changed is True
    assert replayed_release.changed is False
    remaining = store.load_runtime_session(session.session_id).session.controls.activations
    assert remaining[0].plugin_id == "dev.example.third"


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["files", "sqlite"])
async def test_failed_controller_activation_never_publishes_host_state(tmp_path, backend) -> None:
    store = _store(tmp_path, backend)
    session = SessionRecord()
    store.create_session(session)
    events: list[str] = []
    controller = _controller(
        "dev.example.failure",
        "main",
        "dev.example.failure-domain",
        events,
        fail_activate=True,
    )
    registry = SessionControllerRegistry()
    registry.replace_owner("failure", (controller,))
    coordinator = SessionControlCoordinator(store)

    with pytest.raises(SessionControlError, match="activation failed"):
        await coordinator.apply(
            _transition("dev.example.failure", "generation-main", "main", "acquire"),
            session_id=session.session_id,
            controllers=registry,
        )

    controls = store.load_runtime_session(session.session_id).session.controls
    assert controls.activations == []
    assert controls.revision == 0


@pytest.mark.asyncio
async def test_controller_lifecycle_receives_session_kind_and_symmetric_release_payload(
    tmp_path,
) -> None:
    store = _store(tmp_path, "files")
    session = SessionRecord(
        root_session_id="ses_root",
        parent_session_id="ses_parent",
        session_kind="subagent",
        delegation_id="delegation_1",
    )
    store.create_session(session)
    calls: list[SessionControllerCall] = []

    async def lifecycle(call: SessionControllerCall) -> SessionControllerOutput:
        calls.append(call)
        return SessionControllerOutput()

    controller = SessionController(
        controller_id="mode",
        description="Own a generic mode.",
        claims=(SessionControlClaim(domain="dev.example.lifecycle"),),
        activate_handler=lifecycle,
        deactivate_handler=lifecycle,
        plugin_id="dev.example.lifecycle",
        plugin_class="user",
        release_id="release-lifecycle",
        package_digest="release-lifecycle",
        generation_id="generation-lifecycle",
        execution_contract_hash=_CONTRACT,
    )
    registry = SessionControllerRegistry()
    registry.replace_owner("lifecycle", (controller,))
    coordinator = SessionControlCoordinator(store)

    acquired = await coordinator.apply(
        AttributedSessionControlTransition(
            action="acquire",
            controller_id="mode",
            payload={"command": "start"},
            plugin_id="dev.example.lifecycle",
            generation_id="generation-lifecycle",
            execution_contract_hash=_CONTRACT,
        ),
        session_id=session.session_id,
        controllers=registry,
    )
    assert acquired.activation is not None
    released = await coordinator.apply(
        AttributedSessionControlTransition(
            action="release",
            activation_id=acquired.activation.activation_id,
            payload={"status": "complete", "report": "verified"},
            plugin_id="dev.example.lifecycle",
            generation_id="generation-lifecycle",
            execution_contract_hash=_CONTRACT,
        ),
        session_id=session.session_id,
        controllers=registry,
    )

    assert released.changed is True
    assert [call.session_kind for call in calls] == ["subagent", "subagent"]
    assert calls[0].payload == {"command": "start"}
    assert calls[1].payload == {"status": "complete", "report": "verified"}


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["files", "sqlite"])
async def test_replace_is_an_explicit_same_plugin_handoff(tmp_path, backend) -> None:
    store = _store(tmp_path, backend)
    session = SessionRecord()
    store.create_session(session)
    events: list[str] = []
    primary = _controller(
        "dev.example.modes",
        "primary",
        "dev.example.mode",
        events,
    )
    alternate = _controller(
        "dev.example.modes",
        "alternate",
        "dev.example.mode",
        events,
    )
    registry = SessionControllerRegistry()
    registry.replace_owner("modes", (primary, alternate))
    coordinator = SessionControlCoordinator(store)

    acquired = await coordinator.apply(
        _transition(
            "dev.example.modes",
            "generation-primary",
            "primary",
            "acquire",
        ),
        session_id=session.session_id,
        controllers=registry,
    )
    assert acquired.activation is not None

    replaced = await coordinator.apply(
        AttributedSessionControlTransition(
            action="replace",
            controller_id="alternate",
            replace_activation_ids=[acquired.activation.activation_id],
            plugin_id="dev.example.modes",
            generation_id="generation-alternate",
            execution_contract_hash=_CONTRACT,
        ),
        session_id=session.session_id,
        controllers=registry,
    )

    assert replaced.activation is not None
    assert replaced.activation.controller_local_id == "alternate"
    assert replaced.released_activation_ids == [acquired.activation.activation_id]
    assert "/session_controllers/primary:" in events[1]
    assert events[1].startswith("deactivate:")
    assert "/session_controllers/alternate:" in events[2]
    assert events[2].startswith("activate:")
    controls = store.load_session_record(session.session_id).controls
    assert [item.controller_local_id for item in controls.activations] == ["alternate"]


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["files", "sqlite"])
async def test_replace_can_rotate_the_same_controller_activation(tmp_path, backend) -> None:
    store = _store(tmp_path, backend)
    session = SessionRecord()
    store.create_session(session)
    calls = []

    async def lifecycle(call):
        calls.append(call)
        return SessionControllerOutput()

    controller = SessionController(
        controller_id="mode",
        description="Rotate one controller identity.",
        claims=(SessionControlClaim(domain="dev.example.rotating-mode"),),
        activate_handler=lifecycle,
        deactivate_handler=lifecycle,
        plugin_id="dev.example.rotating",
        plugin_class="user",
        release_id="release-rotating",
        package_digest="release-rotating",
        generation_id="generation-rotating",
        execution_contract_hash=_CONTRACT,
    )
    registry = SessionControllerRegistry()
    registry.replace_owner("rotating", (controller,))
    coordinator = SessionControlCoordinator(store)
    acquired = await coordinator.apply(
        AttributedSessionControlTransition(
            action="acquire",
            controller_id="mode",
            plugin_id="dev.example.rotating",
            generation_id="generation-rotating",
            execution_contract_hash=_CONTRACT,
        ),
        session_id=session.session_id,
        controllers=registry,
    )
    assert acquired.activation is not None

    replaced = await coordinator.apply(
        AttributedSessionControlTransition(
            action="replace",
            controller_id="mode",
            replace_activation_ids=[acquired.activation.activation_id],
            payload={"operation": "rotate"},
            plugin_id="dev.example.rotating",
            generation_id="generation-rotating",
            execution_contract_hash=_CONTRACT,
        ),
        session_id=session.session_id,
        controllers=registry,
    )

    assert replaced.activation is not None
    assert replaced.activation.activation_id != acquired.activation.activation_id
    assert replaced.released_activation_ids == [acquired.activation.activation_id]
    assert [call.action for call in calls] == ["activate", "deactivate", "activate"]
    assert calls[1].payload == {"operation": "rotate"}
    controls = store.load_session_record(session.session_id).controls
    assert [item.activation_id for item in controls.activations] == [
        replaced.activation.activation_id
    ]


@pytest.mark.asyncio
async def test_replace_cannot_take_over_another_plugin_activation(tmp_path) -> None:
    store = _store(tmp_path, "files")
    session = SessionRecord()
    store.create_session(session)
    events: list[str] = []
    owner = _controller(
        "dev.example.owner",
        "main",
        "dev.example.mode",
        events,
    )
    intruder = _controller(
        "dev.example.intruder",
        "main",
        "dev.example.mode",
        events,
    )
    registry = SessionControllerRegistry()
    registry.replace_owner("controllers", (owner, intruder))
    coordinator = SessionControlCoordinator(store)
    acquired = await coordinator.apply(
        _transition("dev.example.owner", "generation-main", "main", "acquire"),
        session_id=session.session_id,
        controllers=registry,
    )
    assert acquired.activation is not None

    with pytest.raises(SessionControlConflictError, match="cannot replace another plugin"):
        await coordinator.apply(
            AttributedSessionControlTransition(
                action="replace",
                controller_id="main",
                replace_activation_ids=[acquired.activation.activation_id],
                plugin_id="dev.example.intruder",
                generation_id="generation-main",
                execution_contract_hash=_CONTRACT,
            ),
            session_id=session.session_id,
            controllers=registry,
        )


@pytest.mark.parametrize("backend", ["files", "sqlite"])
@pytest.mark.parametrize("activation_order", ["ab", "ba"])
@pytest.mark.parametrize("release_order", ["ab", "ba"])
async def test_command_releases_both_parked_questions(
    tmp_path, backend, activation_order, release_order, monkeypatch
):
    store = _store(tmp_path, backend)
    session = SessionRecord()
    run = RunRecord(session_id=session.session_id, status="waiting_user")
    session.active_run_id = run.run_id
    session.status = "waiting_user"
    store.create_session(session)
    plugin = "dev.example.questions"
    coordinator = SessionControlCoordinator(store)
    controllers = SessionControllerRegistry()
    controllers.replace_owner(
        plugin,
        tuple(
            replace(_controller(plugin, name, f"{plugin}.{name}", []), generation_id="generation")
            for name in activation_order
        ),
    )
    calls = []
    for name in activation_order:
        result = await coordinator.apply(
            _transition(plugin, "generation", name, "acquire"),
            session_id=session.session_id,
            controllers=controllers,
        )
        activation = result.activation
        calls.append(
            ToolBatchCall(
                request=ToolCallRequest(id=name, name="Question"),
                status="waiting_user",
                input_request=ToolInputRequest(data=name),
                invocation=ToolInvocation(
                    session_id=session.session_id,
                    run_id=run.run_id,
                    turn_id="turn",
                    tool_call_id=name,
                    tool_name="Question",
                    interaction_controller_id=activation.controller_id,
                    interaction_activation_id=activation.activation_id,
                ),
            )
        )
    persist_tool_batch(
        store,
        run,
        ToolCallBatchRecord(
            turn_id="turn", assistant_message_id="msg", phase="awaiting_interaction", calls=calls
        ),
    )
    commands = PluginCommandRegistry()
    commands.register(
        PluginCommand(
            name="release",
            plugin_id=plugin,
            generation_id="generation",
            execution_contract_hash=_CONTRACT,
            handler=lambda request: PluginCommandResult(
                command_id=request.command_id,
                session_control_transitions=[
                    SessionControlTransitionRequest(action="release", controller_id=name)
                    for name in release_order
                ],
            ),
        )
    )
    events = []
    commit = store.commit_session

    def capture_events(request):
        committed = commit(request)
        events.extend(committed.events)
        return committed

    monkeypatch.setattr(store, "commit_session", capture_events)
    result = await execute_plugin_command(
        commands=commands,
        controllers=controllers,
        store=store,
        command_id=f"{plugin}:release",
        argument="",
        session_id=session.session_id,
        workspace=None,
    )
    receipts = result.data["session_controls"]
    assert len(receipts) == 2
    assert all(
        item["changed"] and item["data"]["cancelled_run_id"] == run.run_id for item in receipts
    )
    session = store.load_session_record(session.session_id)
    assert (
        not session.controls.activations
        and session.status == "idle"
        and session.active_run_id is None
    )
    run = store.load_run(session.session_id, run.run_id)
    batch = load_tool_batch(store, run)
    assert run.status == batch.phase == "aborted"
    for original, cancelled in zip(calls, batch.calls, strict=True):
        assert cancelled.status == "aborted"
        assert cancelled.result.structured == {
            "error_type": "SessionControlReleased",
            "controller_id": original.invocation.interaction_controller_id,
            "activation_id": original.invocation.interaction_activation_id,
        }
    assert sum(event.event_type == "run_aborted" for event in events) == 1
