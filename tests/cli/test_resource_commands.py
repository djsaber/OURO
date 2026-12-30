from __future__ import annotations

import json
from zipfile import ZipFile

from ouro.adapters.sqlite import SQLiteStore
from ouro.cli.main import main
from ouro.kernel.session import SessionMeta, SessionUiMeta


def test_resource_cli_round_trip_and_session_export_manifest(tmp_path, capsys) -> None:
    with SQLiteStore(tmp_path) as store:
        session = store.ledger.create_session(
            SessionMeta(), SessionUiMeta(title="CLI resources")
        ).meta
    source = tmp_path / "source.txt"
    source.write_text("resource body", encoding="utf-8")

    assert (
        main(
            [
                "resource",
                "import",
                session.session_id,
                str(source),
                "--home",
                str(tmp_path),
                "--json",
            ]
        )
        == 0
    )
    imported = json.loads(capsys.readouterr().out)
    resource_id = imported["resource"]["resource_id"]
    assert imported["resource"]["source"]["name"] == "source.txt"
    assert str(source.parent) not in json.dumps(imported)
    directory = tmp_path / "resources" / session.session_id / resource_id
    assert (directory / source.name).read_bytes() == source.read_bytes()

    assert (
        main(
            [
                "resource",
                "list",
                session.session_id,
                "--home",
                str(tmp_path),
                "--json",
            ]
        )
        == 0
    )
    listed = json.loads(capsys.readouterr().out)
    assert [item["resource_id"] for item in listed["resources"]] == [resource_id]

    destination = tmp_path / "exported.txt"
    assert (
        main(
            [
                "resource",
                "export",
                session.session_id,
                resource_id,
                str(destination),
                "--home",
                str(tmp_path),
                "--json",
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert destination.read_text("utf-8") == "resource body"

    archive = tmp_path / "session.zip"
    assert (
        main(
            [
                "data",
                "export",
                "--kind",
                "sessions",
                "--id",
                session.session_id,
                "--path",
                str(archive),
                "--home",
                str(tmp_path),
                "--json",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["status"] == "ok"
    with ZipFile(archive) as exported:
        [resource] = json.loads(exported.read("manifest.json"))["data"]["records"][
            "session_resources"
        ]
        assert resource["resource_id"] == resource_id
        assert resource["name"] == source.name
        assert str(source.parent) not in json.dumps(resource)
        content = f"resources/{session.session_id}/{resource_id}/{source.name}"
        assert set(exported.namelist()) == {"manifest.json", "index.json", content}
        index = json.loads(exported.read("index.json"))
        assert index["kind"] == "sessions" and len(index["items"]) == 1
        assert exported.read(content) == b"resource body"

    assert (
        main(
            [
                "resource",
                "remove",
                session.session_id,
                resource_id,
                "--home",
                str(tmp_path),
                "--force",
                "--json",
            ]
        )
        == 0
    )
    removed = json.loads(capsys.readouterr().out)
    assert removed["content_collected"] is True
    assert not directory.exists()


def test_resource_export_rejects_managed_data_paths_and_honors_root_home(
    tmp_path, monkeypatch, capsys
):
    default_home = tmp_path / "default"
    target_home = tmp_path / "target"
    monkeypatch.setenv("OURO_HOME", str(default_home))
    assert main(["--home", str(target_home), "config", "agents", "--no-write", "--json"]) == 0
    capsys.readouterr()
    assert (target_home / "config" / "agents.json").exists()
    assert not (default_home / "config" / "agents.json").exists()

    with SQLiteStore(target_home) as store:
        session = store.ledger.create_session(SessionMeta(), SessionUiMeta()).meta
    source = tmp_path / "note.txt"
    source.write_bytes(b"payload")
    assert (
        main(
            [
                "--home",
                str(target_home),
                "resource",
                "import",
                session.session_id,
                str(source),
                "--json",
            ]
        )
        == 0
    )
    resource_id = json.loads(capsys.readouterr().out)["resource"]["resource_id"]
    agents_file = target_home / "config" / "agents.json"
    before = agents_file.read_bytes()
    assert (
        main(
            [
                "--home",
                str(target_home),
                "resource",
                "export",
                session.session_id,
                resource_id,
                str(agents_file),
                "--force",
                "--json",
            ]
        )
        != 0
    )
    assert "managed data paths" in capsys.readouterr().out
    assert agents_file.read_bytes() == before


def test_resource_import_media_override_is_checked_by_engine(tmp_path, capsys):
    with SQLiteStore(tmp_path) as store:
        sid = store.ledger.create_session(SessionMeta(), SessionUiMeta()).meta.session_id
    path = tmp_path / "unknown.data"
    path.write_bytes(b"resource")
    args = ["resource", "import", sid, str(path), "--home", str(tmp_path), "--json", "--media-type"]
    assert main([*args, "invalid"]) == 1
    assert "invalid media type" in json.loads(capsys.readouterr().out)["error"]
    assert main([*args, "text/plain"]) == 0
    assert json.loads(capsys.readouterr().out)["resource"]["media_type"] == "text/plain"
