"""Names shared by extension registration and configured model routes."""

import re

BUILTIN_PROVIDER_PROTOCOLS = (
    "faux",
    "openai-chat-completions",
    "openai-responses",
    "anthropic-messages",
)
PLUGIN_OWNER = re.compile(r"[a-z][a-z0-9_-]*(?:\.[a-z][a-z0-9_-]*)*")


def is_plugin_protocol(value: str) -> bool:
    owner, _, name = value.partition("/providers/")
    return bool(
        PLUGIN_OWNER.fullmatch(owner)
        and re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", name)
        and name != "default"
        and name not in BUILTIN_PROVIDER_PROTOCOLS
    )
