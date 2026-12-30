"""Publish uploaded files and workspace references as one canonical input frame."""

import asyncio
import json
import mimetypes
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import replace
from pathlib import Path
from typing import BinaryIO

from ouro.kernel.attachment_projection import decode_slice, file_media_type, text_encoding
from ouro.kernel.content import MAX_MEDIA_BYTES
from ouro.kernel.errors import ConflictError
from ouro.kernel.message import MessageRecord, ResourceCapture, ResourceRef
from ouro.kernel.ports.storage import ResourceStorePort
from ouro.kernel.session import INPUT_REFERENCE_LIMIT, QueuedInput
from ouro.kernel.values import JsonObject, new_id

from .inputs import input_message


def describe(
    stream: BinaryIO,
    name: str,
    size: int,
    media_type: str,
    location: str,
    budget: int,
    *,
    resource_id: str | None = None,
    captures: list[ResourceCapture] | None = None,
) -> tuple[list[JsonObject], int]:
    head = stream.read(min(size, max(512, budget)))
    media = file_media_type(head)
    mime = media or media_type
    header = (
        f"File: {json.dumps(name, ensure_ascii=False)}\n{location}\n"
        f"Media type: {mime}; size: {size} bytes\n"
    )
    if media:
        block: JsonObject = {"type": media.partition("/")[0], "media_type": media}
        if resource_id:
            block["resource_id"] = resource_id
        elif size <= MAX_MEDIA_BYTES and captures is not None:
            stream.seek(0)
            data = stream.read(size)
            ref = ResourceRef(new_id("res"), len(data), name, media, internal=True)
            captures.append(ResourceCapture(ref, data))
            block["resource_id"] = ref.resource_id
        else:
            return [
                {
                    "type": "text",
                    "text": header + "Provide a smaller media file.",
                    "oversized_media": media.partition("/")[0],
                    "media_type": media,
                    "observed_size": size,
                }
            ], 0
        return [{"type": "text", "text": header}, block], 0
    encoding = text_encoding(head)
    if media_type.partition("/")[0] in {"image", "audio", "video"} or encoding is None:
        return [{"type": "text", "text": header + "Representation: reference only"}], 0
    if budget < 1024 and size > budget:
        return [{"type": "text", "text": header + "Text preview budget exhausted."}], 0
    full = size <= budget
    edge = budget // (3 if encoding.startswith("utf-16") else 2)
    windows = [(0, head)] if full else [(0, head[:edge])]
    if not full:
        stream.seek(size - edge)
        windows.append((stream.tell(), stream.read(edge)))
    try:
        slices = [
            decode_slice(value, encoding, offset=offset, final=offset + len(value) == size)
            for offset, value in windows
        ]
    except UnicodeDecodeError:
        return [{"type": "text", "text": header + "Unsupported text encoding"}], 0
    used = sum(len(text.encode("utf-8")) for text, _, _ in slices)
    if used > budget and full:
        windows = [(0, head[:edge]), (len(head) - edge, head[-edge:])]
        slices = [
            decode_slice(value, encoding, offset=offset, final=offset + len(value) == size)
            for offset, value in windows
        ]
        used = sum(len(text.encode("utf-8")) for text, _, _ in slices)
        full = False
    parts = [
        header
        + f"Encoding: {encoding}\nRepresentation: "
        + ("full text" if full else "head/tail preview")
    ]
    for i, (text, start, end) in enumerate(slices):
        if i:
            parts.append(
                f"[omitted bytes {slices[i - 1][2]}..{start}; read the file path for more]"
            )
        parts.append(f"[bytes {start}..{end}, end exclusive]\n{text}")
    return [{"type": "text", "text": "\n".join(parts)}], used


def project_uploads(
    resources: ResourceStorePort, sid: str, message: MessageRecord
) -> MessageRecord:
    """Resolve upload previews and local paths for the session making the request."""
    uploads = message.meta.upload_blocks
    if not uploads or not isinstance(message.content, list):
        return message
    remaining = message.meta.upload_budget
    blocks: list[JsonObject] = []
    for index, block in enumerate(message.content):
        entry = uploads.get(str(index))
        if not isinstance(entry, dict):
            blocks.append(block)
            continue
        rid = str(entry["resource_id"])
        try:
            with resources.open(sid, rid) as stream:
                location = f"Source: Session attachment\nResource: {rid}\nPath: {stream.name}"
                size = stream.seek(0, 2)
                stream.seek(0)
                parts, used = describe(
                    stream,
                    str(entry["name"]),
                    size,
                    str(entry["media_type"]),
                    location,
                    remaining,
                    resource_id=rid,
                )
        except OSError as exc:
            blocks.append({"type": "text", "text": f"{block['text']}\nRead failed: {exc}"})
            continue
        blocks.extend(parts)
        remaining -= used
    return replace(message, content=blocks)


class InputFiles:
    def __init__(
        self,
        resources: ResourceStorePort,
        open_reference: Callable[[Path], AbstractContextManager[BinaryIO]],
    ) -> None:
        self.resources = resources
        self.open_reference = open_reference

    def admit(self, sid: str, workspace: str | None, item: QueuedInput, *, prepared: bool) -> None:
        message = input_message(item)
        if message.resource_ids:
            owned = {
                r.resource_id
                for r in self.resources.list(sid, prepared=prepared, ids=message.resource_ids)
            }
            if missing := set(message.resource_ids) - owned:
                raise ConflictError(f"resource does not belong to this session: {min(missing)}")
        attachments = item.payload.get("attachments", [])
        if not isinstance(attachments, list):
            raise ValueError("attachments must be a list")
        if len(attachments) > INPUT_REFERENCE_LIMIT:
            raise ValueError(f"A message can contain at most {INPUT_REFERENCE_LIMIT} attachments")
        for file in attachments:
            if not isinstance(file, dict):
                raise ValueError("invalid file item")
            if file.get("kind") == "reference":
                path, bound = file.get("path"), file.get("workspace")
                if not isinstance(path, str) or not Path(path).is_absolute():
                    raise ValueError("file reference requires an absolute path")
                if bound is not None and (not workspace or bound != workspace):
                    raise ConflictError("file reference belongs to a different workspace")
            elif (
                file.get("kind") != "upload" or file.get("resource_id") not in message.resource_ids
            ):
                raise ValueError("upload requires an attached resource identity")

    async def messages(
        self, sid: str, entries: list[QueuedInput]
    ) -> tuple[tuple[MessageRecord, ...], tuple[ResourceCapture, ...]]:
        captures: list[ResourceCapture] = []
        result: list[MessageRecord] = []
        for item in entries:
            body = input_message(item)
            if body.resource_ids or item.payload.get("attachments"):
                result.extend(await asyncio.to_thread(self._frame, sid, item, body, captures))
            else:
                result.append(body)
        return tuple(result), tuple(captures)

    def _frame(
        self, sid: str, item: QueuedInput, body: MessageRecord, captures: list[ResourceCapture]
    ) -> tuple[MessageRecord, ...]:
        start = len(captures)
        attachments = item.payload.get("attachments", [])
        files = (
            [f for f in attachments if isinstance(f, dict)] if isinstance(attachments, list) else []
        )
        represented = (
            {
                b.get("resource_id")
                for b in body.content
                if isinstance(b, dict) and isinstance(b.get("resource_id"), str)
            }
            if isinstance(body.content, list)
            else set()
        )
        listed = [f.get("resource_id") for f in files]
        files.extend(
            {"kind": "upload", "resource_id": rid}
            for rid in body.resource_ids
            if rid not in represented and rid not in listed
        )
        if not files:
            return (body,)
        inventory = (
            {r.resource_id: r for r in self.resources.list(sid, ids=body.resource_ids)}
            if body.resource_ids
            else {}
        )
        receipt: list[JsonObject] = []
        uploads: JsonObject = {}
        left = 8192
        for file in files:
            if file["kind"] == "reference":
                path = Path(str(file["path"]))
                location = f"Source: File reference\nPath: {path}"
                try:
                    with self.open_reference(path) as stream:
                        size = stream.seek(0, 2)
                        stream.seek(0)
                        parts, used = describe(
                            stream,
                            str(file.get("name") or path.name),
                            size,
                            mimetypes.guess_file_type(path)[0] or "application/octet-stream",
                            location,
                            left,
                            captures=captures,
                        )
                except OSError as exc:
                    parts, used = [{"type": "text", "text": f"{location}\nRead failed: {exc}"}], 0
            else:
                rid = str(file["resource_id"])
                ref = inventory[rid]
                uploads[str(len(receipt))] = {
                    "resource_id": rid,
                    "name": ref.name,
                    "media_type": ref.media_type,
                }
                parts = [
                    {
                        "type": "text",
                        "text": f"File: {ref.name}\nSource: Session attachment\nResource: {rid}",
                    }
                ]
                used = 0
            receipt.extend(parts)
            left -= used

        meta = replace(
            body.meta, session_input_batch_id=body.meta.session_input_batch_id or item.input_id
        )
        has_body = body.has_body
        frame = MessageRecord(
            "harness",
            receipt,
            input_id=None if has_body else item.input_id,
            resource_ids=body.resource_ids + tuple(c.ref.resource_id for c in captures[start:]),
            meta=replace(
                meta,
                upload_blocks=uploads,
                upload_budget=left if uploads else 0,
                semantic_tag="attachments",
                input_receipt_for=item.input_id,
                references={} if has_body else meta.references,
            ),
        )
        if not has_body:
            return (frame,)
        return frame, replace(
            body,
            meta=meta,
            resource_ids=tuple(rid for rid in body.resource_ids if rid in represented),
        )
