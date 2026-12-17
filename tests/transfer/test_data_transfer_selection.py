from __future__ import annotations

from io import BytesIO
from zipfile import ZipFile

import pytest

from ouro.adapters.sqlite import SQLiteStore
from ouro.adapters.sqlite.query import SessionQueries
from ouro.kernel.message import MessageRecord
from ouro.kernel.run import RunRecord
from ouro.transfer.service import DataTransferRequest, DataTransferService
from tests.transfer.transfer_data import create_session


def test_export_selection_reads_catalog_without_opening_sessions(tmp_path, monkeypatch):
    create_session(tmp_path, "ses_one", "One")
    service = DataTransferService(tmp_path)

    def forbidden(*args, **kwargs):
        pytest.fail("selection must not read canonical session state")

    monkeypatch.setattr(SessionQueries, "get_session", forbidden)
    items = service.selection_items(
        DataTransferRequest(action="export", kind="sessions", path=tmp_path / "sessions.zip")
    )
    assert [(item.identity, item.label) for item in items] == [("ses_one", "One")]


@pytest.mark.parametrize("indexed", [True, False])
def test_import_selection_reads_only_selection_member(tmp_path, monkeypatch, indexed):
    source = tmp_path / "source"
    create_session(source, "ses_one", "One")
    with SQLiteStore(source) as store:
        run = store.ledger.start_run(
            "ses_one",
            RunRecord("ses_one", 0),
            consumed_input_ids=(),
            messages=(MessageRecord("user", "large history " * 10000),),
        )
        store.ledger.finish_run("ses_one", run.transition("completed"))
        store.resources.put(
            "ses_one", BytesIO(b"attachment " * 10000), name="file.txt", media_type="text/plain"
        )
    archive = tmp_path / "sessions.zip"
    DataTransferService(source).transfer(
        DataTransferRequest(action="export", kind="sessions", path=archive)
    )
    if not indexed:
        with ZipFile(archive) as reader:
            members = {
                entry.filename: reader.read(entry)
                for entry in reader.infolist()
                if entry.filename != "index.json"
            }
        with ZipFile(archive, "w") as writer:
            for name, content in members.items():
                writer.writestr(name, content)
    read = ZipFile.read
    reads = []

    def checked_read(reader, name, *args, **kwargs):
        assert name == ("index.json" if indexed else "manifest.json")
        reads.append(name)
        return read(reader, name, *args, **kwargs)

    monkeypatch.setattr(ZipFile, "read", checked_read)
    target = tmp_path / "target"
    service = DataTransferService(target)
    assert service.archive_kind(archive) == "sessions"
    items = service.selection_items(
        DataTransferRequest(action="import", kind="sessions", path=archive)
    )
    assert [(item.identity, item.label) for item in items] == [("ses_one", "One")]
    assert len(reads) == 2
    assert not target.exists()
