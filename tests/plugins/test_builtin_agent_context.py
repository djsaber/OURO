from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from ouro.adapters.plugins.instructions import (
    AgentInstructionError,
    AgentInstructionLoader,
    render_agent_instructions,
)
from ouro.bootstrap import build_engine
from ouro.builtin_plugins.agent_context.plugin import RuntimeFacts, system_information
from ouro.kernel.provider_input import provider_message
from ouro.kernel.session import QueuedInput
from ouro.providers.anthropic_messages.codec import messages_to_anthropic_messages
from ouro.providers.openai_chat_completions.codec import messages_to_chat_completions
from ouro.providers.openai_responses.codec import responses_input
from ouro.serialization.messages import ModelMessage
from tests.app.support import Script
from tests.app.test_engine import reply
from tests.app.test_engine_extensions import session


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    root = tmp_path / "workspace"
    (root / ".git").mkdir(parents=True)
    return root


def test_system_information_changes_only_at_the_local_day_boundary():
    day = datetime(2026, 7, 31, tzinfo=timezone(timedelta(hours=8), name="CST"))
    facts = RuntimeFacts(
        "Test OS <1>", "test64", "OURO test; CPython test", "/bin/test & tools", "UTF-8", "POSIX"
    )
    expected = (
        "System platform: Test OS <1>\n"
        "Architecture: test64\n"
        "Runtime environment: OURO test; CPython test\n"
        "Current date: 2026-07-31\n"
        "Time zone: CST (UTC+08:00)\n"
        "Workspace: /work & project\n"
        "Environment default shell: /bin/test & tools\n"
        "Path style: POSIX\n"
        "System preferred encoding: UTF-8\n"
        "Command tools may use a different shell or encoding; follow their descriptions."
    )
    assert system_information(facts, "/work & project", day) == expected
    assert system_information(facts, "/work & project", day.replace(hour=23, minute=59)) == expected
    assert system_information(
        facts, "/work & project", day + timedelta(days=1)
    ) == expected.replace("2026-07-31", "2026-08-01")


def test_instruction_loader_merges_user_and_project_documents_from_broad_to_specific(
    tmp_path: Path,
) -> None:
    ouro_home = tmp_path / "ouro-home"
    user_home = tmp_path / "profile"
    project = tmp_path / "project"
    workspace = project / "packages" / "api"
    (project / ".git").mkdir(parents=True)
    workspace.mkdir(parents=True)
    documents = (
        (user_home / ".agents" / "AGENTS.md", "shared user"),
        (ouro_home / "AGENTS.md", "ouro user"),
        (project / "AGENTS.md", "project root"),
        (project / "packages" / "AGENTS.md", "package"),
        (workspace / "AGENTS.md", "workspace"),
    )
    for path, content in documents:
        _write(path, content)

    loaded = AgentInstructionLoader(
        ouro_home=ouro_home,
        user_home=user_home,
    ).load(workspace)

    assert [document.content for document in loaded] == [
        "shared user",
        "ouro user",
        "project root",
        "package",
        "workspace",
    ]
    assert [document.scope for document in loaded] == [
        "user",
        "user",
        "project",
        "project",
        "project",
    ]
    rendered = render_agent_instructions(loaded)
    positions = [rendered.index(f"\n\n{content}") for _, content in documents]
    assert positions == sorted(positions)
    assert "later and more specific source takes precedence" in rendered


def test_instruction_loader_uses_workspace_as_boundary_without_git_repository(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The test runner's own temporary directory may live inside a Git checkout.
    exists = Path.exists
    monkeypatch.setattr(Path, "exists", lambda path: path.name != ".git" and exists(path))
    parent = tmp_path / "parent"
    workspace = parent / "workspace"
    workspace.mkdir(parents=True)
    _write(parent / "AGENTS.md", "outside")
    _write(workspace / "AGENTS.md", "inside")

    loaded = AgentInstructionLoader(
        ouro_home=tmp_path / "home",
        user_home=tmp_path / "profile",
    ).load(workspace)

    assert [document.content for document in loaded] == ["inside"]


def test_instruction_loader_ignores_product_specific_and_memory_documents(
    tmp_path: Path, workspace: Path
) -> None:
    _write(workspace / "CLAUDE.md", "claude")
    _write(workspace / "GEMINI.md", "gemini")
    _write(workspace / "MEMORY.md", "memory")
    _write(workspace / "SKILL.md", "skill")

    loaded = AgentInstructionLoader(
        ouro_home=tmp_path / "home",
        user_home=tmp_path / "profile",
    ).load(workspace)

    assert loaded == ()


def test_instruction_loader_reloads_documents_for_each_request(
    tmp_path: Path, workspace: Path
) -> None:
    document = workspace / "AGENTS.md"
    _write(document, "version one")
    loader = AgentInstructionLoader(
        ouro_home=tmp_path / "home",
        user_home=tmp_path / "profile",
    )

    first = loader.load(workspace)
    document.write_text("version two", encoding="utf-8")
    second = loader.load(workspace)

    assert [doc.content for doc in first] == ["version one"]
    assert [doc.content for doc in second] == ["version two"]


def test_default_ouro_home_uses_the_real_profile_for_shared_instructions() -> None:
    loader = AgentInstructionLoader(ouro_home=Path.home() / ".ouro")

    assert loader.user_home == Path.home().resolve()


def test_instruction_loader_rejects_invalid_encoding_and_combined_size(
    tmp_path: Path, workspace: Path
) -> None:
    document = workspace / "AGENTS.md"
    document.write_bytes(b"\xff")
    loader = AgentInstructionLoader(
        ouro_home=tmp_path / "home",
        user_home=tmp_path / "profile",
        max_bytes=8,
    )

    with pytest.raises(AgentInstructionError, match="must be UTF-8"):
        loader.load(workspace)

    _write(tmp_path / "home" / "AGENTS.md", "home")
    document.write_text("cafe", encoding="utf-8")
    assert [doc.content for doc in loader.load(workspace)] == ["home", "cafe"]
    document.write_text("café", encoding="utf-8")
    with pytest.raises(AgentInstructionError, match="exceeds 8 bytes"):
        loader.load(workspace)


async def test_empty_workspace_receives_nested_discovery_guidance_and_runtime_facts(
    tmp_path, workspace, monkeypatch
):
    monkeypatch.chdir(workspace)
    provider = Script(reply("Ready."))
    async with build_engine(tmp_path / "home", providers={"default": lambda _: provider}) as engine:
        await session(engine, "Inspect the environment.")
        assert (await engine.serve_one()).status == "completed"
    prompt = provider.requests[0].system_prompt
    assert "check for a more specific AGENTS.md" in prompt
    assert f"Workspace: {workspace}" in prompt


async def test_agent_instructions_and_runtime_facts_reach_all_three_wire_protocols(
    tmp_path, workspace
):
    home = tmp_path / "home"
    _write(home / "AGENTS.md", "Always validate the final result.")
    _write(workspace / "AGENTS.md", "Run the workspace tests.")
    provider = Script(reply("Ok."), reply("Still available."))
    async with build_engine(home, providers={"default": lambda _: provider}) as engine:
        sid = await session(engine, "Inspect the environment", workspace=str(workspace))
        assert (await engine.serve_one()).status == "completed"
        prepared = provider.requests[0]
        prompt = prepared.system_prompt
        assert (
            "Always validate the final result." in prompt and "Run the workspace tests." in prompt
        )
        assert (
            prompt.count("<ouro-agent-instructions>")
            == prompt.count("<ouro-system-information>")
            == 1
        )
        assert "</ouro-agent-instructions>\n\n<ouro-system-information>" in prompt
        assert f"Workspace: {workspace}" in prompt and prompt.endswith("</ouro-system-information>")
        assert [m.role for m in engine.sessions.query.list_messages(sid).messages] == [
            "user",
            "assistant",
        ]
        (workspace / "AGENTS.md").write_bytes(b"\xff")
        await engine.sessions.enqueue(sid, QueuedInput({"text": "Continue"}))
        assert (await engine.serve_one()).status == "completed"
        assert "<ouro-agent-instructions>" not in provider.requests[1].system_prompt
        assert f"Workspace: {workspace}" in provider.requests[1].system_prompt
    messages = [
        ModelMessage.model_validate(provider_message(m))
        for f in prepared.frames
        for m in f.messages
    ]
    dialogue = [{"role": "user", "content": "Inspect the environment"}]
    arguments = {
        "system_prompt": prompt,
        "provider_id": "faux",
        "model_id": "faux",
    }
    responses = responses_input(messages, scope=(), **arguments)
    assert responses["instructions"] == prompt
    assert responses["input"] == dialogue
    chat = messages_to_chat_completions(messages, supports_image_input=False, **arguments)
    assert chat == [{"role": "system", "content": prompt}, *dialogue]
    system, wire = messages_to_anthropic_messages(messages, supports_image_input=False, **arguments)
    assert system == prompt
    assert wire == [
        {
            "role": "user",
            "content": [{"type": "text", "text": part.text} for part in message.content],
        }
        for message in messages
    ]


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
