from __future__ import annotations

from io import BytesIO
from zipfile import ZipFile

import pytest

from ouro.adapters.sqlite import SQLiteStore
from ouro.kernel.message import MessageRecord
from ouro.kernel.run import RunRecord
from ouro.transfer.service import DataTransferRequest, DataTransferService
from tests.transfer.transfer_data import create_session


def test_export_selection_lists_sessions_without_creating_an_archive(tmp_path):
    create_session(tmp_path, "ses_one", "One")
    service = DataTransferService(tmp_path)

    items = service.selection_items(
        DataTransferRequest(action="export", kind="sessions", path=tmp_path / "sessions.zip")
    )
    assert [(item.identity, item.label) for item in items] == [("ses_one", "One")]
    assert not (tmp_path / "sessions.zip").exists()


@pytest.mark.parametrize("indexed", [True, False])
def test_import_selection_supports_archives_with_and_without_an_index(tmp_path, indexed):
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
    target = tmp_path / "target"
    service = DataTransferService(target)
    assert service.archive_kind(archive) == "sessions"
    items = service.selection_items(
        DataTransferRequest(action="import", kind="sessions", path=archive)
    )
    assert [(item.identity, item.label) for item in items] == [("ses_one", "One")]
    assert not target.exists()
