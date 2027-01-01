import base64
import io

import pytest

from ouro.app.context import CompactionSettings
from ouro.kernel.content import unsupported_content_text
from ouro.kernel.errors import ConflictError, MediaCapacityError
from ouro.kernel.message import MessageRecord, context_frames
from ouro.kernel.run import RunRecord
from ouro.kernel.session import QueuedInput

from .support import Script, reply


class ImageProvider(Script):
    input_modalities = frozenset({"image"})


async def test_request_preview_follows_changed_media_capabilities(home, tmp_path):
    provider = ImageProvider()
    with home(provider) as h:
        sid = h.create()
        unused, image = [
            h.store.resources.put(sid, io.BytesIO(data), name="icon.png", media_type="image/png")
            for data in (b"unused", b"icon")
        ]
        (tmp_path / "resources" / sid / unused.resource_id / unused.name).unlink()
        item = QueuedInput({"resource_ids": [image.resource_id]})
        await h.sessions.enqueue(sid, item)
        assert h.sessions.cancel_input(sid, item.input_id)
        prefix = tuple(
            MessageRecord(role, [{"type": "text", "text": role}]) for role in ("user", "assistant")
        )
        picture = MessageRecord(
            "user",
            [{"type": "image", "resource_id": image.resource_id}],
            resource_ids=(image.resource_id,),
        )
        messages = (*prefix, picture, MessageRecord("user", "describe"))
        run = h.store.ledger.start_run(
            sid, RunRecord(sid, 0), consumed_input_ids=(), messages=messages
        )
        async with h.engine.open_attempt(sid) as attempt:
            attempt.attach(run)
            first = (await h.pipeline.prepare_turn(attempt)).request
            provider.input_modalities = frozenset()
            second = (await h.pipeline.prepare_turn(attempt)).request
            h.store.ledger.commit_turn_step(sid, run, messages=(), request_header=second.header)
        assert first.frames[1].messages[0].content[0]["uri"] == "data:image/png;base64,aWNvbg=="
        preview = h.context.inspect(sid, content=True)["provider_context"]["messages"]
        assert [m["content"][0]["text"] for m in preview] == [
            "user",
            "assistant",
            unsupported_content_text("image"),
            "describe",
        ]


@pytest.mark.parametrize("route", [None, "summary"])
async def test_compaction_preview_keeps_the_model_visible_media_omission(home, route, monkeypatch):
    from .support import Snapshot

    summary = Script(reply("<summary>earlier</summary>"))
    main = ImageProvider() if route else summary
    monkeypatch.setattr(
        Snapshot,
        "get_provider",
        lambda self, key: lambda options: summary if key == route else main,
    )
    with home(main) as h:
        sid = h.create()
        h.context.compaction = lambda: CompactionSettings(
            strategy="builtin.llm_summary", route=route
        )
        h.context.needs_compaction = lambda _: True
        image = h.store.resources.put(
            sid, io.BytesIO(b"image"), name="chart.png", media_type="image/png"
        )
        picture = MessageRecord(
            "user",
            [{"type": "image", "resource_id": image.resource_id}],
            resource_ids=(image.resource_id,),
        )
        run = h.store.ledger.start_run(
            sid,
            RunRecord(sid, 0),
            consumed_input_ids=(),
            messages=(picture, MessageRecord("user", "next")),
        )
        async with h.engine.open_attempt(sid) as attempt:
            attempt.attach(run)
            request = (await h.pipeline.prepare_turn(attempt, prompt="driver instructions")).request
        preview = h.context.inspect(sid, content=True)["provider_context"]
        assert preview["messages"][0]["content"] == [
            {"type": "text", "text": unsupported_content_text("image")}
        ]
        assert h.store.query.get_session(sid).state.media_elided_through_seq == 0
        assert "driver instructions" not in preview["system_prompt"]
        assert request.system_prompt.endswith("driver instructions")
        assert [m.text for frame in request.frames for m in frame.messages] == ["earlier", "next"]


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
        h.context.media.capacity = 6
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


def test_driver_receipt_does_not_release_media_from_an_open_model_exchange(home):
    with home(ImageProvider()) as h:
        h.context.media.capacity = 1
        frames = context_frames(
            (
                MessageRecord(
                    "user",
                    [
                        {
                            "type": "image",
                            "media_type": "image/png",
                            "uri": "data:image/png;base64,YWJj",
                        }
                    ],
                    seq=1,
                ),
                MessageRecord(
                    "assistant",
                    [{"type": "tool_call", "tool_call_id": "read"}],
                    seq=2,
                    turn_id="turn",
                ),
                MessageRecord(
                    "tool_result",
                    [{"type": "tool_result", "tool_call_id": "read", "producer": "driver"}],
                    seq=3,
                    turn_id="turn",
                ),
                MessageRecord("assistant", "waiting", seq=4, turn_id="turn"),
            )
        )
        with pytest.raises(MediaCapacityError):
            h.context.media.prepare(h.create(), frozenset({"image"}), frames, 0)


async def test_oversized_pending_media_fails_before_opening_resources_or_sending_request(
    home, monkeypatch
):
    provider = ImageProvider()
    with home(provider) as h:
        sid = h.create()
        ref = h.store.resources.put(
            sid, io.BytesIO(b"123456"), name="image.png", media_type="image/png"
        )
        h.context.media.capacity = 5

        def unexpected(*args):
            raise AssertionError("the resource must remain unopened")

        monkeypatch.setattr(h.store.resources, "open", unexpected)
        await h.sessions.enqueue(
            sid,
            QueuedInput(
                {
                    "content": [{"type": "image", "resource_id": ref.resource_id}],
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
        assert receipt.role == "harness" and receipt.meta.semantic_tag == "attachments"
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
        frames, captures = await h.pipeline.files.messages(sid, [item])
        with pytest.raises(ConflictError):
            h.store.ledger.start_run(
                sid, RunRecord(sid, 0), consumed_input_ids=(), messages=frames, captures=captures
            )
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
        path = tmp_path / "resources" / sid / ref.resource_id / ref.name
        path.write_bytes(edited)
        await h.sessions.enqueue(sid, QueuedInput({"text": "Review the image"}))
        assert (await h.engine.serve_one()).status == "completed"
        for request, expected in zip(provider.requests, (first, edited), strict=True):
            receipt = request.frames[0].messages[0]
            assert str(path) in receipt.text
            assert receipt.content[-1]["uri"] == "data:image/png;base64," + base64.b64encode(
                expected
            ).decode("ascii")


async def test_missing_upload_does_not_block_another_image_in_the_same_receipt(home, tmp_path):
    provider = ImageProvider(reply(), reply())
    with home(provider) as h:
        sid = h.create()
        note = h.store.resources.put(sid, io.BytesIO(b"note"), name="note", media_type="text/plain")
        image = h.store.resources.put(
            sid, io.BytesIO(b"\x89PNG\r\n\x1a\n"), name="chart.png", media_type="image/png"
        )
        await h.sessions.enqueue(
            sid, QueuedInput({"resource_ids": [note.resource_id, image.resource_id]})
        )
        assert (await h.engine.serve_one()).status == "completed"
        (tmp_path / "resources" / sid / note.resource_id / note.name).unlink()
        await h.sessions.enqueue(sid, QueuedInput({"text": "Describe the chart"}))
        assert (await h.engine.serve_one()).status == "completed"
        receipt = provider.requests[-1].frames[0].messages[0]
        assert "Read failed" in receipt.text
        assert receipt.content[-1]["uri"] == "data:image/png;base64,iVBORw0KGgo="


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
        first = tmp_path / "resources" / sid / refs[0].resource_id / refs[0].name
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


@pytest.mark.parametrize(
    "uri",
    ["https://example.test/image", "http://example.test/image", "data:image/png;base64,YWJjZA=="],
)
def test_implicit_image_mime_and_raw_byte_limit(home, uri):
    with home(ImageProvider()) as h:
        h.context.media.capacity = 4
        frames = context_frames((MessageRecord("user", [{"type": "image", "uri": uri}], seq=1),))
        result, boundary = h.context.media.prepare(h.create(), frozenset({"image"}), frames, 0)
        assert result[0].messages[0].content[0]["uri"] == uri and boundary == 0


@pytest.mark.parametrize(
    ("allowed", "mime", "boundary", "expected"),
    [
        ((), "image/png", 0, "view images"),
        (("image",), "image/xyz", 0, "Supported formats"),
        (("image",), "image/png", 1, "Historical image"),
    ],
)
def test_oversized_media_obeys_projection(home, allowed, mime, boundary, expected):
    with home(ImageProvider()) as h:
        frames = context_frames(
            (
                MessageRecord(
                    "user",
                    [
                        {
                            "type": "text",
                            "oversized_media": "image",
                            "media_type": mime,
                            "observed_size": 30_000_000,
                            "text": "Provide a smaller media file.",
                        }
                    ],
                    seq=1,
                ),
            )
        )
        result, _ = h.context.media.prepare(h.create(), frozenset(allowed), frames, boundary)
        assert expected in result[0].messages[0].content[0]["text"]


@pytest.mark.parametrize(
    ("uri", "expected"),
    [
        ("HTTP://Host/Path", "http://Host/Path"),
        ("hTtPs://Host/Path", "https://Host/Path"),
        ("DATA:image/png;BASE64,YQ==", "data:image/png;base64,YQ=="),
        ("Data:image/png,%61", "data:image/png;base64,YQ=="),
    ],
)
def test_projection_normalizes_only_uri_scheme_and_encoding(home, uri, expected):
    with home(ImageProvider()) as h:
        h.context.media.capacity = 1
        frames = context_frames((MessageRecord("user", [{"type": "image", "uri": uri}], seq=1),))
        result, _ = h.context.media.prepare(h.create(), frozenset({"image"}), frames, 0)
        assert result[0].messages[0].content[0]["uri"] == expected
        assert frames[0].messages[0].content[0]["uri"] == uri


@pytest.mark.parametrize("suffix", ["", ",=", ",==", ",a===", ",YQ=A", ",!!!!"])
def test_invalid_data_uri_is_omitted_without_subsidizing_other_media(home, suffix):
    with home(ImageProvider()) as h:
        h.context.media.capacity = 1
        invalid = {
            "type": "image",
            "uri": "data:image/png;base64" + suffix,
            "media_type": "image/png",
        }
        frames = context_frames((MessageRecord("user", [invalid], seq=1),))
        sid = h.create()
        result, _ = h.context.media.prepare(sid, frozenset({"image"}), frames, 0)
        assert "Invalid image data URI" in result[0].messages[0].content[0]["text"]
        valid = {"type": "image", "uri": "data:image/png;base64,YWI="}
        frames = context_frames((MessageRecord("user", [invalid, valid], seq=1),))
        with pytest.raises(MediaCapacityError):
            h.context.media.prepare(sid, frozenset({"image"}), frames, 0)


@pytest.mark.parametrize(
    ("kind", "mime", "prefix"),
    [
        ("audio", "audio/wav", "DATA:AUDIO/WAV;BASE64"),
        ("audio", "audio/wav", "data:audio/wav;charset=utf-8;base64"),
        ("video", "video/mp4", "data:video/mp4;codecs=avc1;base64"),
        ("image", "image/png", "DATA:IMAGE/PNG;BASE64"),
        ("audio", "audio/wav", "data:audio/wav"),
    ],
)
@pytest.mark.parametrize("stored", [True, False])
def test_media_projection_provides_canonical_codec_input(home, kind, mime, prefix, stored):
    with home(ImageProvider()) as h:
        sid = h.create()
        ids = ()
        if stored:
            ref = h.store.resources.put(
                sid, io.BytesIO(b"a"), name="media", media_type=mime.upper()
            )
            ids = (ref.resource_id,)
            block = {"type": kind, "resource_id": ids[0], "uri_prefix": prefix}
        else:
            block = {
                "type": kind,
                "uri": prefix + (",YQ==" if prefix.lower().endswith(";base64") else ",a"),
            }
        frames = context_frames((MessageRecord("user", [block], resource_ids=ids, seq=1),))
        result, _ = h.context.media.prepare(sid, frozenset({kind}), frames, 0)
        assert result[0].messages[0].content == [
            {"type": kind, "media_type": mime, "uri": f"data:{mime};base64,YQ=="}
        ]


@pytest.mark.parametrize(
    ("kind", "uri"),
    [("audio", "https://host/sound.wav"), ("image", "file:///local"), ("video", "file:///local")],
)
def test_unusable_media_source_is_explained_to_model(home, kind, uri):
    with home(ImageProvider()) as h:
        frames = context_frames((MessageRecord("user", [{"type": kind, "uri": uri}], seq=1),))
        result, _ = h.context.media.prepare(h.create(), frozenset({kind}), frames, 0)
        assert f"Unsupported {kind} URI" in result[0].messages[0].content[0]["text"]


async def test_inspection_and_chat_encode_the_same_normalized_media(home):
    from ouro.kernel.provider_input import model_message
    from ouro.providers.openai_chat_completions.codec import messages_to_chat_completions

    provider = Script()
    provider.input_modalities = frozenset({"audio", "video"})
    with home(provider) as h:
        sid = h.create()
        source = MessageRecord(
            "user",
            [
                {"type": "audio", "uri": "DATA:AUDIO/WAV;BASE64,YQ=="},
                {
                    "type": "video",
                    "uri": "HTTPS://example.org/Movie",
                    "media_type": "VIDEO/MP4;codecs=avc1",
                },
                {"type": "audio", "uri": "https://example.org/sound"},
            ],
        )
        run = h.store.ledger.start_run(
            sid, RunRecord(sid, 0), consumed_input_ids=(), messages=(source,)
        )
        async with h.engine.open_attempt(sid) as attempt:
            attempt.attach(run)
            request = (await h.pipeline.prepare_turn(attempt)).request
            h.store.ledger.commit_turn_step(sid, run, messages=(), request_header=request.header)
        prepared = request.frames[0].messages[0]
        preview = h.context.inspect(sid, content=True)["provider_context"]["messages"][0]
        assert preview["content"] == prepared.content
        [wire] = messages_to_chat_completions(
            [model_message(prepared)], system_prompt="", provider_id="p", model_id="m"
        )
        audio, video, omission = wire["content"]
        assert audio["input_audio"] == {"format": "wav", "data": "YQ=="}
        assert video["video_url"]["url"] == "https://example.org/Movie"
        assert "Unsupported audio URI" in omission["text"]
