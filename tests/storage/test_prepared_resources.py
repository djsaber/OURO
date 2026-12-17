import io

import pytest

from ouro.adapters.sqlite import SQLiteStore
from ouro.kernel.errors import ConflictError, MissingRecordError
from ouro.kernel.session import QueuedInput, SessionMeta, SessionUiMeta


def test_first_input_adopts_only_its_resources_and_rolls_back_on_failure(tmp_path):
    with SQLiteStore(tmp_path) as store:

        def stage(sid):
            return store.resources.put(
                sid, io.BytesIO(b"shared"), name="note.txt", media_type="text/plain", prepared=True
            )

        a, b, other = stage("draft"), stage("draft"), stage("other")
        with pytest.raises(MissingRecordError):
            store.query.get_session("draft")
        with pytest.raises(ConflictError):
            store.ledger.create_session(
                SessionMeta("draft"),
                SessionUiMeta(),
                QueuedInput({"resource_ids": [a.resource_id, other.resource_id]}),
            )
        assert {r.resource_id for r in store.resources.list("draft", prepared=True)} == {
            a.resource_id,
            b.resource_id,
        }
        store.ledger.create_session(
            SessionMeta("draft"), SessionUiMeta(), QueuedInput({"resource_ids": [a.resource_id]})
        )
        assert store.resources.list("draft") == [a]
        assert store.resources.list("draft", prepared=True) == [b]
        store.resources.release_prepared("draft", ())
        draft = tmp_path / "resources" / "draft"
        assert not (draft / b.resource_id).exists()
        assert (draft / a.resource_id / "note.txt").read_bytes() == b"shared"
        store.ledger.trash_tree("draft", ("draft",))
        with store.resources.open("other", other.resource_id, prepared=True) as retained:
            assert retained.read() == b"shared"
        store.resources.release_prepared("other", ())
        assert not (tmp_path / "resources" / "other").exists()
