import base64
import io

import pytest

from ouro.kernel.errors import ConflictError
from ouro.kernel.message import context_frames
from ouro.kernel.run import RunRecord
from ouro.kernel.session import QueuedInput

from .support import Script, reply


class ImageProvider(Script):
    input_modalities = frozenset({"image"})


async def test_media_selection_survives_restart_and_reads_only_retained_bytes(home, monkeypatch):
    with home(ImageProvider(reply())) as h:
        sid = h.create()
        first = h.store.resources.put(
            sid, io.BytesIO(b"abcdef"), name="first.png", media_type="image/png"
        )
        second = h.store.resources.put(
            sid, io.BytesIO(b"123456"), name="second.png", media_type="image/png"
        )

        def image(ref):
            return QueuedInput(
                {
                    "content": [{"type": "image", "resource_id": ref.resource_id}],
                    "resource_ids": [ref.resource_id],
                }
            )

        await h.sessions.enqueue(sid, image(first))
        assert (await h.engine.serve_one()).status == "completed"
    provider = ImageProvider(reply(), reply())
    with home(provider) as h:
        h.context.media.capacity = 10
        opened = []
        original = h.store.resources.open

        def open_resource(session_id, resource_id):
            opened.append(resource_id)
            return original(session_id, resource_id)

        monkeypatch.setattr(h.store.resources, "open", open_resource)
        await h.sessions.enqueue(sid, image(second))
        assert (await h.engine.serve_one()).status == "completed"
        assert opened == [second.resource_id]
        frames = provider.requests[0].frames
        assert "Historical image" in frames[0].messages[0].content[0]["text"]
        assert frames[-1].messages[-1].content[0]["uri"] == "data:image/png;base64,MTIzNDU2"
        boundary = h.store.query.get_session(sid).state.media_elided_through_seq
        assert boundary == frames[0].messages[-1].seq
        h.context.media.capacity = 30
        await h.sessions.enqueue(sid, QueuedInput({"text": "describe"}))
        assert (await h.engine.serve_one()).status == "completed"
        assert opened == [second.resource_id] * 2
        assert (
            h.store.query.list_messages(sid).messages[0].content[0]["resource_id"]
            == first.resource_id
        )


async def test_oversized_pending_media_fails_before_opening_resources_or_sending_request(
    home, monkeypatch
):
    provider = ImageProvider()
    with home(provider) as h:
        sid = h.create()
        ref = h.store.resources.put(
            sid, io.BytesIO(b"123456"), name="image.png", media_type="image/png"
        )
        h.context.media.capacity = 7

        def unexpected(*args):
            raise AssertionError("the resource must remain unopened")

        monkeypatch.setattr(h.store.resources, "open", unexpected)
        await h.sessions.enqueue(
            sid,
            QueuedInput(
                {
                    "content": [{"type": "image", "ref": ref.resource_id}],
                    "resource_ids": [ref.resource_id],
                }
            ),
        )
        end = await h.engine.serve_one()
        assert end.termination_reason == "failed" and "Split the input" in end.error
        assert not provider.requests
        assert h.store.query.get_session(sid).state.media_elided_through_seq == 0


async def test_file_references_observe_consumption_and_commit_one_complete_frame(home, tmp_path):
    path = tmp_path / "notes.txt"
    path.write_text("Before queuing.", encoding="utf8")
    with home(Script(reply())) as h:
        sid = h.create()
        item = QueuedInput(
            {
                "text": "Read this.",
                "attachments": [
                    {"kind": "reference", "path": str(path), "name": "notes.txt"},
                ],
            }
        )
        await h.sessions.enqueue(sid, item)
        path.write_text("After queuing.", encoding="utf8")
        run = await h.engine.serve_one()
        assert run.status == "completed"
        receipt, user, assistant = h.store.query.list_messages(sid).messages
        assert receipt.role == "harness" and receipt.meta["semantic_tag"] == "attachments"
        assert "After queuing." in receipt.text and str(path) in receipt.text
        assert user.text == "Read this."
        assert not h.store.resources.list(sid)
        frames = context_frames((receipt, user, assistant))
        assert frames[0].messages[:2] == (receipt, user)
        cut = h.sessions.truncate(sid, user.message_id, assistant.message_id)
        assert cut.first_removed_id == receipt.message_id
        assert not h.store.query.list_messages(sid).messages


async def test_referenced_media_is_owned_by_the_committed_message_and_keeps_observed_bytes(
    home, tmp_path
):
    path = tmp_path / "icon.png"
    data = b"\x89PNG\r\n\x1a\n" + bytes(8192)
    path.write_bytes(data)
    provider = ImageProvider(reply())
    with home(provider) as h:
        sid = h.create()
        item = QueuedInput(
            {"attachments": [{"kind": "reference", "path": str(path), "name": path.name}]}
        )
        await h.sessions.enqueue(sid, item)
        frames = await h.pipeline.files.messages(sid, [item])
        with pytest.raises(ConflictError):
            h.store.ledger.start_run(sid, RunRecord(sid, 0), consumed_input_ids=(), messages=frames)
        assert h.store.resources.list(sid) == []
        assert not list((tmp_path / "resources").glob("*"))
        run = await h.engine.serve_one()
        assert run.status == "completed"
        path.unlink()
        receipt = h.store.query.list_messages(sid).messages[0]
        assert receipt.input_id == item.input_id and receipt.role == "harness"
        [rid] = receipt.resource_ids
        image = receipt.content[-1]
        assert image == {"type": "image", "media_type": "image/png", "resource_id": rid}
        with h.store.resources.open(sid, rid) as stored:
            assert stored.read() == data
        [sent] = provider.requests[0].frames[0].messages
        assert sent.content[-1]["uri"] == "data:image/png;base64," + base64.b64encode(data).decode(
            "ascii"
        )


async def test_unavailable_reference_reports_its_path_and_keeps_the_user_input(home, tmp_path):
    path = tmp_path / "missing.txt"
    with home(Script(reply())) as h:
        sid = h.create()
        await h.sessions.enqueue(
            sid,
            QueuedInput(
                {
                    "text": "Inspect",
                    "attachments": [
                        {"kind": "reference", "path": str(path), "name": path.name},
                    ],
                }
            ),
        )
        assert (await h.engine.serve_one()).status == "completed"
        receipt, body, _ = h.store.query.list_messages(sid).messages
        assert str(path) in receipt.text and "Read failed" in receipt.text
        assert body.text == "Inspect"


async def test_upload_media_is_resolved_from_the_current_session_file(home, tmp_path):
    provider = ImageProvider(reply(), reply())
    first = b"\x89PNG\r\n\x1a\n" + bytes(128)
    edited = first[:-1] + b"x"
    with home(provider) as h:
        sid = h.create()
        ref = h.store.resources.put(sid, io.BytesIO(first), name="icon.png", media_type="image/png")
        await h.sessions.enqueue(sid, QueuedInput({"resource_ids": [ref.resource_id]}))
        assert (await h.engine.serve_one()).status == "completed"
        path = tmp_path / "resources" / sid / ref.resource_id
        path.write_bytes(edited)
        await h.sessions.enqueue(sid, QueuedInput({"text": "Review the image"}))
        assert (await h.engine.serve_one()).status == "completed"
        for request, expected in zip(provider.requests, (first, edited), strict=True):
            receipt = request.frames[0].messages[0]
            assert str(path) in receipt.text
            assert receipt.content[-1]["uri"] == "data:image/png;base64," + base64.b64encode(
                expected
            ).decode("ascii")


async def test_edited_uploads_share_one_preview_budget_and_report_missing_files(home, tmp_path):
    provider = Script(reply(), reply(), reply())
    with home(provider) as h:
        sid = h.create()
        refs = [
            h.store.resources.put(sid, io.BytesIO(data), name="notes.txt", media_type="text/plain")
            for data in (b"start", b"tail")
        ]
        item = QueuedInput({"resource_ids": [ref.resource_id for ref in refs]})
        await h.sessions.enqueue(sid, item)
        assert (await h.engine.serve_one()).status == "completed"
        assert "tail" in provider.requests[0].frames[0].messages[0].text
        first = tmp_path / "resources" / sid / refs[0].resource_id
        first.write_bytes(b"x" * 8192)
        await h.sessions.enqueue(sid, QueuedInput({"text": "Check both files"}))
        assert (await h.engine.serve_one()).status == "completed"
        preview = provider.requests[1].frames[0].messages[0].text
        assert "x" * 8192 in preview and "Text preview budget exhausted" in preview
        first.unlink()
        await h.sessions.enqueue(sid, QueuedInput({"text": "Review remaining notes"}))
        assert (await h.engine.serve_one()).status == "completed"
        preview = provider.requests[2].frames[0].messages[0].text
        assert "Read failed" in preview and "tail" in preview
