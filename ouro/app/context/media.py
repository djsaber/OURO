"""Select complete historical frames before reading retained resource bytes."""

import base64
from collections.abc import Iterator
from dataclasses import replace

from ouro.kernel.errors import MediaCapacityError
from ouro.kernel.message import AtomicFrame, MessageRecord
from ouro.kernel.ports.storage import ResourceStorePort
from ouro.kernel.values import JsonObject

_FORMATS = {
    "image": ("image/png", "image/jpeg", "image/gif", "image/webp"),
    "audio": ("audio/wav", "audio/mpeg"),
    "video": ("video/mp4",),
}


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
    pending_index = 0
    open_calls: dict[tuple[str | None, str | None, str], int] = {}
    for index, frame in enumerate(frames):
        for message in frame.messages:
            if isinstance(message.content, list):
                for block in message.content:
                    call_id = block.get("tool_call_id")
                    if isinstance(call_id, str):
                        key = (message.run_id, message.turn_id, call_id)
                        if block.get("type") == "tool_call":
                            open_calls[key] = index
                        elif block.get("type") == "tool_result":
                            open_calls.pop(key, None)
            if (
                message.role == "assistant"
                and message.turn_id
                and not message.meta.get("incomplete")
            ):
                pending_index = index
                if message is frame.messages[-1] and not (
                    isinstance(message.content, list)
                    and any(b.get("type") == "tool_call" for b in message.content)
                ):
                    pending_index += 1

    return min(pending_index, min(open_calls.values(), default=pending_index))


class MediaProjection:
    def __init__(
        self,
        resources: ResourceStorePort,
        capacity: int = 20 * 1024 * 1024,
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
        candidates = []
        for index, frame in enumerate(frames):
            for message in frame.messages:
                for block in _blocks(message):
                    kind = block.get("oversized_media") or block.get("type")
                    if not isinstance(kind, str) or kind not in _FORMATS:
                        continue
                    media_frames.setdefault(index, set()).add(message.message_id)
                    if message.seq <= boundary:
                        continue
                    if kind not in allowed:
                        omissions[id(block)] = f"The selected model does not accept {kind} input."
                        continue
                    ref_id = block.get("resource_id", block.get("ref"))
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
            if isinstance(observed := block.get("observed_size"), int) and block.get(
                "oversized_media"
            ):
                encoded = max(self.capacity + 1, 4 * ((observed + 2) // 3))
            elif id(block) in refs:
                ref = inventory[refs[id(block)]]
                mime = mime or ref.media_type
                encoded = 4 * ((ref.size + 2) // 3)
            else:
                uri = str(block.get("uri") or "")
                encoded = len(uri.partition(",")[2] if uri.startswith("data:") else uri)
            if mime not in _FORMATS[kind]:
                omissions[id(block)] = f"The selected model does not accept {mime} as {kind} input."
            else:
                sizes[index] += encoded
        remaining = sum(sizes)
        if remaining > self.capacity:
            pending_index = _pending_index(frames)
            pending = sum(sizes[pending_index:])
            if pending > self.capacity:
                raise MediaCapacityError(
                    f"Pending media exceeds {self.capacity} encoded characters. "
                    "Split the input or use smaller media."
                )
            for frame, size in zip(frames[:pending_index], sizes, strict=False):
                if size:
                    remaining -= size
                    boundary = frame.messages[-1].seq
                    if remaining <= max(int(0.6 * self.capacity), pending):
                        break

        def project(block: JsonObject, seq: int) -> JsonObject:
            kind = block.get("type")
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
            if not isinstance(kind, str) or kind not in _FORMATS:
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
                with self.resources.open(session_id, ref.resource_id) as stream:
                    encoded = base64.b64encode(stream.read()).decode("ascii")
                mime = block.get("media_type") or ref.media_type
                prefix = block.get("uri_prefix") or f"data:{mime};base64"
                return {"type": kind, "media_type": mime, "uri": f"{prefix},{encoded}"}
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
