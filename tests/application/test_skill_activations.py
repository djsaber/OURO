from __future__ import annotations

import asyncio
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
from pydantic import ValidationError

from ouro.application.inputs.requests import UserInputRequest
from ouro.application.inputs.skills import (
    compacted_skill_messages,
    resolve_user_activation,
)
from ouro.application.runtime.service import RuntimeService
from ouro.config.queued_inputs import QueuedInputConfig
from ouro.core.adapter import RuntimeAdapter
from ouro.core.errors import PromptRejectedError, SkillActivationError
from ouro.core.input_content import InputSkillReference
from ouro.core.messages import ModelMessage, SkillActivationContent
from ouro.core.prompt_policies import (
    PromptPolicyCall,
    PromptPolicyDecision,
    PromptPolicyRegistration,
    PromptPolicyRegistry,
)
from ouro.core.provider import ModelMetadata, ProviderStreamEvent
from ouro.local_application import LocalApplication
from ouro.local_configuration import RuntimeConfigurationResolver, build_local_configuration
from ouro.sessions.backends.files.store import LocalSessionStore
from ouro.skills import SkillDirectory, SkillLoader, SkillManager
from ouro.skills.models import skills_by_location
from ouro.tools import Tool, ToolDefinition, ToolRegistry, ToolResult
from tests.plugins.test_plugin_system import _write_native_plugin
from tests.run_facts import run_events


class CapturingProvider:
    provider_id = "capture"

    def __init__(self, *, block_first: bool = False) -> None:
        self.block_first = block_first
        self.calls: list[list[ModelMessage]] = []
        self.system_prompts: list[str] = []
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def stream(self, *, model, system_prompt="", messages, tools=None, request_context=None):
        del model, tools
        self.calls.append(list(messages))
        self.system_prompts.append(system_prompt)
        if self.block_first and len(self.calls) == 1:
            self.started.set()
            await self.release.wait()
        yield ProviderStreamEvent(type="text_delta", text="done")
        yield ProviderStreamEvent(type="done")


def _write_skill(
    root: Path,
    *,
    name: str = "reviewer",
    description: str = "Review source code.",
    body: str = "Review the requested code carefully.",
    extra_frontmatter: str = "",
) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "SKILL.md").write_text(
        f"""---
name: {name}
description: {description}
{extra_frontmatter}---
{body}
""",
        encoding="utf-8",
    )


def _metadata(root: Path):
    return SkillLoader(root.parent).load_metadata()[0]


def _runtime(
    tmp_path: Path,
    provider: CapturingProvider,
    metadata,
    *,
    policies=None,
    skill_catalog_resolver=None,
    queued_input_config=None,
):
    store = LocalSessionStore(tmp_path / "sessions")
    store.initialize()
    return RuntimeService(
        store=store,
        adapter=RuntimeAdapter(
            provider,
            ModelMetadata(model_id="capture", provider_id="capture"),
        ),
        tools=ToolRegistry(),
        skills=metadata if isinstance(metadata, tuple) else (metadata,),
        skill_catalog_resolver=skill_catalog_resolver,
        prompt_policies=policies,
        queued_input_config=queued_input_config,
    )


@pytest.mark.parametrize(("first", "second"), [(0, 4), (2, 1)])
def test_user_input_rejects_skill_positions_that_cannot_be_restored(first, second):
    with pytest.raises(ValidationError, match="skill positions"):
        UserInputRequest(
            prompt="abc",
            skill_invocations=(
                InputSkillReference(name="reviewer", text_offset=first),
                InputSkillReference(name="writer", text_offset=second),
            ),
        )


def test_skill_activation_service_respects_selection_and_reads_current_content(
    tmp_path,
) -> None:
    root = tmp_path / "skills" / "reviewer"
    _write_skill(root, extra_frontmatter="disable-model-invocation: true\n")
    metadata = _metadata(root)

    activation = resolve_user_activation(
        skills_by_location((metadata,)),
        InputSkillReference(name="reviewer"),
    )

    assert activation.name == "reviewer"
    assert activation.instructions == (root / "SKILL.md").read_text(encoding="utf-8")
    assert metadata.disable_model_invocation is True

    disabled = metadata.model_copy(update={"enabled": False})
    with pytest.raises(SkillActivationError) as disabled_error:
        resolve_user_activation(
            skills_by_location((disabled,)), InputSkillReference(name="reviewer")
        )
    assert disabled_error.value.code == "disabled_skill"

    internal = metadata.model_copy(update={"user_invocable": False})
    with pytest.raises(SkillActivationError) as internal_error:
        resolve_user_activation(
            skills_by_location((internal,)), InputSkillReference(name="reviewer")
        )
    assert internal_error.value.code == "not_user_invocable"

    with pytest.raises(SkillActivationError) as unknown_error:
        resolve_user_activation({}, InputSkillReference(name="reviewer"))
    assert unknown_error.value.code == "unknown_skill"

    _write_skill(root, description="Changed after discovery.")
    changed = resolve_user_activation(
        skills_by_location((metadata,)), InputSkillReference(name="reviewer")
    )
    assert "Changed after discovery." in changed.instructions
    (root / "SKILL.md").unlink()
    with pytest.raises(SkillActivationError) as missing_error:
        resolve_user_activation(
            skills_by_location((metadata,)), InputSkillReference(name="reviewer")
        )
    assert missing_error.value.code == "unloadable_skill"


def test_install_and_index_only_decode_the_header_but_explicit_activation_reads_the_body(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    document = b"---\r\nname: review\r\ndescription: Review files.\r\n---\r\n\xff"
    (source / "SKILL.md").write_bytes(document)
    manager = SkillManager(tmp_path / "home", cwd=tmp_path)
    (package,) = manager.install(str(source)).skills
    assert Path(package.location).read_bytes() == document
    catalog = manager.catalog()
    assert not catalog.diagnostics and [skill.name for skill in catalog.skills] == ["review"]
    with pytest.raises(SkillActivationError) as error:
        resolve_user_activation(
            skills_by_location(catalog.skills), InputSkillReference(name="review")
        )
    assert error.value.code == "unloadable_skill"


async def test_runtime_discovers_installed_updated_and_removed_skills_at_use_boundaries(tmp_path):
    skill_root = tmp_path / "skills"
    provider = CapturingProvider()
    runtime = _runtime(
        tmp_path, provider, (), skill_catalog_resolver=RuntimeConfigurationResolver(tmp_path).skills
    )
    try:
        assert await runtime.available_skills() == ()
        root = skill_root / "reviewer"
        _write_skill(root)
        assert [item.name for item in await runtime.available_skills()] == ["reviewer"]
        _write_skill(root, description="Current description.", body="Current instructions.")
        result = await runtime.run("", skill_invocations=(InputSkillReference(name="reviewer"),))
        assert "Current description." in provider.calls[-1][-1].text_content
        assert "Current instructions." in provider.calls[-1][-1].text_content

        (root / "SKILL.md").unlink()
        assert await runtime.available_skills() == ()
        with pytest.raises(SkillActivationError) as missing:
            await runtime.run("", skill_invocations=(InputSkillReference(name="reviewer"),))
        assert missing.value.code == "unknown_skill"
        await runtime.run("next", session_id=result.session.session_id)
        assert "<name>reviewer</name>" not in provider.system_prompts[-1]
    finally:
        await runtime.close()


async def test_natural_language_turn_sees_skills_installed_during_the_session(tmp_path):
    provider = CapturingProvider()
    home = tmp_path / "home"
    runtime = _runtime(
        home, provider, (), skill_catalog_resolver=RuntimeConfigurationResolver(home).skills
    )
    try:
        first = await runtime.run("Start working")
        assert "<name>reviewer</name>" not in provider.system_prompts[-1]
        source = tmp_path / "reviewer"
        _write_skill(source)
        SkillManager(home).install(str(source))

        await runtime.run("Review this project", session_id=first.session.session_id)

        prompt = provider.system_prompts[-1]
        assert "<name>reviewer</name>" in prompt
        assert "Review source code." in prompt
        assert str(home / "skills" / "reviewer" / "SKILL.md") in prompt
        _write_skill(home / "skills" / "reviewer", description="Review the current project.")
        await runtime.run("Continue reviewing", session_id=first.session.session_id)
        assert "Review the current project." in provider.system_prompts[-1]
        assert "Review source code." not in provider.system_prompts[-1]
    finally:
        await runtime.close()


async def test_model_request_after_install_tool_sees_the_new_skill(tmp_path):
    class InstallingProvider(CapturingProvider):
        async def stream(
            self, *, model, system_prompt="", messages, tools=None, request_context=None
        ):
            self.calls.append(list(messages))
            self.system_prompts.append(system_prompt)
            if len(self.calls) == 1:
                yield ProviderStreamEvent.from_tool_call(
                    {"id": "install_1", "name": "InstallSkill", "arguments": {}}
                )
            else:
                yield ProviderStreamEvent(type="text_delta", text="Installed skill is available.")
            yield ProviderStreamEvent(type="done")

    home = tmp_path / "home"
    source = tmp_path / "reviewer"
    _write_skill(source)
    provider = InstallingProvider()
    runtime = _runtime(
        home, provider, (), skill_catalog_resolver=RuntimeConfigurationResolver(home).skills
    )

    def install(invocation, context):
        SkillManager(home).install(str(source))
        return ToolResult(
            tool_call_id=invocation.tool_call_id,
            tool_name=invocation.tool_name,
            content="Installed reviewer.",
        )

    runtime.tools.register(
        Tool(
            definition=ToolDefinition(
                name="InstallSkill", description="Install a skill.", permission_mode="auto"
            ),
            handler=install,
        )
    )
    try:
        result = await runtime.run("Install the reviewer skill and use it")
        assert result.run.status == "completed"
        assert len(provider.system_prompts) == 2
        assert "<name>reviewer</name>" not in provider.system_prompts[0]
        assert "<name>reviewer</name>" in provider.system_prompts[1]
    finally:
        await runtime.close()


async def test_embedded_host_selects_a_literal_name_and_publishes_one_entry_per_location(tmp_path):
    folder = tmp_path / "skills" / "team"
    _write_skill(folder, name="SKILL.md", body="Team instructions.")
    skill = _metadata(folder)
    previous = skill.model_copy(update={"name": "outdated"})
    provider = CapturingProvider()
    runtime = _runtime(tmp_path, provider, (previous, skill))
    async with LocalApplication.from_runtime(runtime, home=tmp_path) as app:
        assert await runtime.available_skills() == (skill,)
        (listed,) = (await app.skill_catalog(build_local_configuration(tmp_path))).skills
        assert (listed.name, listed.location, listed.can_toggle) == (
            "SKILL.md",
            skill.location,
            False,
        )
        await runtime.run("", skill_invocations=(InputSkillReference(name="SKILL.md"),))
        assert provider.system_prompts[-1].count("<name>SKILL.md</name>") == 1
        assert "outdated" not in provider.system_prompts[-1]
        assert "Team instructions." in provider.calls[-1][-1].text_content
        with pytest.raises(SkillActivationError) as error:
            await runtime.run("", skill_invocations=(InputSkillReference(name=skill.location),))
        assert error.value.code == "unknown_skill"


async def test_same_named_installs_reach_the_model_and_activate_by_location(tmp_path):
    source = tmp_path / "collection"
    home = tmp_path / "home"
    documents = {}
    for folder in ("team-review", "personal-review"):
        _write_skill(
            source / folder, name="review", description=f"Use {folder}.", body=f"Follow {folder}."
        )
        manifest = home / "skills" / folder / "SKILL.md"
        documents[str(manifest)] = (source / folder / "SKILL.md").read_text(encoding="utf-8")

    provider = CapturingProvider()
    runtime = _runtime(home, provider, (), skill_catalog_resolver=SkillDirectory(home))
    configuration = build_local_configuration(home)
    team, personal = tuple(Path(path) for path in documents)
    async with LocalApplication.from_runtime(runtime, home=home) as app:
        management = app.configuration_changes(configuration)
        installed = configuration.install_skills(str(source), install_all=True)
        assert len(installed.skills) == 2 and not installed.diagnostics
        await runtime.run("Review my changes")
        prompt = provider.system_prompts[-1]
        catalog_xml = prompt.split("<available_skills>")[1].split("</available_skills>")[0]
        entries = ET.fromstring(f"<skills>{catalog_xml}</skills>")
        assert {
            (entry.findtext("name"), entry.findtext("description"), entry.findtext("location"))
            for entry in entries
        } == {("review", f"Use {Path(path).parent.name}.", path) for path in documents}
        assert "Follow team-review." not in prompt and "Follow personal-review." not in prompt

        await management.set_skill_enabled(str(team), enabled=False)
        assert {
            item.location: item.enabled for item in (await management.skill_catalog()).skills
        } == {str(team): False, str(personal): True}
        await runtime.run("Review using the available instructions")
        assert (
            str(personal) in provider.system_prompts[-1]
            and str(team) not in provider.system_prompts[-1]
        )
        await management.set_skill_enabled(str(team), enabled=True)

        with pytest.raises(SkillActivationError, match="ambiguous") as error:
            await runtime.run("", skill_invocations=(InputSkillReference(name="review"),))
        assert error.value.code == "ambiguous_skill"
        refs = tuple(InputSkillReference(name="review", location=path) for path in documents)
        result = await runtime.run("", skill_invocations=refs, input_id="chosen-reviews")
        messages = runtime.store.load_session(result.session.session_id).messages
        message = next(item for item in messages if item.skill_activations)
        assert [(item.location, item.instructions) for item in message.skill_activations] == list(
            documents.items()
        )
        retried = tuple(
            ref.model_copy(update={"location": f"{Path(ref.location).parent}/./SKILL.md"})
            for ref in refs
        )
        await runtime.run(
            "",
            session_id=result.session.session_id,
            input_id="chosen-reviews",
            skill_invocations=retried,
        )
        with pytest.raises(ValueError, match="already bound to another input"):
            await runtime.run(
                "",
                session_id=result.session.session_id,
                input_id="chosen-reviews",
                skill_invocations=refs[::-1],
            )
        _write_skill(source / team.parent.name, name="review", body="New team instructions.")
        configuration.update_skill(str(team))
        assert "New team instructions." in team.read_text(encoding="utf-8")
        assert personal.read_text(encoding="utf-8") == documents[str(personal)]
        configuration.remove_skill(str(team))
        with pytest.raises(SkillActivationError) as missing:
            await runtime.run("", skill_invocations=refs[:1])
        assert missing.value.code == "unknown_skill"

    restored_provider = CapturingProvider()
    restored = _runtime(home, restored_provider, ())
    async with LocalApplication.from_runtime(restored, home=home):
        await restored.run("Continue.", session_id=result.session.session_id)
        history = "\n".join(message.text_content for message in restored_provider.calls[-1])
        assert all(original in history for original in documents.values())
        assert "New team instructions." not in history


async def test_withdrawn_plugin_skill_leaves_accepted_instructions_in_the_session(tmp_path):
    home = tmp_path / "home"
    source = tmp_path / "plugin"
    _write_native_plugin(source, contributes={"skills": [{"id": "team", "path": "./team"}]})
    _write_skill(source / "team", name="review", body="Use the team checklist.")
    _write_skill(home / "skills" / "personal", name="review", body="Use personal notes.")
    provider = CapturingProvider()
    runtime = _runtime(
        home, provider, (), skill_catalog_resolver=RuntimeConfigurationResolver(home).skills
    )
    async with LocalApplication.from_runtime(runtime, home=home) as app:
        app.plugins.install(source)
        await app.plugins.enable("dev.ouro.echo")
        local, plugin = sorted(
            await app.available_skills(), key=lambda skill: skill.source == "plugin"
        )
        ref = InputSkillReference(name="review", location=plugin.location)
        accepted = await runtime.run("", skill_invocations=(ref,))
        await app.plugins.disable("dev.ouro.echo")
        await runtime.run("Continue the review.", session_id=accepted.session.session_id)
        assert (
            local.location in provider.system_prompts[-1]
            and plugin.location not in provider.system_prompts[-1]
        )
        assert any("Use the team checklist." in msg.text_content for msg in provider.calls[-1])
        with pytest.raises(SkillActivationError) as error:
            await runtime.run("", skill_invocations=(ref,))
        assert error.value.code == "unknown_skill"


@pytest.mark.asyncio
async def test_runtime_persists_typed_user_activation_and_exposes_it_to_prompt_policy(
    tmp_path,
) -> None:
    root = tmp_path / "skills" / "reviewer"
    _write_skill(root, extra_frontmatter="disable-model-invocation: true\n")
    metadata = _metadata(root)
    provider = CapturingProvider()
    policy_calls: list[PromptPolicyCall] = []
    policies = PromptPolicyRegistry()

    def allow(call: PromptPolicyCall) -> PromptPolicyDecision:
        policy_calls.append(call)
        return PromptPolicyDecision()

    policies.register(PromptPolicyRegistration("test", "capture", allow))
    runtime = _runtime(tmp_path, provider, metadata, policies=policies)

    result = await runtime.run(
        "Review this change",
        skill_invocations=(InputSkillReference(name="reviewer"),),
    )

    assert result.run.status == "completed"
    assert "<name>reviewer</name>" not in provider.system_prompts[0]
    provider_user = provider.calls[0][-1]
    assert provider_user.role == "user"
    assert "Review the requested code carefully." in provider_user.text_content
    assert provider_user.text_content.endswith("Review this change")
    snapshot = runtime.store.load_session(result.session.session_id)
    user_message = snapshot.messages[0]
    assert user_message.role == "user"
    assert user_message.text_content == "Review this change"
    assert isinstance(user_message.content[0], SkillActivationContent)
    assert user_message.skill_activations[0].name == "reviewer"
    assert user_message.skill_activations[0].location == str(root / "SKILL.md")
    assert user_message.skill_activations[0].base_directory == str(root)
    assert policy_calls[0].skill_activation is not None
    assert policy_calls[0].skill_activation.name == "reviewer"
    assert policy_calls[0].skill_activation.location == str(root / "SKILL.md")
    serialized_events = "\n".join(
        event.model_dump_json() for event in run_events(runtime.store, result)
    )
    assert "reviewer" in serialized_events
    assert "Review the requested code carefully." not in serialized_events


@pytest.mark.asyncio
async def test_runtime_allows_argumentless_skill_and_uses_skill_title(tmp_path) -> None:
    root = tmp_path / "skills" / "reviewer"
    _write_skill(root)
    metadata = _metadata(root)
    provider = CapturingProvider()
    runtime = _runtime(tmp_path, provider, metadata)

    result = await runtime.run("", skill_invocations=(InputSkillReference(name="reviewer"),))

    assert result.session.title == "Skill: reviewer"
    assert "Review the requested code carefully." in provider.calls[0][-1].text_content
    snapshot = runtime.store.load_session(result.session.session_id)
    assert snapshot.messages[0].text_content == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ("follow_up", "steer"))
async def test_queued_skill_activation_uses_the_instructions_frozen_at_acceptance(
    tmp_path, mode
) -> None:
    root = tmp_path / "skills" / "reviewer"
    _write_skill(root, body="Original queued instructions.")
    original_document = (root / "SKILL.md").read_text(encoding="utf-8")
    metadata = _metadata(root)
    provider = CapturingProvider(block_first=True)
    runtime = _runtime(tmp_path, provider, metadata)
    session = runtime.create_session(title="Queue skill")

    active = asyncio.create_task(runtime.run("First task", session_id=session.session_id))
    await provider.started.wait()
    queued = await runtime.run(
        "",
        session_id=session.session_id,
        skill_invocations=(InputSkillReference(name="reviewer"),),
        queue_mode=mode,
    )
    pending = runtime.pending_user_inputs(session.session_id)
    assert len(pending) == 1
    assert [item.name for item in pending[0].skills] == ["reviewer"]
    _write_skill(root, body="Changed after queue acceptance.")
    provider.release.set()
    await active

    assert any(
        event.event_type
        == ("follow_up_input_queued" if mode == "follow_up" else "steering_input_queued")
        for event in run_events(runtime.store, queued)
    )
    assert len(provider.calls) == 2
    second_input = provider.calls[1][-1].text_content
    assert "Original queued instructions." in second_input
    assert "Changed after queue acceptance." not in second_input
    snapshot = runtime.store.load_session(session.session_id)
    activation_messages = [message for message in snapshot.messages if message.skill_activations]
    assert len(activation_messages) == 1
    assert activation_messages[0].skill_activations[0].instructions == original_document
    assert len(snapshot.runs) == (2 if mode == "follow_up" else 1)


@pytest.mark.parametrize("reject_second", (False, True))
async def test_multiple_skills_are_accepted_as_one_input_after_all_policies_allow(
    tmp_path, reject_second
):
    for name in ("reviewer", "writer"):
        _write_skill(tmp_path / "skills" / name, name=name, body=f"Instructions for {name}.")
    metadata = tuple(SkillLoader(tmp_path / "skills").load_metadata())
    provider = CapturingProvider()
    policies = PromptPolicyRegistry()
    seen = []

    def review(call):
        seen.append(call.skill_activation.name)
        if reject_second and call.skill_activation.name == "writer":
            return PromptPolicyDecision(action="deny", reason="Writer unavailable")
        return PromptPolicyDecision()

    policies.register(PromptPolicyRegistration("test", "review", review))
    runtime = _runtime(tmp_path, provider, metadata, policies=policies)
    invocations = tuple(InputSkillReference(name=item.name) for item in metadata)
    if reject_second:
        with pytest.raises(PromptRejectedError, match="Writer unavailable"):
            await runtime.run("", skill_invocations=invocations)
        assert not provider.calls
        assert not runtime.store.list_sessions()
    else:
        result = await runtime.run("", skill_invocations=invocations)
        messages = runtime.store.load_session(result.session.session_id).messages
        inputs = [item for item in messages if item.role == "user"]
        assert len(inputs) == 1
        assert [item.name for item in inputs[0].skill_activations] == ["reviewer", "writer"]
        for name in ("reviewer", "writer"):
            assert provider.calls[0][-1].text_content.count(f"Instructions for {name}.") == 1
        assert compacted_skill_messages(inputs) == [
            ModelMessage.text(role="user", text=provider.calls[0][-1].text_content)
        ]
    assert seen == ["reviewer", "writer"]


@pytest.mark.parametrize("mode", ("follow_up", "steer"))
@pytest.mark.parametrize("consumption_mode", ("one_by_one", "all_at_once"))
async def test_queued_skills_and_text_share_consumption_boundaries(
    tmp_path, mode, consumption_mode
):
    originals = []
    for name in ("reviewer", "writer"):
        _write_skill(tmp_path / "skills" / name, name=name, body=f"Original {name}.")
        originals.append((tmp_path / "skills" / name / "SKILL.md").read_text(encoding="utf-8"))
    provider = CapturingProvider(block_first=True)
    runtime = _runtime(
        tmp_path,
        provider,
        tuple(SkillLoader(tmp_path / "skills").load_metadata()),
        queued_input_config=QueuedInputConfig(consumption_mode=consumption_mode),
    )
    session = runtime.create_session(title="Multi skill queue")
    active = asyncio.create_task(runtime.run("First task", session_id=session.session_id))
    try:
        await asyncio.wait_for(provider.started.wait(), timeout=5)
        await runtime.accept_user_input(
            UserInputRequest(
                prompt="",
                session_id=session.session_id,
                queue_mode=mode,
                skill_invocations=(
                    InputSkillReference(name="reviewer"),
                    InputSkillReference(name="writer"),
                ),
            )
        )
        await runtime.accept_user_input(
            UserInputRequest(prompt="Then explain.", session_id=session.session_id, queue_mode=mode)
        )
        pending = runtime.pending_user_inputs(session.session_id)
        assert len(pending) == 2
        assert [item.name for item in pending[0].skills] == ["reviewer", "writer"]
        for name in ("reviewer", "writer"):
            _write_skill(tmp_path / "skills" / name, name=name, body=f"Changed {name}.")
    finally:
        provider.release.set()
        await active
    snapshot = runtime.store.load_session(session.session_id)
    activated = [item for item in snapshot.messages if item.skill_activations]
    assert len(activated) == 1
    assert [item.instructions for item in activated[0].skill_activations] == originals
    expected_calls = 2 if consumption_mode == "all_at_once" else 3
    assert len(provider.calls) == expected_calls
    assert len(snapshot.runs) == (expected_calls if mode == "follow_up" else 1)
    inputs = [item for item in snapshot.messages if item.role == "user"]
    assert [item.text_content for item in inputs] == ["First task", "", "Then explain."]
    assert inputs[1].input_id != inputs[2].input_id
    assert not snapshot.session.pending_input_ids
