"""Select complete historical frames before reading retained resource bytes."""

import base64
from collections.abc import Callable, Iterator
from dataclasses import replace

from ouro.kernel.errors import MediaCapacityError
from ouro.kernel.message import AtomicFrame, MessageRecord, ResourceRef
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


class MediaProjection:
    def __init__(
        self,
        resources: ResourceStorePort,
        modalities: Callable[[str], frozenset[str]],
        capacity: int = 20 * 1024 * 1024,
    ) -> None:
        self.resources = resources
        self.modalities = modalities
        self.capacity = capacity

    def prepare(
        self, session_id: str, route: str, frames: tuple[AtomicFrame, ...], boundary: int
    ) -> tuple[tuple[AtomicFrame, ...], int]:
        inventory: dict[str, ResourceRef] | None = None
        allowed: frozenset[str] | None = None
        sizes = []
        omissions: dict[int, str] = {}
        refs = {}
        pending_index = 0
        open_calls: dict[tuple[str | None, str | None, str], int] = {}
        has_media = False
        for index, frame in enumerate(frames):
            size = 0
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
                for block in _blocks(message):
                    kind = block.get("oversized_media") or block.get("type")
                    if not isinstance(kind, str) or kind not in _FORMATS:
                        continue
                    has_media = True
                    if message.seq <= boundary:
                        continue
                    if allowed is None:
                        allowed = self.modalities(route)
                    if kind not in allowed:
                        omissions[id(block)] = f"The selected model does not accept {kind} input."
                        continue
                    mime = block.get("media_type")
                    ref_id = block.get("resource_id", block.get("ref"))
                    if isinstance(observed := block.get("observed_size"), int) and block.get(
                        "oversized_media"
                    ):
                        encoded = max(self.capacity + 1, 4 * ((observed + 2) // 3))
                    elif isinstance(ref_id, str):
                        if ref_id not in message.resource_ids:
                            raise ValueError("media is not attached to the message")
                        if inventory is None:
                            inventory = {
                                ref.resource_id: ref for ref in self.resources.list(session_id)
                            }
                        ref = inventory[ref_id]
                        refs[id(block)] = ref
                        mime = mime or ref.media_type
                        encoded = 4 * ((ref.size + 2) // 3)
                    else:
                        uri = str(block.get("uri") or "")
                        encoded = len(uri.partition(",")[2] if uri.startswith("data:") else uri)
                    if mime not in _FORMATS[kind]:
                        omissions[id(block)] = (
                            f"The selected model does not accept {mime} as {kind} input."
                        )
                    else:
                        size += encoded
            sizes.append(size)
        if not has_media:
            return frames, boundary
        if open_calls:
            pending_index = min(pending_index, min(open_calls.values()))
        remaining = sum(sizes)
        if remaining > self.capacity:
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
            if ref := refs.get(id(block)):
                with self.resources.open(session_id, ref.resource_id) as stream:
                    encoded = base64.b64encode(stream.read()).decode("ascii")
                mime = block.get("media_type") or ref.media_type
                prefix = block.get("uri_prefix") or f"data:{mime};base64"
                return {"type": kind, "media_type": mime, "uri": f"{prefix},{encoded}"}
            return block

        projected = tuple(
            AtomicFrame(
                tuple(
                    replace(
                        message, content=[project(block, message.seq) for block in message.content]
                    )
                    if isinstance(message.content, list)
                    else message
                    for message in frame.messages
                )
            )
            for frame in frames
        )
        return projected, boundary
