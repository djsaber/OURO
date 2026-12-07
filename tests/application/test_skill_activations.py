from __future__ import annotations

import asyncio
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
from pydantic import ValidationError

from ouro.application.inputs.requests import UserInputRequest
from ouro.application.inputs.skills import resolve_user_activation
from ouro.application.resources import ResourceService
from ouro.application.runtime.service import RuntimeService
from ouro.config.queued_inputs import QueuedInputConfig
from ouro.core.adapter import RuntimeAdapter
from ouro.core.errors import PromptRejectedError, SkillActivationError
from ouro.core.input_content import InputFileReference, InputSkillReference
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
from ouro.resources import LocalResourceStore
from ouro.sessions.backends.files.store import LocalSessionStore
from ouro.sessions.backends.sqlite.store import SQLiteSessionStore
from ouro.skills import SkillCatalog, SkillDirectory, SkillLoader, SkillPackage
from ouro.tools import Tool, ToolDefinition, ToolInvocation, ToolRegistry, ToolResult
from tests.plugins.test_plugin_system import _write_native_plugin
from tests.run_facts import run_events
from tests.session_storage import session_connection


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
    skill_directory=None,
    queued_input_config=None,
    store=None,
    resources=None,
):
    store = store or LocalSessionStore(tmp_path / "sessions")
    store.initialize()
    return RuntimeService(
        store=store,
        resources=resources,
        adapter=RuntimeAdapter(
            provider,
            ModelMetadata(model_id="capture", provider_id="capture"),
        ),
        tools=ToolRegistry(),
        skill_directory=skill_directory
        or SkillDirectory(
            tmp_path,
            include_defaults=False,
            packages=tuple(
                SkillPackage(Path(skill.location).parent, skill.identity.scope)
                for skill in (metadata if isinstance(metadata, tuple) else (metadata,))
            ),
        ),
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
        SkillCatalog(skills=[metadata]),
        InputSkillReference(name="reviewer"),
    )

    assert activation.name == "reviewer"
    assert activation.instructions == (root / "SKILL.md").read_text(encoding="utf-8")
    assert "disable-model-invocation: true" in activation.instructions

    disabled = metadata.model_copy(update={"enabled": False})
    with pytest.raises(SkillActivationError) as disabled_error:
        resolve_user_activation(
            SkillCatalog(skills=[disabled]), InputSkillReference(name="reviewer")
        )
    assert disabled_error.value.code == "disabled_skill"

    with pytest.raises(SkillActivationError) as unknown_error:
        resolve_user_activation(SkillCatalog(), InputSkillReference(name="reviewer"))
    assert unknown_error.value.code == "unknown_skill"

    _write_skill(root, description="Changed after discovery.")
    changed = resolve_user_activation(
        SkillCatalog(skills=[metadata]), InputSkillReference(name="reviewer")
    )
    assert "Changed after discovery." in changed.instructions
    (root / "SKILL.md").unlink()
    with pytest.raises(SkillActivationError) as missing_error:
        resolve_user_activation(
            SkillCatalog(skills=[metadata]), InputSkillReference(name="reviewer")
        )
    assert missing_error.value.code == "unloadable_skill"


@pytest.mark.parametrize("valid", (False, True))
async def test_input_admission_uses_header_and_body_from_the_same_read(
    tmp_path, monkeypatch, valid
):
    from ouro.skills import loader

    root = tmp_path / "skills/reviewer"
    _write_skill(root)
    original = _metadata(root)
    read_document = loader.read_skill_document

    def replace_before_read(entry):
        _write_skill(
            root,
            name="renamed",
            description="New description" if valid else "",
            body="Updated body.",
        )
        return read_document(entry)

    monkeypatch.setattr(loader, "read_skill_document", replace_before_read)
    async with _runtime(tmp_path, CapturingProvider(), original) as runtime:
        request = UserInputRequest(
            prompt="",
            skill_invocations=(InputSkillReference(name=original.name, package=original.identity),),
        )
        if not valid:
            with pytest.raises(SkillActivationError, match="description"):
                await runtime.accept_user_input(request)
            assert not runtime.store.list_sessions()
            return
        receipt = await runtime.accept_user_input(request)
        (activation,) = runtime.store.load_input(
            receipt.session_id, request.input_id
        ).item.skill_activations
        assert activation.name == "renamed" and "Updated body." in activation.instructions
        assert activation.original_selection == request.skill_invocations[0]


def test_index_only_decode_the_header_but_explicit_activation_reads_the_body(tmp_path):
    source = tmp_path / "home" / "skills" / "review"
    source.mkdir(parents=True)
    document = b"---\r\nname: review\r\ndescription: Review files.\r\n---\r\n\xff"
    (source / "SKILL.md").write_bytes(document)
    _, catalog = SkillDirectory(tmp_path / "home").inspect(tmp_path, include_disabled=True)
    assert not catalog.diagnostics and [skill.name for skill in catalog.skills] == ["review"]
    with pytest.raises(SkillActivationError) as error:
        resolve_user_activation(catalog, InputSkillReference(name="review"))
    assert error.value.code == "unloadable_skill"


async def test_runtime_discovers_installed_updated_and_removed_skills_at_use_boundaries(tmp_path):
    skill_root = tmp_path / "skills"
    provider = CapturingProvider()
    runtime = _runtime(
        tmp_path, provider, (), skill_directory=RuntimeConfigurationResolver(tmp_path).skills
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
        home, provider, (), skill_directory=RuntimeConfigurationResolver(home).skills
    )
    try:
        first = await runtime.run("Start working")
        assert "<name>reviewer</name>" not in provider.system_prompts[-1]
        _write_skill(home / "skills" / "reviewer")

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
    provider = InstallingProvider()
    runtime = _runtime(
        home, provider, (), skill_directory=RuntimeConfigurationResolver(home).skills
    )

    def install(invocation, context):
        _write_skill(home / "skills" / "reviewer")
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
        (listed,) = (
            await app.configuration_changes(build_local_configuration(tmp_path)).skill_catalog()
        ).skills
        assert (listed.name, listed.location) == ("SKILL.md", skill.location)
        await runtime.run("", skill_invocations=(InputSkillReference(name="SKILL.md"),))
        assert provider.system_prompts[-1].count("<name>SKILL.md</name>") == 1
        assert "outdated" not in provider.system_prompts[-1]
        assert "Team instructions." in provider.calls[-1][-1].text_content
        with pytest.raises(SkillActivationError) as error:
            await runtime.run("", skill_invocations=(InputSkillReference(name=skill.location),))
        assert error.value.code == "unknown_skill"


async def test_equivalent_host_declarations_publish_one_selectable_package(tmp_path):
    package = tmp_path / "team/review"
    _write_skill(package)
    alias = package.parent / "../team/review"
    directory = SkillDirectory(
        tmp_path,
        include_defaults=False,
        packages=(
            SkillPackage(alias, "team"),
            SkillPackage(package, "team"),
        ),
    )
    async with _runtime(tmp_path, CapturingProvider(), (), skill_directory=directory) as runtime:
        (entry,) = await runtime.available_skills()
        assert entry.location == str(package / "SKILL.md")
        await runtime.run(
            "", skill_invocations=(InputSkillReference(name=entry.name, package=entry.identity),)
        )
        for path in (package, alias):
            _, catalog = directory.inspect(None, path=path, scope="team", include_disabled=True)
            assert catalog.skills == [entry] and not catalog.diagnostics


async def test_host_project_declarations_follow_the_session_and_effective_catalog(tmp_path):
    a, b = tmp_path / "A", tmp_path / "B"
    _write_skill(a / "custom/review", name="review")
    directory = SkillDirectory(
        tmp_path,
        packages=(SkillPackage(a / "custom/review", "embedded.project", source="workspace"),),
    )
    async with _runtime(tmp_path, CapturingProvider(), (), skill_directory=directory) as runtime:
        assert [s.name for s in await runtime.available_skills(str(a))] == ["review"]
        assert not await runtime.available_skills(str(b))
        assert not await runtime.available_skills(None)


async def test_reference_in_enabled_host_source_sharing_a_scope_with_disabled_root(tmp_path):
    _write_skill(tmp_path / "external/review", name="review")
    home = tmp_path / "home"
    directory = SkillDirectory(
        home, packages=(SkillPackage(tmp_path / "external/review", "ouro.user", origin="agents"),)
    )
    build_local_configuration(home).skills.policy(domains={"ouro": False})
    provider = CapturingProvider()
    async with _runtime(home, provider, (), skill_directory=directory) as runtime:
        (entry,) = await runtime.available_skills()
        await runtime.run(
            "", skill_invocations=(InputSkillReference(name=entry.name, package=entry.identity),)
        )
        assert entry.location in provider.system_prompts[-1]
        assert "Review the requested code carefully." in provider.calls[-1][-1].text_content


async def test_same_named_packages_reach_the_model_and_activate_by_location(tmp_path):
    home = tmp_path / "home"
    documents = {}
    for folder in ("team-review", "personal-review"):
        _write_skill(
            home / "skills" / folder,
            name="review",
            description=f"Use {folder}.",
            body=f"Follow {folder}.",
        )
        manifest = home / "skills" / folder / "SKILL.md"
        documents[str(manifest)] = manifest.read_text(encoding="utf-8")

    provider = CapturingProvider()
    runtime = _runtime(home, provider, (), skill_directory=SkillDirectory(home))
    configuration = build_local_configuration(home)
    team, personal = tuple(Path(path) for path in documents)
    async with LocalApplication.from_runtime(runtime, home=home) as app:
        management = app.configuration_changes(configuration)
        await runtime.run("Review my changes")
        prompt = provider.system_prompts[-1]
        catalog_xml = prompt.split("<available_skills>")[1].split("</available_skills>")[0]
        entries = ET.fromstring(f"<skills>{catalog_xml}</skills>")
        assert {
            (entry.findtext("name"), entry.findtext("description"), entry.findtext("location"))
            for entry in entries
        } == {("review", f"Use {Path(path).parent.name}.", path) for path in documents}
        assert "Follow team-review." not in prompt and "Follow personal-review." not in prompt

        team_identity = next(
            s.identity for s in (await management.skill_catalog()).skills if s.location == str(team)
        )
        await management.set_skill_enabled(team_identity, enabled=False)
        assert {
            item.location: item.enabled for item in (await management.skill_catalog()).skills
        } == {str(team): False, str(personal): True}
        await runtime.run("Review using the available instructions")
        assert (
            str(personal) in provider.system_prompts[-1]
            and str(team) not in provider.system_prompts[-1]
        )
        await management.set_skill_enabled(team_identity, enabled=True)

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
        _write_skill(team.parent, name="review", body="New team instructions.")
        assert "New team instructions." in team.read_text(encoding="utf-8")
        assert personal.read_text(encoding="utf-8") == documents[str(personal)]
        team.unlink()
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


@pytest.mark.parametrize("defaults", [True, False])
async def test_embedded_package_sources_can_supplement_or_replace_defaults(tmp_path, defaults):
    home = tmp_path / "home"
    package = tmp_path / "provided" / "review"
    _write_skill(home / "skills" / "review")
    _write_skill(package)
    directory = SkillDirectory(
        home, include_defaults=defaults, packages=(SkillPackage(package, "embedded"),)
    )
    runtime = _runtime(home, CapturingProvider(), (), skill_directory=directory)
    source = tmp_path / "plugin"
    _write_native_plugin(source, contributes={"skills": [{"id": "review", "path": "./review"}]})
    _write_skill(source / "review")
    async with LocalApplication.from_runtime(runtime, home=home) as app:
        app.plugins.install(source)
        await app.plugins.enable("dev.ouro.echo")
        scopes = {s.identity.scope for s in await runtime.available_skills()}
        assert scopes == (
            {"embedded", "ouro.user", "plugin:dev.ouro.echo"} if defaults else {"embedded"}
        )


@pytest.mark.parametrize("at_root", [False, True], ids=["folder", "root-document"])
async def test_plugin_tool_and_skill_preferences_survive_bad_document_and_upgrade(
    tmp_path, at_root
):
    home = tmp_path / "home"
    plugin_id = "dev.ouro.echo"
    folder = plugin_id if at_root else "review"
    relative = Path("SKILL.md") if at_root else Path("review/SKILL.md")
    _write_skill(home / "skills" / folder, name="review", description="User review.")

    def release(version, contribution):
        source = tmp_path / version
        _write_native_plugin(
            source,
            version=version,
            runtime={"kind": "python-inprocess", "entrypoint": "echo_plugin:create_plugin"},
            contributes={
                "tools": [{"id": "ping", "exposed_name": "echo__ping", "description": "Ping."}],
                "skills": [{"id": contribution, "path": "./" + relative.as_posix()}],
            },
        )
        (source / "echo_plugin.py").write_text(
            """from ouro.sdk.plugins.v8 import ContributionSet, ToolContribution
class Plugin:
    async def prepare(self):
        async def ping(call): return "pong"
        return ContributionSet(tools=[ToolContribution(
            id="ping", exposed_name="echo__ping", description="Ping.", handler=ping)])
    async def start(self): pass
    async def stop(self, reason, deadline): pass
def create_plugin(context): return Plugin()
""",
            encoding="utf-8",
        )
        return source

    provider = CapturingProvider()
    runtime = _runtime(home, provider, (), skill_directory=SkillDirectory(home))
    async with LocalApplication.from_runtime(runtime, home=home) as app:

        async def ping():
            with app.plugin_runtime.snapshot() as lease:
                result = await lease.tools.get("echo__ping").execute(
                    ToolInvocation(
                        session_id="test", run_id="test", tool_name="echo__ping", arguments={}
                    )
                )
                assert result.content == "pong"

        first = release("1.0.0", "review")
        _write_skill(first / "review" / "nested", name="nested")
        app.plugins.install(first)
        assert (await app.plugins.enable(plugin_id)).status == "active"
        manage = app.configuration_changes(build_local_configuration(home))
        broken = await manage.skill_catalog()
        assert [s.source for s in broken.skills] == ["user"]
        (issue,) = broken.diagnostics
        document = Path(issue.path)
        assert issue.code == "read_failed" and document.name == "SKILL.md"
        await ping()
        document.write_text("---\nname: review\n---\n", encoding="utf-8")
        (issue,) = (await manage.skill_catalog()).diagnostics
        assert issue.path == str(document) and issue.code == "missing_description"
        await ping()

        _write_skill(document.parent, name="review", description="Plugin first.")
        run = await runtime.run("Review")
        session = run.session.session_id
        _write_skill(document.parent, name="review", description="Plugin revised.")
        await runtime.run("Review again", session_id=session)
        assert "Plugin first." in provider.system_prompts[-2]
        assert "Plugin revised." not in provider.system_prompts[-2]
        assert "Plugin revised." in provider.system_prompts[-1]
        assert "Plugin first." not in provider.system_prompts[-1]
        fixed = await manage.skill_catalog()
        assert not fixed.diagnostics
        user, plugin = sorted(fixed.skills, key=lambda s: s.source == "plugin")
        assert user.identity.folder == plugin.identity.folder == folder
        await manage.set_skill_enabled(user.identity, enabled=False)
        assert [s.identity for s in await app.available_skills()] == [plugin.identity]
        await manage.set_skill_enabled(user.identity, enabled=True)
        await manage.set_skill_enabled(plugin.identity, enabled=False)
        assert [s.identity for s in await app.available_skills()] == [user.identity]
        await ping()
        await runtime.run("Review with enabled skills", session_id=session)
        assert "User review." in provider.system_prompts[-1]
        assert "Plugin revised." not in provider.system_prompts[-1]

        second = release("2.0.0", "renamed_contribution")
        _write_skill((second / relative).parent, name="review", description="Plugin v2.")
        upgrade = await app.plugins.update(plugin_id, second)
        await app.plugins.select(plugin_id, upgrade.package_digest)
        updated = next(s for s in (await manage.skill_catalog()).skills if s.source == "plugin")
        assert updated.location != plugin.location and updated.identity == plugin.identity
        assert updated.description == "Plugin v2." and not updated.enabled
        await ping()
        await app.plugins.disable(plugin_id)
        await app.plugins.enable(plugin_id)
        assert [s.identity for s in await app.available_skills()] == [user.identity]
        await manage.set_skill_enabled(updated.identity, enabled=True)
        await runtime.run(
            "Review with both",
            session_id=session,
            skill_invocations=(InputSkillReference(name=plugin.name, package=plugin.identity),),
        )
        assert updated.location != plugin.location
        assert "Plugin v2." in provider.calls[-1][-1].text_content
        with pytest.raises(SkillActivationError, match="Unknown skill"):
            await runtime.run(
                "",
                session_id=session,
                skill_invocations=(
                    InputSkillReference(name=plugin.name, location=plugin.location),
                ),
            )
        assert "Plugin v2." in provider.system_prompts[-1]
        await app.plugins.disable(plugin_id)
        await runtime.run("Review without the plugin", session_id=session)
        assert "User review." in provider.system_prompts[-1]
        assert "Plugin v2." not in provider.system_prompts[-1]


async def test_withdrawn_plugin_skill_leaves_accepted_instructions_in_the_session(tmp_path):
    home = tmp_path / "home"
    source = tmp_path / "plugin"
    _write_native_plugin(source, contributes={"skills": [{"id": "team", "path": "./team"}]})
    _write_skill(source / "team", name="review", body="Use the team checklist.")
    _write_skill(home / "skills" / "personal", name="review", body="Use personal notes.")
    provider = CapturingProvider()
    runtime = _runtime(
        home, provider, (), skill_directory=RuntimeConfigurationResolver(home).skills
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
    assert "<name>reviewer</name>" in provider.system_prompts[0]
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


@pytest.mark.parametrize("mode", ("follow_up", "steer"))
@pytest.mark.parametrize("store_type", (LocalSessionStore, SQLiteSessionStore))
async def test_retry_and_restore_use_accepted_packages_after_source_changes(
    tmp_path, mode, store_type
):
    home, project = tmp_path / "home", tmp_path / "project"
    user = home / "skills" / "review"
    team = project / ".ouro" / "skills" / "review"
    _write_skill(user, name="review", body="Personal review instructions.")
    _write_skill(team, name="review", body="Project draft instructions.")
    notes = project / "notes.txt"
    notes.write_text("File supplied with both packages.", encoding="utf-8")

    def open_runtime(provider):
        store = store_type(
            tmp_path / ("sessions" if store_type is LocalSessionStore else "sessions.db")
        )
        files = LocalResourceStore(home)
        files.initialize()
        return _runtime(
            home,
            provider,
            (),
            store=store,
            resources=ResourceService(store=files, sessions=store),
            skill_directory=SkillDirectory(home),
        )

    async with open_runtime(CapturingProvider()) as runtime:
        session = runtime.create_session(workspace=project)
        entries = sorted(await runtime.available_skills(session.workspace), key=lambda s: s.source)
        refs = tuple(
            InputSkillReference(name=s.name, package=s.identity, order=n * 2)
            for n, s in enumerate(entries)
        )
        file = InputFileReference(name=notes.name, path=str(notes), workspace=str(project), order=1)
        request = UserInputRequest(
            session_id=session.session_id,
            prompt="Review",
            queue_mode=mode,
            attachments=(file,),
            skill_invocations=refs,
        )
        _write_skill(team, name="review", body="Accepted project instructions.")
        documents = [(root / "SKILL.md").read_text(encoding="utf-8") for root in (user, team)]
        receipt = await runtime.accept_user_input(request)
        _write_skill(user, name="review", body="Later personal instructions.")
        build_local_configuration(home, workspace=project).skills.set_enabled(
            refs[0].package, enabled=False
        )
        (team / "SKILL.md").unlink()

    provider = CapturingProvider()
    async with open_runtime(provider) as restored:
        (pending,) = restored.pending_user_inputs(session.session_id)
        assert pending.skills == refs and pending.attachments == (file,)
        assert await restored.accept_user_input(request) == receipt
        ambiguous_retry = refs[0].model_copy(update={"package": None})
        with pytest.raises(ValueError, match="already bound"):
            await restored.accept_user_input(
                request.model_copy(update={"skill_invocations": (ambiguous_retry, refs[1])})
            )
        with pytest.raises(ValueError, match="already bound"):
            await restored.accept_user_input(
                request.model_copy(update={"skill_invocations": refs[::-1]})
            )
        await restored.continue_session(session_id=session.session_id)
        (messages,) = provider.calls
        assert sum("File supplied with both packages." in m.text_content for m in messages) == 1
        [body] = [m for m in messages if documents[0] in m.text_content]
        assert body.role == "user"
        assert body.text_content.index(documents[0]) < body.text_content.index(documents[1])
        for document in documents:
            assert sum(m.text_content.count(document) for m in messages) == 1
        assert "Later personal instructions." not in body.text_content
        assert "<available_skills>" not in provider.system_prompts[-1]
        delivered = await restored.accept_user_input(request)
        assert delivered.queue_id == receipt.queue_id and delivered.message_id
        assert not restored.pending_user_inputs(session.session_id)


@pytest.mark.parametrize("store_type", (LocalSessionStore, SQLiteSessionStore))
async def test_legacy_accepted_input_retries_and_delivers_without_the_package(tmp_path, store_type):
    database = tmp_path / ("sessions" if store_type is LocalSessionStore else "sessions.db")
    root = tmp_path / "skills" / "demo"
    _write_skill(root, name="demo", body="Instructions accepted by the old Host.")
    path = root / "SKILL.md"
    request = UserInputRequest(
        prompt="Use it", skill_invocations=(InputSkillReference(name="demo"),)
    )
    async with _runtime(
        tmp_path,
        CapturingProvider(),
        (),
        store=store_type(database),
        skill_directory=SkillDirectory(tmp_path),
    ) as runtime:
        receipt = await runtime.accept_user_input(request)
        with session_connection(runtime.store, receipt.session_id) as db:
            db.execute(
                "UPDATE inputs SET payload=json_remove(payload, "
                "'$.item.skill_activations[0].package', "
                "'$.item.skill_activations[0].original_selection') WHERE input_id=?",
                (request.input_id,),
            )
    path.unlink()
    provider = CapturingProvider()
    async with _runtime(tmp_path, provider, (), store=store_type(database)) as restored:
        [pending] = restored.pending_user_inputs(receipt.session_id)
        assert pending.skills == (InputSkillReference(name="demo", location=str(path)),)
        assert await restored.accept_user_input(request) == receipt
        await restored.continue_session(session_id=receipt.session_id)
        [body] = [
            m
            for m in provider.calls[-1]
            if "Instructions accepted by the old Host." in m.text_content
        ]
        assert body.role == "user"
        [old_message] = [
            m
            for m in restored.store.load_session(receipt.session_id).messages
            if m.skill_activations
        ]
        assert old_message.skill_activations[0].reference() == pending.skills[0]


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
