"""HTTP connection options and retry lifecycle for the built-in model protocols."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import AsyncGenerator, Mapping
from contextlib import aclosing
from dataclasses import dataclass
from typing import Any

from ouro.auth.request_auth import RequestAuthenticator, StaticRequestAuthenticator
from ouro.config.provider_headers import ProviderHeaderValue
from ouro.kernel.request_context import ProviderRequestContext, ProviderRetryPolicy
from ouro.providers.headers import ProviderHeaderResolver
from ouro.providers.http_transport import HttpxProviderHTTPTransport, ProviderHTTPTransport
from ouro.providers.request_context import model_request_context
from ouro.providers.retrying import stream_with_retries
from ouro.serialization.messages import ModelMessage
from ouro.serialization.provider import ModelMetadata, ProviderStreamEvent


@dataclass(frozen=True, slots=True)
class HTTPConnection:
    base_url: str
    api_path: str | None = None
    provider_id: str | None = None
    timeout: float = 60.0
    default_headers: Mapping[str, str] | None = None
    headers: Mapping[str, ProviderHeaderValue] | None = None
    retry_policy: ProviderRetryPolicy | None = None


class HTTPModelProvider(ABC):
    provider_id: str

    default_api_path: str

    def __init__(self, connection: HTTPConnection, transport: ProviderHTTPTransport | None) -> None:
        self.provider_id = connection.provider_id or self.provider_id
        self.base_url = connection.base_url.rstrip("/")
        path = self.default_api_path if connection.api_path is None else connection.api_path
        self.api_path = path if path.startswith("/") else f"/{path}"
        self.timeout = connection.timeout
        self.transport = transport or HttpxProviderHTTPTransport()
        self.default_headers = dict(connection.default_headers or {})
        self.header_resolver = ProviderHeaderResolver(connection.headers)
        self.redact_errors = bool(connection.headers)
        self.retry_policy = connection.retry_policy or ProviderRetryPolicy()

    def _request_authenticator(
        self, api_key: str | None, authenticator: RequestAuthenticator | None
    ) -> RequestAuthenticator:
        if authenticator is not None and api_key is not None:
            raise ValueError("provide either an API Key or a request authenticator")
        return authenticator or StaticRequestAuthenticator(
            self._api_key_headers(api_key) if api_key else {}
        )

    def _api_key_headers(self, api_key: str) -> dict[str, str]:
        return {"authorization": f"Bearer {api_key}"}

    def _headers(self) -> Mapping[str, str]:
        return self.default_headers

    @abstractmethod
    def _stream_once(
        self,
        *,
        model: ModelMetadata,
        system_prompt: str,
        messages: list[ModelMessage],
        tools: list[dict[str, Any]] | None,
        headers: Mapping[str, str],
    ) -> AsyncGenerator[ProviderStreamEvent]: ...

    async def close(self) -> None:
        close = getattr(self.transport, "aclose", None)
        if close is not None:
            await close()

    async def stream(
        self,
        *,
        model: ModelMetadata,
        system_prompt: str = "",
        messages: list[ModelMessage],
        tools: list[dict[str, Any]] | None = None,
        request_context: ProviderRequestContext | None = None,
    ) -> AsyncGenerator[ProviderStreamEvent]:
        request_context = model_request_context(model, request_context)
        headers = self.header_resolver.resolve(request_context, defaults=self._headers())

        attempts = stream_with_retries(
            lambda: self._stream_once(
                model=model,
                system_prompt=system_prompt,
                messages=messages,
                tools=tools,
                headers=headers,
            ),
            self.retry_policy,
        )
        async with aclosing(attempts):
            async for event in attempts:
                yield event
