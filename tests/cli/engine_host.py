"""Run a discoverable local engine with a deterministic wire provider."""

import os
from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager
from pathlib import Path

from ouro.app.engine import OuroEngine
from ouro.bootstrap import build_engine
from ouro.providers.engine import EngineProvider
from ouro.providers.faux import FauxProvider
from ouro.serialization.provider import ModelMetadata, ProviderStreamEvent, RuntimeAdapter
from ouro.server.discovery import Endpoint, publish
from ouro.server.http import EngineServer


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
