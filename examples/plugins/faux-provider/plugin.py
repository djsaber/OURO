from collections.abc import AsyncIterator

from ouro.sdk.plugins import (
    Chunk,
    EngineExtensions,
    ModelRequest,
    PluginContext,
    PluginRegistration,
)


async def stream(request: ModelRequest) -> AsyncIterator[Chunk]:
    yield Chunk("text_delta", "Hello from OURO.")
    yield Chunk("done", usage={"input_tokens": 1, "output_tokens": 4})


def register(context: PluginContext) -> PluginRegistration:
    return PluginRegistration(extensions=EngineExtensions(providers={"faux": stream}))
