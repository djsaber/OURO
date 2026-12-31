"""Select complete historical frames before reading retained resource bytes."""

import base64
import re
from collections.abc import Iterator
from dataclasses import replace

from ouro.kernel.content import (
    MAX_MEDIA_BYTES,
    MEDIA_FORMATS,
    media_data_uri,
    media_format_omission,
    unsupported_content_text,
)
from ouro.kernel.errors import MediaCapacityError
from ouro.kernel.message import AtomicFrame, MessageRecord, pending_requests
from ouro.kernel.ports.storage import ResourceStorePort
from ouro.kernel.values import JsonObject


def _base64_header(prefix: str) -> str:
    # Preserve MIME parameters verbatim while normalizing the scheme and encoding marker.
    media = prefix.partition(":")[2].rpartition(";")[0]
    return f"data:{media};base64"


def resource_uri(
    resources: ResourceStorePort, session_id: str, resource_id: str, mime: str, prefix: str | None
) -> str:
    with resources.open(session_id, resource_id) as stream:
        encoded = base64.b64encode(stream.read()).decode("ascii")
    header = _base64_header(prefix) if prefix else f"data:{mime};base64"
    return f"{header},{encoded}"


def _inline_media(uri: str) -> tuple[str, str, int] | None:
    header, separator, data = uri.partition(",")
    if not separator or not data:
        return None
    mime = header[5:].partition(";")[0].lower()
    if header.lower().endswith(";base64") and "%" not in data and not re.search(r"\s", data):
        # Count only complete, valid quartets without decoding a second media buffer.
        if len(data) % 4 or not re.fullmatch(r"[A-Za-z0-9+/]+={0,2}", data):
            return None
        padding = 2 if data.endswith("==") else int(data.endswith("="))
        size = len(data) // 4 * 3 - padding
        if not uri.startswith("data:") or not header.endswith(";base64"):
            uri = f"{_base64_header(header)},{data}"
        return uri, mime, size
    decoded = media_data_uri(uri)
    if not decoded or not decoded[1]:
        return None
    prefix, raw = decoded
    return f"{_base64_header(prefix)},{base64.b64encode(raw).decode('ascii')}", mime, len(raw)


def _blocks(message: MessageRecord) -> Iterator[JsonObject]:
    if isinstance(message.content, list):
        for block in message.content:
            if block.get("type") == "tool_result" and isinstance(
                result := block.get("result"), dict
            ):
                if isinstance(parts := result.get("content"), list):
                    yield from (part for part in parts if isinstance(part, dict))
            else:
                yield block


def _pending_index(frames: tuple[AtomicFrame, ...]) -> int:
    """Protect unfinished tool exchanges when older media must be elided."""
    # context_frames keeps every open exchange in the same atomic frame.
    for index in range(len(frames) - 1, -1, -1):
        messages = frames[index].messages
        for message in reversed(messages):
            if message.role != "assistant" or not message.turn_id or message.meta.incomplete:
                continue
            if message is messages[-1] and not pending_requests(messages):
                return index + 1
            return index
    return 0


class MediaProjection:
    def __init__(
        self,
        resources: ResourceStorePort,
        capacity: int = MAX_MEDIA_BYTES,
    ) -> None:
        self.resources = resources
        self.capacity = capacity

    def prepare(
        self,
        session_id: str,
        allowed: frozenset[str],
        frames: tuple[AtomicFrame, ...],
        boundary: int,
    ) -> tuple[tuple[AtomicFrame, ...], int]:
        media_frames: dict[int, set[str]] = {}
        omissions: dict[int, str] = {}
        refs: dict[int, str] = {}
        normalized: dict[int, str] = {}
        candidates = []
        for index, frame in enumerate(frames):
            for message in frame.messages:
                for block in _blocks(message):
                    kind = block.get("oversized_media") or block.get("type")
                    if not isinstance(kind, str) or kind not in MEDIA_FORMATS:
                        continue
                    media_frames.setdefault(index, set()).add(message.message_id)
                    if message.seq <= boundary:
                        continue
                    if kind not in allowed:
                        omissions[id(block)] = unsupported_content_text(kind)
                        continue
                    ref_id = block.get("resource_id")
                    if isinstance(ref_id, str):
                        if ref_id not in message.resource_ids:
                            raise ValueError("media is not attached to the message")
                        refs[id(block)] = ref_id
                    candidates.append((index, kind, block))
        if not media_frames:
            return frames, boundary

        inventory = (
            {
                ref.resource_id: ref
                for ref in self.resources.list(session_id, ids=tuple(refs.values()))
            }
            if refs
            else {}
        )
        sizes = [0] * len(frames)
        for index, kind, block in candidates:
            mime = block.get("media_type")
            if block.get("oversized_media"):
                size = self.capacity + 1
            elif id(block) in refs:
                ref = inventory[refs[id(block)]]
                mime = mime or ref.media_type
                size = ref.size
            else:
                uri = str(block.get("uri") or "")
                scheme = uri[:8].lower()
                if scheme.startswith(("http://", "https://")):
                    protocol, rest = uri.split(":", 1)
                    normalized[id(block)] = protocol.lower() + ":" + rest
                    if not mime and kind == "image":
                        continue
                    size = 0
                elif scheme.startswith("data:"):
                    inline = _inline_media(uri)
                    if inline is None:
                        omissions[id(block)] = f"Invalid {kind} data URI. The {kind} was not sent."
                        continue
                    normalized[id(block)], inferred, size = inline
                    mime = mime or inferred
                else:
                    size = len(uri)
            if reason := media_format_omission(kind, str(mime)):
                omissions[id(block)] = reason
            else:
                sizes[index] += size
        remaining = sum(sizes)
        if remaining > self.capacity:
            pending_index = _pending_index(frames)
            pending = sum(sizes[pending_index:])
            if pending > self.capacity:
                raise MediaCapacityError(
                    f"Pending media exceeds {self.capacity} bytes. "
                    "Split the input or use smaller media."
                )
            for frame, size in zip(frames[:pending_index], sizes, strict=False):
                if size:
                    remaining -= size
                    boundary = frame.messages[-1].seq
                    if remaining <= max(int(0.6 * self.capacity), pending):
                        break

        def project(block: JsonObject, seq: int) -> JsonObject:
            kind = block.get("oversized_media") or block.get("type")
            if kind == "tool_result" and isinstance(result := block.get("result"), dict):
                if isinstance(parts := result.get("content"), list):
                    return block | {
                        "result": result
                        | {
                            "content": [
                                project(p, seq) if isinstance(p, dict) else p for p in parts
                            ]
                        }
                    }
            if not isinstance(kind, str) or kind not in MEDIA_FORMATS:
                return block
            if seq <= boundary:
                return {
                    "type": "text",
                    "text": f"[Historical {kind}] Use the recorded observations "
                    "or reopen the source for more detail.",
                }
            if reason := omissions.get(id(block)):
                return {"type": "text", "text": reason}
            if id(block) in refs:
                ref = inventory[refs[id(block)]]
                mime = str(block.get("media_type") or ref.media_type)
                uri = resource_uri(
                    self.resources,
                    session_id,
                    ref.resource_id,
                    mime,
                    str(block.get("uri_prefix") or ""),
                )
                return {"type": kind, "media_type": mime, "uri": uri}
            if id(block) in normalized:
                return block | {"uri": normalized[id(block)]}
            return block

        projected = list(frames)
        for index, media_messages in media_frames.items():
            projected[index] = AtomicFrame(
                tuple(
                    replace(
                        message, content=[project(block, message.seq) for block in message.content]
                    )
                    if message.message_id in media_messages and isinstance(message.content, list)
                    else message
                    for message in frames[index].messages
                )
            )
        return tuple(projected), boundary
