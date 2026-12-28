from __future__ import annotations

import json
import os
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

import pytest

from ouro.adapters.sqlite import SQLiteStore
from ouro.config.agents import AgentDefinitionsConfigManager
from ouro.config.file import JsonConfigFile
from ouro.config.prompts import PromptConfigManager, PromptDraft
from ouro.config.providers.manager import ProviderConfigManager
from ouro.config.providers.template_store import ProviderTemplateStore
from ouro.config.skills import SkillConfigManager
from ouro.kernel.context import ModelRequestHeader, RequestSettlement
from ouro.kernel.delegation import AgentProfile
from ouro.kernel.delegation import DelegationRecord as StoredDelegation
from ouro.kernel.errors import ConfigError
from ouro.kernel.message import MessageRecord
from ouro.kernel.run import RunRecord
from ouro.kernel.session import ActiveMode, ModeMutation, QueuedInput, SessionMeta, SessionUiMeta
from ouro.kernel.skill import SkillPackageId
from ouro.kernel.tool import ToolCallRecord
from ouro.kernel.usage import UsageEntry
from ouro.mcp.configuration import MCPConfigStore, MCPServerConfigUpdate
from ouro.skills import SkillLoader
from ouro.transfer.archive import (
    ArchiveManifest,
    DataArchive,
    DataTransferError,
    read_archive,
    write_archive,
)
from ouro.transfer.service import DataTransferRequest, DataTransferService
from tests.transfer.transfer_data import create_session, session_titles


def transfer(home, action, kind, path, *, ids=(), replace=False):
    return DataTransferService(home).transfer(
        DataTransferRequest(action=action, kind=kind, path=path, identities=ids, replace=replace)
    )


def _configure(home: Path) -> None:
    ProviderConfigManager(home).create_provider(
        display_name="Example",
        provider_type="custom",
        protocol="openai-chat-completions",
        base_url="https://example.test/v1",
        api_key_env="EXAMPLE_KEY",
    )
    MCPConfigStore(home).set_by_name("Example", MCPServerConfigUpdate(command="example-server"))
    AgentDefinitionsConfigManager(home).create(
        AgentProfile(
            agent_id="review",
            name="Review",
            description="Review changes",
            system_prompt="Review carefully",
        ),
    )
    JsonConfigFile(home, name="provider-templates.json").write(
        {"templates": {"cohere": {"enabled": False}}}
    )


@pytest.mark.parametrize("kind", ["providers", "provider-templates", "mcp", "agents"])
def test_configuration_round_trip_replacement_and_domain_isolation(tmp_path, kind):
    source, target = tmp_path / "source", tmp_path / "target"
    _configure(source)
    PromptConfigManager(target).save_entry(
        "replacement",
        PromptDraft(text="Keep target settings", enabled=True),
    )
    archive = tmp_path / "config.zip"
    transfer(source, "export", kind, archive)
    transfer(target, "import", kind, archive)
    source_raw = JsonConfigFile(source, name=f"{kind}.json").read()
    target_raw = JsonConfigFile(target, name=f"{kind}.json").read()
    assert target_raw == source_raw
    assert PromptConfigManager(target).snapshot().config.system_prompt == "Keep target settings"
    with pytest.raises(DataTransferError, match="exists"):
        transfer(target, "import", kind, archive)
    transfer(target, "import", kind, archive, replace=True)
    assert not (source / "config" / "config.json").exists()


def test_prompt_configuration_round_trip_applies_without_restart(tmp_path):
    source, target = tmp_path / "source", tmp_path / "target"
    source_prompts = PromptConfigManager(source)
    source_prompts.save_entry(
        "replacement",
        PromptDraft(description="Primary", text="Use the source prompt", enabled=True),
    )
    source_prompts.save_entry(
        "addition",
        PromptDraft(description="Appendix", text="Preserve this addition", enabled=True),
    )
    target_prompts = PromptConfigManager(target)
    for index in range(3):
        target_prompts.save_entry(
            "addition",
            PromptDraft(text=f"Target prompt {index}"),
        )

    archive = tmp_path / "prompts.zip"
    transfer(source, "export", "prompts", archive)
    with pytest.raises(DataTransferError, match="exists"):
        transfer(target, "import", "prompts", archive)

    result = transfer(target, "import", "prompts", archive, replace=True)

    assert target_prompts.snapshot().config == source_prompts.snapshot().config
    assert result.count == 1
    assert not result.restart_required


def test_invalid_prompt_archive_cannot_change_target(tmp_path):
    prompts = PromptConfigManager(tmp_path)
    prompts.save_entry("replacement", PromptDraft(text="Keep this prompt", enabled=True))
    before = prompts.config_path.read_bytes()
    archive = tmp_path / "invalid-prompts.zip"
    write_archive(
        archive,
        DataArchive(
            ArchiveManifest(
                format="ouro-data",
                version=1,
                kind="prompts",
                data={
                    "prompts": {
                        "replacements": [
                            {"id": "first", "text": "First", "enabled": True},
                            {"id": "second", "text": "Second", "enabled": True},
                        ],
                        "additions": [],
                    }
                },
            )
        ),
        replace=False,
    )

    with pytest.raises(DataTransferError, match="invalid prompts"):
        transfer(tmp_path, "import", "prompts", archive, replace=True)
    assert prompts.config_path.read_bytes() == before


def test_invalid_configuration_archive_cannot_change_target(tmp_path):
    _configure(tmp_path)
    target = tmp_path / "config" / "mcp.json"
    before = target.read_bytes()
    archive = tmp_path / "invalid.zip"
    write_archive(
        archive,
        DataArchive(
            ArchiveManifest(
                format="ouro-data",
                version=1,
                kind="mcp",
                data={
                    "mcp": {"servers": {"bad": {"transport": "invalid", "secret": "sensitive"}}},
                },
            )
        ),
        replace=False,
    )
    with pytest.raises(DataTransferError, match="invalid mcp") as error:
        transfer(tmp_path, "import", "mcp", archive, replace=True)
    assert "sensitive" not in str(error.value)
    assert target.read_bytes() == before


def test_runtime_rejects_obsolete_shared_config_without_blocking_provider_inspection(tmp_path):
    from ouro.config.runtime import RuntimeSettingsResolver

    JsonConfigFile(tmp_path).write({"providers": {"default": "faux"}})
    assert ProviderConfigManager(tmp_path).snapshot().default_provider_id == "faux"
    with pytest.raises(ConfigError, match="unsupported shared config sections"):
        RuntimeSettingsResolver(tmp_path).snapshot()


@pytest.mark.parametrize("settled", [False, True])
def test_session_round_trip_with_request_and_attachment(tmp_path, settled):
    source, target = tmp_path / "source", tmp_path / "target"
    with SQLiteStore(source) as store:
        meta = store.ledger.create_session(SessionMeta(), SessionUiMeta("portable")).meta
        sid = meta.session_id
        run = store.ledger.start_run(sid, RunRecord(sid, 0), messages=(), consumed_input_ids=())
        media = store.resources.put(
            sid, BytesIO(b"portable"), name="notes.txt", media_type="text/plain"
        )
        message = MessageRecord("user", "History", resource_ids=(media.resource_id,))
        header = ModelRequestHeader("request", "provider/model", {"source": "portable"})
        store.ledger.commit_turn_step(sid, run, messages=(message,), request_header=header)
        if settled:
            usage = UsageEntry("request", "provider", "model", 7, 1, sid, run.run_id, sid)
            settlement = RequestSettlement("request", usage, "response", False)
            store.ledger.commit_turn_step(sid, run, messages=(), request_header=settlement)
        store.ledger.finish_run(sid, run.transition("completed"), messages=())
        source_view = store.query.get_latest_request(sid)
        assert source_view is not None
    path = tmp_path / "sessions.zip"
    assert transfer(source, "export", "sessions", path).count == 1
    with ZipFile(path) as stream:
        manifest = json.loads(stream.read("manifest.json"))
        assert manifest["version"] == 6 and manifest["data"]["root_session_ids"] == [sid]
        assert "kind" not in manifest["data"]["records"]["messages"][0]
    assert transfer(target, "import", "sessions", path).count == 1
    with SQLiteStore(target) as store:
        view = store.query.get_latest_request(sid)
        assert view and view.header.request_id == header.request_id
        assert view.header.context == source_view.header.context
        assert (view.settlement is not None) == settled
        if settled:
            assert view.settlement.response_id == "response"
        assert store.usage.query_session_tree_usage(sid).requests == 0
        assert store.query.get_run(sid, run.run_id).status == "completed"
        assert store.query.list_messages(sid).messages[0].resource_ids == (media.resource_id,)
        with store.resources.open(sid, media.resource_id) as content:
            assert content.read() == b"portable"
    repeated = transfer(target, "import", "sessions", path)
    assert (repeated.count, repeated.skipped, repeated.replaced) == (0, 1, 0)


@pytest.mark.parametrize("seq", [0, -1, 1.5, "invalid"])
def test_session_import_rejects_invalid_history_sequences(tmp_path, seq):
    source, target = tmp_path / "source", tmp_path / "target"
    with SQLiteStore(source) as store:
        sid = store.ledger.create_session(SessionMeta(), SessionUiMeta()).meta.session_id
        run = store.ledger.start_run(
            sid, RunRecord(sid, 0), messages=(MessageRecord("user", "hi"),), consumed_input_ids=()
        )
        store.ledger.finish_run(sid, run.transition("completed"))
    path = tmp_path / "sessions.zip"
    transfer(source, "export", "sessions", path)
    data = read_archive(path)
    data.manifest.data["records"]["messages"][0]["seq"] = seq
    write_archive(path, data, replace=True)
    with pytest.raises(DataTransferError):
        transfer(target, "import", "sessions", path)
    assert not session_titles(target)


def test_session_attachment_import_keeps_complete_named_files(tmp_path, monkeypatch):
    source, target = tmp_path / "source", tmp_path / "target"
    create_session(source, "ses_files")
    with SQLiteStore(source) as store:
        for n in range(8):
            store.resources.put(
                "ses_files", BytesIO(bytes([n])), name=f"{n}.txt", media_type="text/plain"
            )
    path = tmp_path / "archive.zip"
    transfer(source, "export", "sessions", path)
    from ouro.adapters.sqlite import archive

    stage = archive.publish_content
    calls = []

    def capture(*args):
        calls.append(1)
        return stage(*args)

    monkeypatch.setattr(archive, "publish_content", capture)
    assert transfer(target, "import", "sessions", path).count == 1
    assert len(calls) == 8
    assert transfer(target, "import", "sessions", path).skipped == 1
    assert len(calls) == 8
    with SQLiteStore(target) as store:
        rows = store.resources.list("ses_files")
        assert {row.name for row in rows} == {f"{n}.txt" for n in range(8)}
        for row in rows:
            with store.resources.open("ses_files", row.resource_id) as content:
                assert content.read() == bytes([int(Path(row.name).stem)])


def test_selected_session_import_from_full_archive_and_missing_id(tmp_path):
    source, target = tmp_path / "source", tmp_path / "target"
    create_session(source, "ses_one")
    create_session(source, "ses_two")
    path = tmp_path / "sessions.zip"
    transfer(source, "export", "sessions", path)
    transfer(target, "import", "sessions", path, ids=("ses_two",))
    assert set(session_titles(target)) == {"ses_two"}
    with pytest.raises(DataTransferError, match="absent from the archive"):
        transfer(target, "import", "sessions", path, ids=("ses_missing",))
    transfer(source, "export", "sessions", path, ids=("ses_one",), replace=True)
    assert read_archive(path).manifest.data["root_session_ids"] == ["ses_one"]
    transfer(target, "import", "sessions", path)
    assert set(session_titles(target)) == {"ses_one", "ses_two"}


def test_running_session_export_recovers_when_work_finishes(tmp_path):
    create_session(tmp_path, "ses_busy")
    path = tmp_path / "archive.zip"
    with SQLiteStore(tmp_path) as store:
        run = store.ledger.start_run(
            "ses_busy", RunRecord("ses_busy", 0), messages=(), consumed_input_ids=()
        )
        with pytest.raises(DataTransferError, match="running"):
            transfer(tmp_path, "export", "sessions", path)
        assert not path.exists()
        store.ledger.finish_run("ses_busy", run.transition("completed"), messages=())
    assert transfer(tmp_path, "export", "sessions", path).count == 1


def test_only_selected_resources_are_staged_for_session_import(tmp_path, monkeypatch):
    source, target = tmp_path / "source", tmp_path / "target"
    create_session(source, "ses_media")
    create_session(source, "ses_other")
    with SQLiteStore(source) as store:
        ref = store.resources.put("ses_media", BytesIO(b"data"), name="blob", media_type="binary")
    path = tmp_path / "archive.zip"
    transfer(source, "export", "sessions", path)
    opened: list[str] = []
    original_open = ZipFile.open

    def track_open(archive, name, *args, **kwargs):
        opened.append(name if isinstance(name, str) else name.filename)
        return original_open(archive, name, *args, **kwargs)

    monkeypatch.setattr(ZipFile, "open", track_open)
    assert transfer(target, "import", "sessions", path, ids=("ses_other",)).count == 1
    assert set(session_titles(target)) == {"ses_other"}
    assert f"resources/ses_media/{ref.resource_id}/{ref.name}" not in opened


def test_export_transfers_current_bytes_after_same_size_edit(tmp_path):
    home, path = tmp_path / "source", tmp_path / "archive.zip"
    create_session(home, "ses_media")
    with SQLiteStore(home) as store:
        ref = store.resources.put("ses_media", BytesIO(b"data"), name="file", media_type="binary")
    transfer(home, "export", "sessions", path)
    (home / "resources" / "ses_media" / ref.resource_id / ref.name).write_bytes(b"edit")
    transfer(home, "export", "sessions", path, replace=True)
    target = tmp_path / "destination"
    transfer(target, "import", "sessions", path)
    with SQLiteStore(target) as store, store.resources.open("ses_media", ref.resource_id) as stream:
        assert stream.read() == b"edit"


def test_skills_transfer_actual_files_without_discovery_configuration(tmp_path):
    source, target = tmp_path / "source", tmp_path / "target"
    skill = source / "skills" / "review"
    (skill / "scripts").mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        "---\nname: review\ndescription: Review changes\n---\nReview.", encoding="utf-8"
    )
    (skill / "scripts" / "check.py").write_bytes(b"print('review')\n")
    (skill / ".tox").mkdir()
    (skill / ".tox" / "generated").write_bytes(b"local environment")
    JsonConfigFile(source).write({"skills": {"enabled": False}})
    archive = tmp_path / "skills.zip"
    transfer(source, "export", "skills", archive, ids=("review",))
    result = transfer(target, "import", "skills", archive)
    assert not result.restart_required
    assert (
        target / "skills" / "review" / "scripts" / "check.py"
    ).read_bytes() == b"print('review')\n"
    assert JsonConfigFile(target).read() == {}
    assert not (target / "skills" / "review" / ".tox").exists()
    with pytest.raises(DataTransferError, match="skill exists"):
        transfer(target, "import", "skills", archive)
    transfer(target, "import", "skills", archive, replace=True)


def test_skill_archive_preserves_unindexable_documents_and_exports_selected_packages(tmp_path):
    source, target = tmp_path / "source", tmp_path / "target"
    docs = {name: source / "skills" / name / "SKILL.md" for name in ("ready", "draft")}
    contents = {
        "ready": b"---\nname: ready\ndescription: Review changes\n---\nReview.",
        "draft": b"Unfinished frontmatter.\r\n",
    }
    for name, document in docs.items():
        document.parent.mkdir(parents=True)
        document.write_bytes(contents[name])
    for index, selector in enumerate(("ready", str(docs["ready"]), str(docs["draft"]))):
        archive = tmp_path / f"selected-{index}.zip"
        transfer(source, "export", "skills", archive, ids=(selector,))
        folder = "draft" if selector == str(docs["draft"]) else "ready"
        assert read_archive(archive, "skills").files == {
            f"skills/{folder}/SKILL.md": contents[folder]
        }
    archive = tmp_path / "all.zip"
    transfer(source, "export", "skills", archive)
    transfer(target, "import", "skills", archive)
    for name, original in contents.items():
        assert (target / "skills" / name / "SKILL.md").read_bytes() == original
    catalog = SkillLoader(target / "skills").load_catalog()
    assert [skill.name for skill in catalog.skills] == ["ready"]
    assert [item.path for item in catalog.diagnostics] == [str(target / "skills/draft/SKILL.md")]


def test_archive_recovers_nested_legacy_packages_outside_runtime_discovery(tmp_path):
    source, target = tmp_path / "source", tmp_path / "target"
    package = source / "skills" / "old-collection" / "review"
    package.mkdir(parents=True)
    body = b"---\nname: review\ndescription: Review notes\n---\n"
    (package / "SKILL.md").write_bytes(body)
    assert not SkillLoader(source / "skills").load_metadata()
    archive = tmp_path / "legacy.zip"
    transfer(source, "export", "skills", archive)
    transfer(target, "import", "skills", archive)
    assert (target / "skills" / "review" / "SKILL.md").read_bytes() == body
    assert [s.name for s in SkillLoader(target / "skills").load_metadata()] == ["review"]


def test_skill_export_by_path_requires_a_native_source(tmp_path):
    external = tmp_path / "external" / "SKILL.md"
    external.parent.mkdir()
    external.write_bytes(b"External document.")
    archive = tmp_path / "export.zip"
    with pytest.raises(DataTransferError, match="native skills directory"):
        transfer(tmp_path / "home", "export", "skills", archive, ids=(str(external),))
    assert not archive.exists()


def test_skill_archive_picker_and_export_agree_on_package_boundaries(tmp_path):
    package = tmp_path / "skills" / "review"
    document = package / "SKILL.md"
    example = package / "examples" / "SKILL.md"
    example.parent.mkdir(parents=True)
    document.write_text("Unfinished package.", encoding="utf-8")
    example.write_text("Example document.", encoding="utf-8")
    archive = tmp_path / "out.zip"
    service = DataTransferService(tmp_path)
    request = DataTransferRequest(action="export", kind="skills", path=archive)

    assert [(item.identity, item.label) for item in service.selection_items(request)] == [
        (str(document), "review")
    ]
    with pytest.raises(DataTransferError, match="native skills directory"):
        transfer(tmp_path, "export", "skills", archive, ids=(str(example),))
    transfer(tmp_path, "export", "skills", archive, ids=(str(document),))
    assert (
        read_archive(archive, "skills").files["skills/review/examples/SKILL.md"]
        == example.read_bytes()
    )


def test_native_archive_excludes_linked_directories(tmp_path):
    external = tmp_path / "external"
    external.mkdir()
    (external / "SKILL.md").write_text("Other source.", encoding="utf-8")
    root = tmp_path / "skills"
    root.mkdir()
    link = root / "linked"
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(external), str(link))
    else:
        link.symlink_to(external, target_is_directory=True)
    request = DataTransferRequest(action="export", kind="skills", path=tmp_path / "out.zip")
    service = DataTransferService(tmp_path)
    assert not service.selection_items(request)
    assert service.transfer(request).count == 0
    with pytest.raises(DataTransferError, match="native skills directory"):
        transfer(
            tmp_path, "export", "skills", tmp_path / "selected.zip", ids=(str(link / "SKILL.md"),)
        )


@pytest.mark.parametrize(
    "name", ["../escape", "C:/escape", "skills\\escape", "skills/con", "/absolute"]
)
def test_unsafe_archive_paths_are_rejected(tmp_path, name):
    archive = tmp_path / "bad.zip"
    with ZipFile(archive, "w") as stream:
        stream.writestr(
            "manifest.json",
            json.dumps(
                {"format": "ouro-data", "version": 1, "kind": "skills", "data": {"names": []}}
            ),
        )
        stream.writestr(name, "unsafe")
    with pytest.raises(DataTransferError, match="unsafe path|undeclared files"):
        transfer(tmp_path / "target", "import", "skills", archive)


@pytest.mark.parametrize("name", ["CONOUT$.txt", "COM²", "NUL .txt", "C:notes.md"])
def test_nonportable_names_rejected_when_reading_archive(tmp_path, name):
    path = tmp_path / "skills.zip"
    with ZipFile(path, "w") as archive:
        archive.writestr(
            "manifest.json",
            json.dumps({"format": "ouro-data", "version": 1, "kind": "skills", "data": {}}),
        )
        archive.writestr(f"skills/demo/{name}", "")

    with pytest.raises(DataTransferError, match="unsafe path"):
        read_archive(path)


def test_wrong_archive_kind_never_reads_content_files(tmp_path, monkeypatch):
    path = tmp_path / "wrong-kind.zip"
    write_archive(
        path,
        DataArchive(
            ArchiveManifest(format="ouro-data", version=1, kind="skills", data={}),
            {"file": b"data"},
        ),
        replace=False,
    )
    read = ZipFile.read

    def metadata_only(archive, name):
        assert name == "manifest.json"
        return read(archive, name)

    monkeypatch.setattr(ZipFile, "read", metadata_only)
    with pytest.raises(DataTransferError, match="archive kind"):
        read_archive(path, "sessions")


def test_import_reports_external_paths_owned_by_accepted_inputs(tmp_path):
    source, target = tmp_path / "source", tmp_path / "target"
    create_session(source, "ses_paths")
    value = str(tmp_path / "notes.txt")
    item = QueuedInput({"attachments": [{"kind": "reference", "path": value, "name": "notes.txt"}]})
    with SQLiteStore(source) as store:
        store.ledger.enqueue_input("ses_paths", item)
    path = tmp_path / "sessions.zip"
    transfer(source, "export", "sessions", path)
    result = transfer(target, "import", "sessions", path)
    assert [(d.session_id, d.metadata["paths"]) for d in result.diagnostics] == [
        ("ses_paths", [value])
    ]
    assert not transfer(target, "import", "sessions", path).diagnostics


def test_archive_kind_version_and_destination_conflicts(tmp_path):
    archive = tmp_path / "data.zip"
    transfer(tmp_path / "source", "export", "providers", archive)
    original = archive.read_bytes()
    with pytest.raises(DataTransferError, match="destination exists"):
        transfer(tmp_path / "source", "export", "providers", archive)
    assert archive.read_bytes() == original
    with pytest.raises(DataTransferError, match="archive kind"):
        transfer(tmp_path / "target", "import", "mcp", archive)
    with ZipFile(archive, "w") as stream:
        stream.writestr(
            "manifest.json",
            json.dumps({"format": "ouro-data", "version": 900, "kind": "providers", "data": {}}),
        )
    with pytest.raises(DataTransferError, match="valid OURO"):
        transfer(tmp_path / "target", "import", "providers", archive)


def test_unknown_extension_tool_and_model_are_preserved_without_loading_them(tmp_path):
    source, target = tmp_path / "source", tmp_path / "target"
    mode = ActiveMode("custom", "missing", "activation", "domain", {"opaque": [1, 2]})
    with SQLiteStore(source) as store:
        meta = store.ledger.create_session(
            SessionMeta(model_route="absent/model"), SessionUiMeta()
        ).meta
        sid = meta.session_id
        run = store.ledger.start_run(sid, RunRecord(sid, 0), messages=(), consumed_input_ids=())
        store.ledger.commit_turn_step(
            sid, run, messages=(), mode_updates=(ModeMutation("custom", None, mode),)
        )
        call = ToolCallRecord("batch", "call", 1, "missing_tool", status="waiting_approval")
        store.ledger.commit_tool_batch(
            sid, run.transition("suspended", suspend_reason="approval"), calls=(call,), outcomes=()
        )
    path = tmp_path / "sessions.zip"
    transfer(source, "export", "sessions", path)
    result = transfer(target, "import", "sessions", path)
    assert result.diagnostics[0].metadata == {
        "plugins": ["missing"],
        "tools": ["missing_tool"],
        "model": "absent/model",
    }
    with SQLiteStore(target) as store:
        assert store.query.get_session(sid).modes.modes == (mode,)
        assert store.query.get_active_tool_batch(sid, run.run_id).calls == (call,)


def test_invalid_mode_checkpoint_rolls_back_entire_import(tmp_path):
    source, target = tmp_path / "source", tmp_path / "target"
    create_session(source, "ses_one")
    create_session(source, "ses_two")
    with SQLiteStore(source) as store:
        store.ledger.commit_mode_change(
            "ses_two",
            (ModeMutation("plan", None, ActiveMode("plan", "owner", "act")),),
            expected_epoch=0,
        )
    path = tmp_path / "archive.zip"
    transfer(source, "export", "sessions", path)
    data = read_archive(path)
    data.manifest.data["records"]["mode_versions"].pop()
    write_archive(path, data, replace=True)
    with pytest.raises(DataTransferError):
        transfer(target, "import", "sessions", path)
    assert not session_titles(target)


def test_unknown_selected_export_id_and_empty_archives(tmp_path):
    for kind in ("sessions", "skills"):
        archive = tmp_path / f"{kind}.zip"
        assert transfer(tmp_path / "source", "export", kind, archive).count == 0
        assert transfer(tmp_path / "target", "import", kind, archive).count == 0
        with pytest.raises(DataTransferError, match="not found"):
            transfer(tmp_path / "source", "export", kind, archive, ids=("missing",), replace=True)


def test_template_export_rejects_toggle_without_a_shipped_template(tmp_path):
    JsonConfigFile(tmp_path, name="provider-templates.json").write(
        {"templates": {"unknown": {"enabled": False}}}
    )
    with pytest.raises(DataTransferError, match="invalid provider-templates"):
        transfer(tmp_path, "export", "provider-templates", tmp_path / "templates.zip")


def test_template_archive_preserves_custom_entry_without_optional_overlay_metadata(tmp_path):
    source = tmp_path / "source"
    catalog = ProviderTemplateStore(source).catalog()
    file = JsonConfigFile(source, name="provider-templates.json")
    file.write(
        {
            "templates": {
                "cohere": {"enabled": False},
                "personal": {
                    **catalog.entries[0].template.model_dump(mode="json"),
                    "template_id": "personal",
                },
            }
        }
    )
    archive = tmp_path / "templates.zip"
    transfer(source, "export", "provider-templates", archive)
    transfer(tmp_path / "target", "import", "provider-templates", archive)
    target_store = ProviderTemplateStore(tmp_path / "target")
    assert target_store.get("personal").template_id == "personal"
    assert target_store.get_entry("cohere").enabled is False

    empty_archive = tmp_path / "empty-templates.zip"
    assert transfer(tmp_path / "clean", "export", "provider-templates", empty_archive).count == 1
    assert not (tmp_path / "clean" / "config" / "provider-templates.json").exists()
    assert (
        transfer(tmp_path / "clean-target", "import", "provider-templates", empty_archive).count
        == 1
    )
    assert not (tmp_path / "clean-target" / "config" / "provider-templates.json").exists()


def test_failed_dispatch_without_materialized_child_is_preserved(tmp_path):
    source, target = tmp_path / "source", tmp_path / "target"
    sid = "ses_parent"
    create_session(source, sid)
    with SQLiteStore(source) as store:
        run = store.ledger.start_run(sid, RunRecord(sid, 0), messages=(), consumed_input_ids=())
        relation = StoredDelegation(
            sid,
            sid,
            run.run_id,
            "key",
            "Review",
            {"agent_id": "a", "name": "A", "description": "review"},
            child_session_id="absent",
            status="failed",
        )
        store.delegations.create_delegation(relation)
        store.ledger.finish_run(sid, run.transition("completed"), messages=())
    path = tmp_path / "archive.zip"
    transfer(source, "export", "sessions", path)
    transfer(target, "import", "sessions", path)
    with SQLiteStore(target) as store:
        assert store.delegations.get_delegation(relation.delegation_id) == relation
        assert set(session_titles(target)) == {sid}


def test_export_cannot_overwrite_managed_config_even_with_replace(tmp_path):
    _configure(tmp_path)
    for relative in (
        Path("config") / "providers.json",
        Path("extensions") / "data" / "example" / "state.json",
        Path("engine.lock"),
        Path("engine.start.lock"),
    ):
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            path.write_text("keep", encoding="utf-8")
        before = path.read_bytes()
        with pytest.raises(DataTransferError, match="managed data paths"):
            transfer(tmp_path, "export", "providers", path, replace=True)
        assert path.read_bytes() == before
    backup = tmp_path / "backups" / "providers.zip"
    assert transfer(tmp_path, "export", "providers", backup, replace=True).count == 1


def test_sqlite_replacement_failure_restores_existing_data(tmp_path):
    source, target = tmp_path / "source", tmp_path / "target"
    create_session(source, "ses_one", "one")
    create_session(source, "ses_two", "two")
    create_session(target, "ses_one", "local title")
    path = tmp_path / "archive.zip"
    transfer(source, "export", "sessions", path)
    data = read_archive(path)
    data.manifest.data["records"]["sessions"][1]["status"] = "invalid"
    write_archive(path, data, replace=True)
    with pytest.raises(DataTransferError):
        transfer(target, "import", "sessions", path, replace=True)
    assert session_titles(target) == {"ses_one": "local title"}


def test_skill_replacement_rolls_back_files_and_preserves_policy_on_failure(tmp_path, monkeypatch):
    source, target = tmp_path / "source", tmp_path / "target"
    for home, body in ((source, "New skill"), (target, "Original skill")):
        for name in ("first", "second"):
            directory = home / "skills" / name
            directory.mkdir(parents=True)
            (directory / "SKILL.md").write_text(
                f"---\nname: {name}\ndescription: Test skill\n---\n{body}", encoding="utf-8"
            )
    policy = SkillConfigManager(target)
    policy.set_package_enabled(SkillPackageId(scope="ouro.user", folder="first"), enabled=False)
    before = policy.load_raw()
    original_files = {path: path.read_bytes() for path in (target / "skills").rglob("SKILL.md")}
    archive = tmp_path / "skills.zip"
    transfer(source, "export", "skills", archive)
    rename = Path.rename

    def fail_second_publication(path, destination):
        if Path(destination) == target / "skills" / "second" and "backups" not in path.parts:
            raise OSError("injected skill publication failure")
        return rename(path, destination)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "rename", fail_second_publication)
        with pytest.raises(DataTransferError, match="could not import"):
            transfer(target, "import", "skills", archive, replace=True)
    assert policy.load_raw() == before
    assert all(path.read_bytes() == content for path, content in original_files.items())
    transfer(target, "import", "skills", archive, replace=True)
    assert policy.load_raw() == before
    assert all("New skill" in path.read_text(encoding="utf-8") for path in original_files)


def test_missing_attachment_item_resource_is_rejected_before_import(tmp_path):
    source, target = tmp_path / "source", tmp_path / "target"
    create_session(source, "ses_upload")
    with SQLiteStore(source) as store:
        store.ledger.enqueue_input("ses_upload", QueuedInput({"text": "hello"}))
    path = tmp_path / "archive.zip"
    transfer(source, "export", "sessions", path)
    data = read_archive(path)
    data.manifest.data["records"]["queued_inputs"][0]["payload_json"] = json.dumps(
        {"attachments": [{"kind": "upload", "resource_id": "missing", "name": "lost.txt"}]}
    )
    write_archive(path, data, replace=True)
    with pytest.raises(DataTransferError, match="resource references are incomplete"):
        transfer(target, "import", "sessions", path)
    assert not session_titles(target)


def test_skill_rollback_failure_keeps_original_backup(tmp_path, monkeypatch):
    source, target = tmp_path / "source", tmp_path / "target"
    for home, body in ((source, "New"), (target, "Original")):
        directory = home / "skills" / "review"
        directory.mkdir(parents=True)
        (directory / "SKILL.md").write_text(
            f"---\nname: review\ndescription: Review\n---\n{body}", encoding="utf-8"
        )
    before = (target / "skills" / "review" / "SKILL.md").read_bytes()
    archive = tmp_path / "skills.zip"
    transfer(source, "export", "skills", archive)
    rename = Path.rename

    def fail_restore(path, destination):
        if destination == target / "skills" / "review" and path.parent.name != "backups":
            raise OSError("injected publication failure")
        if path.parent.name == "backups":
            raise OSError("injected restore failure")
        return rename(path, destination)

    monkeypatch.setattr(Path, "rename", fail_restore)
    with pytest.raises(DataTransferError, match="original backups retained") as error:
        transfer(target, "import", "skills", archive, replace=True)
    backup_directory = Path(str(error.value).split("original backups retained at ")[1])
    assert (backup_directory / "backups" / "review" / "SKILL.md").read_bytes() == before
    assert not SkillLoader(target / "skills").load_metadata()


@pytest.mark.parametrize("version", [None, True, "1"])
def test_archive_requires_explicit_integer_version(tmp_path, version):
    path = tmp_path / "invalid.zip"
    manifest = {"format": "ouro-data", "kind": "sessions", "data": {}}
    if version is not None:
        manifest["version"] = version
    with ZipFile(path, "w") as stream:
        stream.writestr("manifest.json", json.dumps(manifest))
    with pytest.raises(DataTransferError):
        transfer(tmp_path / "target", "import", "sessions", path)


def test_skill_transfer_preserves_distinct_folders_with_the_same_display_name(tmp_path):
    for folder in ("team-review", "personal-review"):
        path = tmp_path / "skills" / folder
        path.mkdir(parents=True)
        (path / "SKILL.md").write_text(
            f"---\nname: review\ndescription: Review\n---\nUse {folder}", encoding="utf-8"
        )
    archive = tmp_path / "skills.zip"
    with pytest.raises(DataTransferError, match="ambiguous"):
        transfer(tmp_path, "export", "skills", archive, ids=("review",))
    transfer(tmp_path, "export", "skills", archive)
    target = tmp_path / "target"
    transfer(target, "import", "skills", archive)
    for folder in ("team-review", "personal-review"):
        assert (
            (target / "skills" / folder / "SKILL.md")
            .read_text(encoding="utf-8")
            .endswith(f"Use {folder}")
        )


def test_transfer_selection_lists_sources_without_importing(tmp_path):
    source = tmp_path / "source"
    create_session(source, "ses_one", "First conversation")
    create_session(source, "ses_two", "Second conversation")
    with SQLiteStore(source) as store:
        store.ledger.update_metadata("ses_two", ui={"archived": True})
    archive = tmp_path / "sessions.zip"
    request = DataTransferRequest(action="export", kind="sessions", path=archive)
    service = DataTransferService(source)
    expected = {("ses_one", "First conversation"), ("ses_two", "Second conversation")}
    assert {(item.identity, item.label) for item in service.selection_items(request)} == expected
    service.transfer(request)
    target = tmp_path / "target"
    imported_request = request.model_copy(update={"action": "import"})
    preview = DataTransferService(target)
    assert {
        (item.identity, item.label) for item in preview.selection_items(imported_request)
    } == expected
    assert not target.exists()


@pytest.mark.parametrize(
    "kind",
    ["providers", "provider-templates", "mcp", "agents", "prompts", "sessions", "skills"],
)
def test_archive_detection_uses_manifest_without_creating_target(tmp_path, kind):
    archive = tmp_path / "unrelated-name.zip"
    write_archive(
        archive,
        DataArchive(
            ArchiveManifest(
                format="ouro-data", version=6 if kind == "sessions" else 1, kind=kind, data={}
            )
        ),
        replace=False,
    )
    target = tmp_path / "target"
    service = DataTransferService(target)
    assert service.archive_kind(archive) == kind
    assert not target.exists()


@pytest.mark.parametrize(
    "manifest",
    [
        {"format": "ouro-data", "version": 1, "kind": "unknown", "data": {}},
        {"format": "ouro-data", "version": 3, "kind": "sessions", "data": {}},
        {"format": "ouro-data", "version": 4, "kind": "sessions", "data": {}},
        {"format": "ouro-data", "version": 5, "kind": "sessions", "data": {}},
        {"format": "ouro-data", "version": 900, "kind": "sessions", "data": {}},
        {"kind": "providers", "data": {}},
    ],
)
def test_archive_detection_rejects_unsupported_manifest(tmp_path, manifest):
    archive = tmp_path / "invalid.zip"
    with ZipFile(archive, "w") as stream:
        stream.writestr("manifest.json", json.dumps(manifest))
    target = tmp_path / "target"
    with pytest.raises(DataTransferError):
        DataTransferService(target).archive_kind(archive)
    assert not target.exists()
