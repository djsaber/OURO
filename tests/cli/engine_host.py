"""Run a discoverable local engine with a deterministic wire provider."""

import asyncio
import os
from collections.abc import AsyncGenerator, Sequence
from contextlib import aclosing, asynccontextmanager
from pathlib import Path

from ouro.app.engine import OuroEngine
from ouro.bootstrap import build_engine
from ouro.providers.engine import EngineProvider
from ouro.providers.faux import FauxProvider
from ouro.serialization.provider import ModelMetadata, ProviderStreamEvent, RuntimeAdapter
from ouro.server.discovery import Endpoint, publish
from ouro.server.http import EngineServer


async def wait_for_mcp_connected(engine: OuroEngine, server_id: str) -> None:
    """Observe auto-start through tool discovery, including any startup failure."""
    mcp = engine.settings.mcp
    async with asyncio.timeout(60), aclosing(mcp.status_changes()) as updates:
        async for servers in updates:
            server = next(item for item in servers if item["server_id"] == server_id)
            if server["status"] == "connected":
                return
            assert server["status"] in {"starting", "reconnecting"}, server
    raise AssertionError(f"MCP status stream ended before {server_id} connected")


@asynccontextmanager
async def engine_host(
    home: Path, batches: Sequence[Sequence[ProviderStreamEvent]]
) -> AsyncGenerator[OuroEngine]:
    provider = EngineProvider(
        RuntimeAdapter(
            FauxProvider(event_batches=batches), ModelMetadata(provider_id="faux", model_id="faux")
        )
    )
    async with (
        build_engine(home, providers={"default": lambda _: provider}) as engine,
        EngineServer(engine) as server,
    ):
        path = home / "engine.json"
        publish(path, Endpoint(os.getpid(), "127.0.0.1", server.port, server.token, ""))
        try:
            yield engine
        finally:
            path.unlink()
