"""Synthetic model and tool output for interactive terminal benchmarks."""

import asyncio
from collections.abc import AsyncIterator

from ouro.sdk.plugins import (
    Capabilities,
    Chunk,
    EngineExtensions,
    ModelRequest,
    PluginContext,
    PluginRegistration,
    Result,
    Tool,
    ToolCall,
)


async def evidence(call: ToolCall) -> Result:
    return Result("synthetic evidence\n" * 2048)


def register(context: PluginContext) -> PluginRegistration:
    async def stream(request: ModelRequest) -> AsyncIterator[Chunk]:
        completed = bool(request.messages and request.messages[-1]["role"] == "tool_result")
        if completed:
            yield Chunk("text_delta", "Synthetic tool finished.\n\n")
        else:
            yield Chunk("reasoning_delta", "Synthetic reasoning. ")
        for index in range(context.config.get("deltas", 400)):
            await asyncio.sleep(context.config.get("interval_ms", 25) / 1000)
            yield Chunk(
                "text_delta", f"**{request.request_id[-8:]} / {index + 1}** Synthetic evidence.\n\n"
            )
        if not completed:
            yield Chunk(
                "tool_call_delta",
                detail={
                    "index": 0,
                    "id_delta": request.request_id,
                    "name_delta": "Evidence",
                    "arguments_delta": "{}",
                },
            )
        yield Chunk("done")

    return PluginRegistration(
        Capabilities(
            tools=(Tool("Evidence", "Synthetic benchmark evidence.", evidence, effect="read_only"),)
        ),
        extensions=EngineExtensions(providers={"terminal": stream}),
    )
