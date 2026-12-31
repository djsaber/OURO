"""Loopback engine clients for terminal window scenarios."""

import json
import os
from contextlib import AsyncExitStack

import pytest

from ouro.bootstrap import build_engine
from ouro.config import ProviderConfigManager
from ouro.config.models import ModelCatalog
from ouro.kernel.ports.provider import (
    ModelEndpoint,
    ModelMetadata,
    ProviderCompletion,
    ProviderStreamEvent,
)
from ouro.server.client import EngineClient
from ouro.server.discovery import Endpoint, publish
from ouro.server.http import EngineServer
from tests.app.support import ModelStub


class Greeting(ModelStub):
    def __init__(self, models):
        self.models = models

    async def stream(self, request):
        yield ProviderStreamEvent("text_delta", text="**Hello** from OURO")
        yield ProviderStreamEvent(
            "done",
            completion=ProviderCompletion(
                model=self.models.get(request.header.model_route, "faux")
            ),
        )


@pytest.fixture
async def window_client():
    endpoints = {}
    async with AsyncExitStack() as stack:

        async def connect(
            home, provider=None, *, configured=False, two_routes=False, wire=None, reasoning=None
        ):
            home = home.resolve()
            if home not in endpoints:
                settings = ProviderConfigManager(home)
                if two_routes:
                    catalog = settings.load_raw().get("providers", {})
                    items = dict(catalog.get("items", {}))
                    items["local"] = {
                        "display_name": "Local",
                        "provider_type": "custom",
                        "protocol": "openai-chat-completions",
                        "base_url": "http://localhost",
                        "default_endpoint": "default",
                        "endpoints": {
                            name: {"model_id": f"{name}-model"} for name in ("default", "recent")
                        },
                    }
                    settings.config_path.parent.mkdir(parents=True, exist_ok=True)
                    settings.config_path.write_text(
                        json.dumps({"providers": {"default": "local", "items": items}}),
                        encoding="utf-8",
                    )
                elif configured:
                    local = settings.create_provider(
                        display_name="Local",
                        provider_type="custom",
                        protocol="openai-chat-completions",
                        base_url="http://localhost",
                    )
                    endpoint = settings.create_endpoint(
                        local.provider_id, model_id="small", reasoning=reasoning
                    )
                    settings.set_default_route(local.provider_id, endpoint.endpoint_id)
                catalog_models = ModelCatalog(settings).available_models()
                route_names = [route.key for route in catalog_models]
                model = provider or Greeting({r.key: r.model_id for r in catalog_models})
                if wire is not None:
                    model = ModelEndpoint(wire, ModelMetadata(model_id="faux", provider_id="faux"))
                routes = dict.fromkeys(("default", "faux/faux", *route_names), lambda _: model)
                engine = await stack.enter_async_context(build_engine(home, providers=routes))
                server = await stack.enter_async_context(EngineServer(engine))
                endpoint = Endpoint(os.getpid(), "127.0.0.1", server.port, server.token, "")
                path = home / "engine.json"
                publish(path, endpoint)
                stack.callback(path.unlink, missing_ok=True)
                endpoints[home] = endpoint
            return await stack.enter_async_context(EngineClient(endpoints[home], home=home))

        yield connect
