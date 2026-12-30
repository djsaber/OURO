"""Content supplied to model providers and returned by tools."""

import base64
import binascii
import re
from dataclasses import dataclass, field
from typing import Literal
from urllib.parse import unquote_to_bytes


def validate_resource_id(resource_id: str) -> str:
    if re.fullmatch(r"res_[0-9a-f]{32}", resource_id) is None:
        raise ValueError("invalid resource identity")
    return resource_id


@dataclass(slots=True, kw_only=True, weakref_slot=True)
class TextContent:
    type: Literal["text"] = "text"
    text: str = ""


@dataclass(slots=True, kw_only=True)
class _MediaSource:
    uri: str = ""
    resource_id: str | None = field(
        default=None, metadata={"exclude_if": lambda value: value is None}
    )
    uri_prefix: str | None = field(
        default=None, metadata={"exclude_if": lambda value: value is None}
    )

    def __post_init__(self) -> None:
        if self.resource_id is not None:
            validate_resource_id(self.resource_id)
        elif not self.uri:
            raise ValueError("media requires a URI or an owned resource")


@dataclass(slots=True, kw_only=True)
class ImageContent(_MediaSource):
    type: Literal["image"] = "image"
    media_type: str = ""


@dataclass(slots=True, kw_only=True)
class AudioContent(_MediaSource):
    type: Literal["audio"] = "audio"
    media_type: str

    def __post_init__(self) -> None:
        super(AudioContent, self).__post_init__()
        if re.fullmatch(r"audio/[^\s;]+", self.media_type) is None:
            raise ValueError("invalid audio media type")


@dataclass(slots=True, kw_only=True)
class VideoContent(_MediaSource):
    type: Literal["video"] = "video"
    media_type: str

    def __post_init__(self) -> None:
        super(VideoContent, self).__post_init__()
        if re.fullmatch(r"video/[^\s;]+", self.media_type) is None:
            raise ValueError("invalid video media type")


MediaModality = Literal["image", "audio", "video"]
MediaContent = ImageContent | AudioContent | VideoContent
ContentPart = TextContent | MediaContent
ToolContent = str | list[ContentPart]


def media_data_uri(uri: str) -> tuple[str, bytes] | None:
    """Decode an actual data URI; remote and opaque/invalid URIs remain literal."""
    prefix, separator, encoded = uri.partition(",")
    if not separator or not prefix.lower().startswith("data:"):
        return None
    if prefix.lower().endswith(";base64"):
        try:
            return prefix, base64.b64decode(
                b"".join(unquote_to_bytes(encoded).split()), validate=True
            )
        except binascii.Error, ValueError:
            return None
    return prefix + ";base64", unquote_to_bytes(encoded)


MEDIA_CONTENT_COST = 2048


def input_modalities(
    *, supports_image_input: bool, supports_audio_input: bool, supports_video_input: bool
) -> frozenset[MediaModality]:
    capabilities: tuple[tuple[MediaModality, bool], ...] = (
        ("image", supports_image_input),
        ("audio", supports_audio_input),
        ("video", supports_video_input),
    )
    return frozenset(kind for kind, supported in capabilities if supported)


MAX_MEDIA_BYTES = 20 * 1024 * 1024
MEDIA_FORMATS = {
    "image": ("image/png", "image/jpeg", "image/gif", "image/webp"),
    "audio": ("audio/wav", "audio/mpeg"),
    "video": ("video/mp4",),
}


def media_format_omission(content_type: str, media_type: str) -> str | None:
    if media_type not in MEDIA_FORMATS[content_type]:
        return (
            f"The {content_type} format {media_type!r} cannot be sent. "
            f"Supported formats: {', '.join(MEDIA_FORMATS[content_type])}."
        )
    return None


def unsupported_content_text(content_type: str) -> str:
    """Explain unavailable content without exposing routing or protocol details."""
    ability = {"image": "view images", "audio": "hear audio", "video": "view videos"}.get(
        content_type, f"read {content_type} content"
    )
    return (
        f"This model cannot {ability}. The {content_type} was not sent. "
        "Trying again or changing its size will not help."
    )


def content_parts(content: ToolContent) -> list[ContentPart]:
    """A string is the concise form of a single text part."""
    return [TextContent(text=content)] if isinstance(content, str) else list(content)


def content_text(content: ToolContent) -> str:
    """Extract text for human-readable surfaces without serializing media payloads."""
    if isinstance(content, str):
        return content
    return "".join(part.text for part in content if isinstance(part, TextContent))
